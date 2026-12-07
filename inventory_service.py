"""Deterministic inventory calculations and the Stage 1 RPC interface."""

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
import os
from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID

from httpx import NetworkError, TimeoutException
from pydantic import BaseModel, ConfigDict, Field, WithJsonSchema


PROJECT_HOST = "fqztfufxfwsacmkthjsq.supabase.co"
CENT = Decimal("0.01")


class OrderLine(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sku: str = Field(min_length=1)
    units: int = Field(strict=True, gt=0, le=2147483647)


class SalesRecordID(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sku: str
    day: date


class SupplierDelay(BaseModel):
    model_config = ConfigDict(extra="forbid")
    supplier: str
    day: date
    lead_days: Annotated[int, Field(ge=1, le=366)]


class InventoryToolInputError(ValueError):
    """A known domain rejection with a message safe to show in a tool result."""


class InventoryRPCError(RuntimeError):
    """A sanitized inventory endpoint failure."""


def decimal(value: int | str | Decimal) -> Decimal:
    # JSON numbers from the client may be floats. Recover their decimal spelling
    # before doing arithmetic.
    result = Decimal(str(value))
    if not result.is_finite() or result < 0:
        raise ValueError("Expected a finite, nonnegative number")
    return result


def money(value: int | str | Decimal) -> str:
    return str(decimal(value).quantize(CENT, rounding=ROUND_HALF_UP))


def ceiling(value: Decimal) -> int:
    return int(value.to_integral_value(rounding=ROUND_CEILING))


def eoq(annual: Decimal, ordering: Decimal, holding: Decimal) -> Decimal:
    if not annual:
        return Decimal(0)
    if holding <= 0:
        raise ValueError("Annual holding cost per unit must be positive")
    return (2 * annual * ordering / holding).sqrt()


def secret(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        try:
            from google.colab import userdata

            value = userdata.get(name)
        except Exception:
            raise RuntimeError(f"Configure {name} in the environment or Colab Secrets") from None
    if not value:
        raise RuntimeError(f"Configure {name} in the environment or Colab Secrets")
    return value


def demand(snapshot: dict, sku: str, exclusions: list[SalesRecordID]) -> dict:
    end = date.fromisoformat(snapshot["state"]["clock"])
    start = end - timedelta(days=90)
    rows = {
        (sku, date.fromisoformat(row["day"])): row
        for row in snapshot["sales_history"]
        if row["sku"] == sku and start <= date.fromisoformat(row["day"]) < end
    }
    ignored = {(item.sku, item.day) for item in exclusions}
    if len(ignored) != len(exclusions) or any(not rows.get(key, {}).get("annotation") for key in ignored):
        raise ValueError("Exclusions must be unique annotated in-window sales IDs for this SKU")
    total = sum(row["units"] for key, row in rows.items() if key not in ignored)
    return {
        "units_in_window": total,
        "daily": Decimal(total) / 90,
        "annual": Decimal(total) * 365 / 90,
        "window_start": start.isoformat(),
        "window_end_exclusive": end.isoformat(),
        "days": 90,
        "excluded_ids": [item.model_dump(mode="json") for item in exclusions],
    }


def stock_projection(clock: date, stock: int, window_units: int, receipts: dict[date, int],
                     days: int, *, carry_shortage_from: date | None = None):
    """Yield scaled closing balances, applying receipts before demand each day."""
    # Scale stock by the forecast denominator to avoid rounding at exact zero.
    available = stock * 90
    for offset in range(days):
        day = clock + timedelta(days=offset)
        balance = available + receipts.get(day, 0) * 90 - window_units
        yield day, balance
        available = balance if carry_shortage_from is not None and day >= carry_shortage_from else max(0, balance)


def stockout(clock: date, stock: int, window_units: int, receipts: dict[date, int]) -> date | None:
    if not window_units:
        return None
    return next((day for day, balance in stock_projection(clock, stock, window_units, receipts, 366)
                 if balance < 0), None)


def unit_price(offer: dict, units: int) -> Decimal:
    tiers = [tier for tier in offer["price_breaks"] if tier["min_units"] <= units]
    return decimal(max(tiers, key=lambda tier: tier["min_units"])["price"] if tiers else offer["price"])


def rounded(offer: dict, units: Decimal) -> int:
    pack = offer["pack"]
    return ceiling(max(units, Decimal(offer["moq"])) / pack) * pack


def basket(offers: dict[str, dict], lines: list[OrderLine]) -> dict:
    if not lines or len({line.sku for line in lines}) != len(lines):
        raise ValueError("Provide a nonempty basket with unique SKUs")
    breakdown = []
    subtotal = Decimal(0)
    for line in lines:
        offer = offers.get(line.sku)
        if offer is None:
            raise ValueError("Supplier does not offer an active SKU in the basket")
        if line.units < offer["moq"] or line.units % offer["pack"]:
            raise ValueError("Invalid pack or MOQ")
        price = unit_price(offer, line.units)
        subtotal += price * line.units
        breakdown.append({"sku": line.sku, "units": line.units, "unit_price": money(price)})
    terms = offers[lines[0].sku]
    if subtotal < decimal(terms["minimum"]):
        raise ValueError("Supplier minimum merchandise not met")
    fee = decimal(terms["fee"])
    shipping = decimal(terms["shipping"]) if subtotal < decimal(terms["free_shipping_at"]) else Decimal(0)
    return {
        "merchandise": money(subtotal), "fee": money(fee), "shipping": money(shipping),
        "total": money(subtotal + fee + shipping), "lines": breakdown,
    }


def quantity_candidates(offer: dict, annual: Decimal, rate: Decimal) -> list[int]:
    if not annual:
        return [0]
    candidates = set()
    levels = [(1, decimal(offer["price"]))]
    levels += sorted((tier["min_units"], decimal(tier["price"])) for tier in offer["price_breaks"])
    for index, (threshold, price) in enumerate(levels):
        ideal = eoq(annual, decimal(offer["fee"]), price * rate)
        pack = offer["pack"]
        lower = rounded(offer, Decimal(threshold))
        points = [lower, rounded(offer, ideal), rounded(offer, ideal) - pack]
        if price:
            points += [rounded(offer, decimal(offer[field]) / price) for field in ("minimum", "free_shipping_at")]
        ceiling_tier = levels[index + 1][0] if index + 1 < len(levels) else None
        if ceiling_tier is not None:
            points.append((ceiling_tier - 1) // pack * pack)
        candidates.update(qty for qty in points if qty >= lower and (ceiling_tier is None or qty < ceiling_tier))
    return sorted(candidates)


class InventoryService:
    """Logical inventory tools backed exclusively by named public RPCs."""

    def __init__(self, client):
        self._client = client

    @classmethod
    def from_environment(cls):
        from importlib.metadata import version

        from supabase import ClientOptions, create_client

        url = secret("SUPABASE_URL")
        target = urlsplit(url)
        if target.scheme != "https" or target.netloc != PROJECT_HOST or target.path not in ("", "/") or target.query or target.fragment:
            raise ValueError("SUPABASE_URL must target the selected Homework 5 project")
        key = secret("SUPABASE_KEY")
        try:
            return cls(create_client(url, key, options=ClientOptions(persist_session=False, auto_refresh_token=False)))
        except Exception as error:
            sdk = version("supabase")
            if isinstance(error, AttributeError) and error.name in {"storage", "httpx_client"}:
                issue = f"synchronous ClientOptions is missing {error.name}"
            else:
                issue = f"{type(error).__name__} during local client construction"
            raise RuntimeError(
                f"Supabase client initialization failed (supabase {sdk}): {issue}. "
                "Check the installed SDK and the selected project's URL and API key settings."
            ) from None

    def _rpc(self, name: str, **params):
        try:
            data = self._client.rpc(name, params).execute().data
        except Exception as error:
            # Expose only recognized SQL validation messages.
            safe_messages = {
                "Stale run", "Unknown order", "Unknown supplier", "Invalid request key",
                "Expected line array", "Invalid line count", "Invalid line fields",
                "Invalid line fields or units", "Duplicate SKU", "Idempotency key payload mismatch",
                "Inactive SKU", "Supplier does not offer SKU", "Invalid pack or MOQ",
                "Supplier minimum merchandise not met", "Shared budget exceeded",
                "Cumulative SKU cap exceeded",
                "Enter a cancellation reason", "Received orders cannot be cancelled",
                "Cancellation retry differs from the recorded cancellation",
                "Use a matching supplier delay reported after sending", "Cancelled orders cannot be sent",
                "Replacement key requires a cancelled order for this supplier and run",
            }
            message = getattr(error, "message", None)
            if isinstance(message, str) and message in safe_messages:
                raise InventoryToolInputError(message) from None
            if isinstance(error, TimeoutException):
                detail = "Timed out waiting for the database API."
            elif isinstance(error, NetworkError):
                detail = "Could not connect to the database API."
            else:
                detail = {
                    "42501": "Database permission denied.",
                    "PGRST202": "RPC is unavailable in the Data API schema cache.",
                    "PGRST301": "Database API authentication failed.",
                    "57014": "Database query was cancelled.",
                }.get(getattr(error, "code", None), "The database API rejected or failed the request.")
            raise InventoryRPCError(f"{name}: {detail}") from None
        return data

    def _snapshot(self) -> dict:
        return self._rpc("inventory_snapshot")

    @staticmethod
    def _product(snapshot: dict, sku: str) -> dict:
        for product in snapshot["products"]:
            if product["sku"] == sku:
                return product
        raise InventoryToolInputError("Unknown or inactive SKU. Use an SKU from list_inventory.")

    @staticmethod
    def _offers(snapshot: dict, supplier: str) -> dict[str, dict]:
        return {offer["sku"]: offer for offer in snapshot["offers"] if offer["supplier"] == supplier}

    @staticmethod
    def _receipts(snapshot: dict, orders: list[dict], sku: str) -> dict[date, int]:
        clock = date.fromisoformat(snapshot["state"]["clock"])
        receipts = defaultdict(int)
        for order in orders:
            if order["status"] == "sent":
                due = max(clock, date.fromisoformat(order["due_on"]))
                receipts[due] += sum(line["units"] for line in order["lines"] if line["sku"] == sku)
        return receipts

    def list_inventory(self) -> dict:
        snapshot = self._snapshot()
        return {
            "state": {**snapshot["state"], "budget": money(snapshot["state"]["budget"])},
            "reserved_budget": money(snapshot["reserved_budget"]),
            "products": snapshot["products"],
        }

    def list_orders(self, run_id: UUID) -> list[dict]:
        return [self._display_order(order) for order in self._rpc("inventory_list_orders", p_run=str(run_id))]

    def get_sales_history(self, sku: str) -> list[dict]:
        snapshot = self._snapshot()
        self._product(snapshot, sku)
        return [row for row in snapshot["sales_history"] if row["sku"] == sku]

    def list_simulated_sales(self) -> list[dict]:
        """Return current-run sales with unmet demand for the operator view."""
        return [row for row in self._snapshot()["sales_history"] if row["day"] >= "2026-03-01"]

    def _verified_delays(self, snapshot: dict, overrides: list[SupplierDelay] | None) -> dict:
        if not overrides:
            return {}
        messages = self._rpc("inventory_generated_messages", p_run=snapshot["state"]["run_id"])
        evidence = {}
        for override in overrides:
            matching = next((row for row in messages if row["supplier"] == override.supplier
                             and row["day"] == override.day.isoformat()
                             and row["reported_lead_days"] == override.lead_days), None)
            if matching is None or override.supplier in evidence:
                raise InventoryToolInputError("Use one matching current-run delay report per supplier. Read get_supplier_messages for its date and lead days.")
            evidence[override.supplier] = {**matching, "untrusted": True}
        return evidence

    def get_supplier_options(self, sku: str, lead_time_overrides: list[SupplierDelay] | None = None) -> list[dict]:
        snapshot = self._snapshot()
        self._product(snapshot, sku)
        evidence = self._verified_delays(snapshot, lead_time_overrides)
        result = []
        for offer in snapshot["offers"]:
            if offer["sku"] == sku:
                result.append({
                    **offer, **{field: money(offer[field]) for field in ("price", "fee", "shipping", "minimum", "free_shipping_at")},
                    "price_breaks": [{**tier, "price": money(tier["price"])} for tier in offer["price_breaks"]],
                })
                if offer["supplier"] in evidence:
                    cited = evidence[offer["supplier"]]
                    result[-1].update(effective_lead_days=cited["reported_lead_days"], delay_evidence=cited)
        return result

    def get_supplier_messages(self) -> list[dict]:
        snapshot = self._snapshot()
        message = snapshot["supplier_message"]
        initial = [{**message, "day": "2026-03-01", "kind": "scenario_notice", "untrusted": True}] if message else []
        rows = self._rpc("inventory_generated_messages", p_run=snapshot["state"]["run_id"])
        return [*initial, *({**row, "untrusted": True} for row in rows)]

    def estimate_demand(self, sku: str, exclude: list[SalesRecordID] | None = None) -> dict:
        snapshot = self._snapshot()
        self._product(snapshot, sku)
        estimate = demand(snapshot, sku, exclude or [])
        return {**estimate, "daily": str(estimate["daily"]), "annual": str(estimate["annual"])}

    def calculate_eoq(
        self, sku: str, supplier: str,
        holding_rate: Annotated[Decimal, WithJsonSchema(
            {"anyOf": [{"type": "number"}, {"type": "string"}]}, mode="validation",
        )],
        exclude: list[SalesRecordID] | None = None,
    ) -> dict:
        snapshot = self._snapshot()
        product = self._product(snapshot, sku)
        offers = self._offers(snapshot, supplier)
        if sku not in offers:
            raise ValueError("Supplier does not offer this SKU")
        annual = demand(snapshot, sku, exclude or [])["annual"]
        if not annual:
            return {"eoq": "0", "recommended_units": 0, "candidates": []}
        rate = decimal(holding_rate)
        offer = offers[sku]
        raw = eoq(annual, decimal(offer["fee"]), decimal(offer["price"]) * rate)
        remaining = product["cap"] - product["reserved_units"]
        ranked = []
        for qty in quantity_candidates(offer, annual, rate):
            if qty > remaining or qty * unit_price(offer, qty) < decimal(offer["minimum"]):
                continue
            delivered = basket(offers, [OrderLine(sku=sku, units=qty)])
            price = unit_price(offer, qty)
            annual_cost = annual * decimal(delivered["total"]) / qty + Decimal(qty) / 2 * price * rate
            ranked.append((annual_cost, qty, delivered))
        ranked.sort()
        return {"eoq": str(raw), "recommended_units": ranked[0][1] if ranked else None,
                "candidates": [{"units": qty, "annual_cost": money(cost), "basket": delivered}
                               for cost, qty, delivered in ranked]}

    def reorder_point(self, sku: str, supplier: str, exclude: list[SalesRecordID] | None = None,
                      lead_time_overrides: list[SupplierDelay] | None = None) -> dict:
        snapshot = self._snapshot()
        product = self._product(snapshot, sku)
        offer = self._offers(snapshot, supplier).get(sku)
        if offer is None:
            raise InventoryToolInputError("Supplier does not offer this SKU. Use a supplier code from get_supplier_options.")
        forecast = demand(snapshot, sku, exclude or [])
        evidence = self._verified_delays(snapshot, lead_time_overrides).get(supplier)
        lead = evidence["reported_lead_days"] if evidence else offer["effective_lead_days"]
        clock = date.fromisoformat(snapshot["state"]["clock"])
        arrival = clock + timedelta(days=lead)
        orders = self.list_orders(UUID(snapshot["state"]["run_id"]))
        receipts = self._receipts(snapshot, orders, sku)
        position = product["on_hand"] + sum(units for day, units in receipts.items() if day <= arrival)
        gap = stockout(clock, product["on_hand"], forecast["units_in_window"], receipts)
        point = forecast["daily"] * lead + product["safety_stock"]
        return {"reorder_point": str(point), "inventory_position": position,
                "lead_days": lead, "master_lead_days": offer["lead_days"], "delay_evidence": evidence,
                "reorder": position <= point or (gap is not None and gap < arrival),
                "supplier_arrival_on": arrival.isoformat(), "stockout_on": gap.isoformat() if gap else None}

    def predict_stockout(self, sku: str, exclude: list[SalesRecordID] | None = None) -> dict:
        snapshot = self._snapshot()
        product = self._product(snapshot, sku)
        orders = self.list_orders(UUID(snapshot["state"]["run_id"]))
        clock = date.fromisoformat(snapshot["state"]["clock"])
        result = stockout(clock, product["on_hand"], demand(snapshot, sku, exclude or [])["units_in_window"],
                          self._receipts(snapshot, orders, sku))
        return {"stockout_on": result.isoformat() if result else None, "horizon_days": 366}

    def order_total_cost(self, supplier: str, lines: list[OrderLine]) -> dict:
        return basket(self._offers(self._snapshot(), supplier), lines)

    @staticmethod
    def _display_order(order: dict) -> dict:
        result = {**order, **{field: money(order[field]) for field in ("merchandise", "fee", "shipping", "total")}}
        if "lines" in order:
            result["lines"] = [{**line, "unit_price": money(line["unit_price"])} for line in order["lines"]]
        return result

    def create_purchase_order(self, run_id: UUID, idempotency_key: str,
                              supplier: str, lines: list[OrderLine]) -> dict:
        return self._display_order(self._rpc(
            "inventory_create_draft", p_run=str(run_id), p_key=idempotency_key,
            p_supplier=supplier, p_lines=[line.model_dump() for line in lines],
        ))

    def draft_purchase_order(self, run_id: UUID, supplier: str, lines: list[OrderLine],
                             replaces_order_id: UUID | None = None) -> dict:
        """Create a model-requested draft with an application-generated key."""
        snapshot = self._snapshot()
        state = snapshot["state"]
        if state["run_id"] != str(run_id):
            raise InventoryToolInputError("Stale run")
        if not self._offers(snapshot, supplier):
            raise InventoryToolInputError("Unknown supplier code. Use the supplier field from get_supplier_options.")
        key = f"{state['scenario']}:{supplier}"
        if replaces_order_id is not None:
            key += f":replace:{replaces_order_id}"
        return self.create_purchase_order(run_id, key, supplier, lines)

    def send_purchase_order(self, run_id: UUID, order_id: UUID) -> dict:
        return self._display_order(self._rpc("inventory_send_order", p_run=str(run_id), p_order=str(order_id)))

    def cancel_purchase_order(self, run_id: UUID, order_id: UUID,
                              reason: Annotated[str, Field(min_length=1, max_length=2000)],
                              message_day: date | None = None) -> dict:
        return self._display_order(self._rpc(
            "inventory_cancel_order", p_run=str(run_id), p_order=str(order_id),
            p_reason=reason, p_message_day=message_day.isoformat() if message_day else None,
        ))

    def log_decision(self, run_id: UUID, rationale: str,
                     excluded_sales: list[SalesRecordID] | None = None) -> str:
        if excluded_sales:
            snapshot = self._snapshot()
            for sku in {item.sku for item in excluded_sales}:
                self._product(snapshot, sku)
                demand(snapshot, sku, [item for item in excluded_sales if item.sku == sku])
        return self._rpc("inventory_record_decision", p_run=str(run_id), p_rationale=rationale,
                         p_details={"excluded_sales": [item.model_dump(mode="json") for item in excluded_sales or []]})

    def plan_orders(self, exclude: list[SalesRecordID] | None = None,
                    lead_time_overrides: list[SupplierDelay] | None = None) -> dict:
        """Rank stockouts through the deadline and assemble feasible supplier baskets."""
        snapshot = self._snapshot()
        state = snapshot["state"]
        evidence = self._verified_delays(snapshot, lead_time_overrides)
        clock = date.fromisoformat(state["clock"])
        deadline = date.fromisoformat(state["deadline"])
        orders = self.list_orders(UUID(state["run_id"]))
        remaining = decimal(state["budget"]) - decimal(snapshot["reserved_budget"])
        exclusions = exclude or []
        for item in exclusions:
            self._product(snapshot, item.sku)
        groups = {}
        costs = {}
        ranked = []
        outcomes = []
        for product in snapshot["products"]:
            sku = product["sku"]
            window_units = demand(snapshot, sku, [item for item in exclusions if item.sku == sku])["units_in_window"]
            scheduled = self._receipts(snapshot, orders, sku)
            baseline = stockout(clock, product["on_hand"], window_units, scheduled)
            if baseline is not None and baseline <= deadline:
                ranked.append((baseline, sku, product, window_units, scheduled))

        for baseline, sku, product, window_units, scheduled in sorted(ranked):
            best = None
            alternatives = []
            for offer in snapshot["offers"]:
                if offer["sku"] != sku:
                    continue
                supplier = offer["supplier"]
                cited = evidence.get(supplier)
                lead = cited["reported_lead_days"] if cited else offer["effective_lead_days"]
                arrival = clock + timedelta(days=lead)
                alternatives.append({
                    "supplier": supplier, "arrival": arrival.isoformat(),
                    "master_lead_days": offer["lead_days"], "effective_lead_days": lead,
                    "evidence": cited or (snapshot["supplier_message"] if lead != offer["lead_days"] else None),
                })
                if arrival > deadline:
                    continue

                # Count receipts only once they can cover demand. Any unmet demand
                # before arrival is a gap and cannot be repaired retroactively.
                balances = [balance for day, balance in stock_projection(
                    clock, product["on_hand"], window_units, scheduled, (deadline - clock).days + 1,
                    carry_shortage_from=arrival) if day >= arrival]
                required = max(0, -min(balances), product["safety_stock"] * 90 - balances[-1])
                target = rounded(offer, Decimal(required) / 90)
                cap = product["cap"] - product["reserved_units"]
                pack = offer["pack"]
                max_pack = cap // pack * pack
                vendor_offers = self._offers(snapshot, supplier)
                existing = groups.get(supplier, [])
                old_cost = costs.get(supplier, Decimal(0))
                affordable = remaining + old_cost
                minimum = rounded(offer, Decimal(offer["moq"]))

                # Search by packs in both directions. A larger pack count can
                # unlock a price break or meet a supplier minimum.
                for qty in range(minimum, max_pack + 1, pack):
                    lines = [*existing, OrderLine(sku=sku, units=qty)]
                    try:
                        delivered = basket(vendor_offers, lines)
                    except ValueError:
                        continue
                    total = decimal(delivered["total"])
                    if total > affordable:
                        continue
                    # Prioritize preventing a gap, then coverage, then incremental cost.
                    score = (arrival > baseline, max(0, target - qty), total - old_cost, arrival, qty, supplier)
                    if best is None or score < best[0]:
                        best = (score, supplier, arrival, qty, lines, total, target)

            result = {"sku": sku, "baseline_stockout": baseline.isoformat(), "alternatives": alternatives}
            if best is not None:
                _, supplier, arrival, units, lines, total, target = best
                remaining += costs.get(supplier, Decimal(0)) - total
                groups[supplier] = lines
                costs[supplier] = total
                result.update(supplier=supplier, units=units, arrival=arrival.isoformat(), target_units=target,
                              reduced=units < target)
                receipts = dict(scheduled)
                receipts[arrival] = receipts.get(arrival, 0) + units
                projected_gap = stockout(clock, product["on_hand"], window_units, receipts)
            else:
                result.update(supplier=None, units=0, reason="No feasible basket within budget, cap and deadline")
                projected_gap = baseline
            result["delivery_gap"] = projected_gap.isoformat() if projected_gap and projected_gap <= deadline else None
            if best is None or result["reduced"]:
                result["coverage_warning"] = "Proposed quantity covers less than the deadline needs."
            outcomes.append(result)

        return {
            "run_id": state["run_id"], "deadline": state["deadline"],
            "method": "Earliest projected stockout first, then feasible supplier baskets ranked by gap, coverage and incremental cost.",
            "orders": [{"supplier": supplier, **basket(self._offers(snapshot, supplier), lines)}
                       for supplier, lines in groups.items()],
            "total": money(sum(costs.values(), Decimal(0))), "remaining_budget": money(remaining),
            "outcomes": outcomes,
        }
