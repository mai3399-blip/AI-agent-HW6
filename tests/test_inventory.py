from copy import deepcopy
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID

import pytest
from pydantic import ValidationError

from inventory_service import InventoryService, OrderLine, SalesRecordID, eoq, quantity_candidates
from inventory_tools import build_tools


RUN = UUID(int=1)


def product(sku, on_hand=160, cap=1200, reserved=0):
    return {"sku": sku, "on_hand": on_hand, "on_order": 0, "safety_stock": 40,
            "cap": cap, "reserved_units": reserved}


def offer(sku, supplier, price, **terms):
    return {"sku": sku, "supplier": supplier, "price": price, "pack": 10, "moq": 100,
            "fee": 0, "shipping": 0, "minimum": 0, "free_shipping_at": 0, "lead_days": 3,
            "effective_lead_days": 3, "price_breaks": [], **terms}


def line(sku, units):
    return OrderLine(sku=sku, units=units)


class Stub:
    def __init__(self, products, offers=(), sales=(), orders=(), reserved=0):
        self.snapshot = {
        "state": {"scenario": "disruption", "clock": "2026-03-01", "deadline": "2026-03-15", "budget": 20000, "run_id": str(RUN)},
            "products": products, "offers": list(offers), "supplier_message": {"body": "Delay to 21 days"},
            "sales_history": list(sales), "reserved_budget": reserved,
        }
        self.orders = list(orders)
        self.calls = []
        self.draft = None

    def rpc(self, name, params):
        self.calls.append((name, params))
        data = {"inventory_snapshot": self.snapshot, "inventory_list_orders": self.orders,
                "inventory_create_draft": self.draft}.get(name)
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=deepcopy(data)))


def test_eoq_formula():
    assert eoq(Decimal(1000), Decimal(10), Decimal(2)) == Decimal(100)


def test_quantity_candidates_pack_moq_tier_minimum_and_shipping():
    terms = offer("paper", "north", 5, pack=20, moq=100, fee=20, minimum=700,
                  free_shipping_at=900, price_breaks=[{"min_units": 500, "price": "4.80"}])
    quantities = quantity_candidates(terms, Decimal(1000), Decimal("0.2"))
    assert {100, 140, 180, 200, 500} <= set(quantities)
    assert all(qty % 20 == 0 for qty in quantities)


def test_zero_demand():
    service = InventoryService(Stub([product("paper")], [offer("paper", "north", 5)]))
    assert service.calculate_eoq("paper", "north", Decimal(".2"))["recommended_units"] == 0
    assert service.predict_stockout("paper")["stockout_on"] is None


def test_annotated_exclusions_keep_denominator_and_use_calendar_window():
    sales = [
        {"sku": "PEN-BLU", "day": "2026-02-14", "units": 910, "annotation": "900 extra"},
        {"sku": "PEN-BLU", "day": "2025-12-01", "units": 90, "annotation": None},
        {"sku": "PEN-BLU", "day": "2025-11-30", "units": 999, "annotation": "old"},
        {"sku": "PEN-BLU", "day": "2026-03-01", "units": 999, "annotation": "today"},
    ]
    service = InventoryService(Stub([product("PEN-BLU")], sales=sales))
    record = SalesRecordID(sku="PEN-BLU", day=date(2026, 2, 14))
    assert service.estimate_demand("PEN-BLU", [record])["daily"] == "1"
    assert service.estimate_demand("PEN-BLU", [record])["annual"] == "365"
    for sku, day in [("paper", "2026-02-14"), ("PEN-BLU", "2025-12-01"), ("PEN-BLU", "2025-11-30")]:
        with pytest.raises(ValueError, match="annotated"):
            service.estimate_demand("PEN-BLU", [SalesRecordID(sku=sku, day=day)])
    with pytest.raises(ValueError, match="unique"):
        service.estimate_demand("PEN-BLU", [record, record])


def test_consolidation_and_all_unit_discount():
    products = [product(sku) for sku in ("PEN-BLU", "notebooks", "markers")]
    offers = [offer(sku, "desk", price, fee=20, shipping=30, free_shipping_at=600, minimum=100,
                    price_breaks=[{"min_units": 500, "price": ".95"}] if sku == "PEN-BLU" else [])
              for sku, price in zip(("PEN-BLU", "notebooks", "markers"), (1, 3, 2))]
    service = InventoryService(Stub(products, offers))
    lines = [line(p["sku"], 100) for p in products]
    assert service.order_total_cost("desk", lines)["total"] == "620.00"
    assert sum(Decimal(service.order_total_cost("desk", [item])["total"]) for item in lines) == 750
    assert service.order_total_cost("desk", [line("PEN-BLU", 500)])["merchandise"] == "475.00"


@pytest.mark.parametrize("units", [0, -1, 100.5, 100.0, True, "100"])
def test_strict_integer_quantities(units):
    with pytest.raises(ValidationError):
        line("paper", units)


def test_invalid_basket_packs_moq_and_duplicate():
    service = InventoryService(Stub([product("paper")], [offer("paper", "north", 5)]))
    for lines in ([line("paper", 101)], [line("paper", 90)], [line("paper", 100), line("paper", 100)]):
        with pytest.raises(ValueError):
            service.order_total_cost("north", lines)


@pytest.mark.parametrize("status,expected", [("sent", "2026-03-04"), ("draft", "2026-03-02")])
def test_stockout_receipt_at_start_of_due_date(status, expected):
    order = {"status": status, "due_on": "2026-03-02", "lines": [{"sku": "paper", "units": 40, "unit_price": 5}],
             "merchandise": 200, "fee": 0, "shipping": 0, "total": 200}
    sales = [{"sku": "paper", "day": "2026-02-28", "units": 1800}]
    service = InventoryService(Stub([product("paper", on_hand=20)], sales=sales, orders=[order]))
    assert service.predict_stockout("paper")["stockout_on"] == expected


def test_disruption_switches_supplier_reports_gap_and_enforces_remaining_cap():
    offers = [offer("paper", "north", 5, lead_days=2, effective_lead_days=21),
              offer("paper", "west", "5.60", pack=20)]
    sales = [{"sku": "paper", "day": "2026-02-28", "units": 1800}]
    service = InventoryService(Stub([product("paper", on_hand=20, reserved=1100)], offers, sales))
    result = service.plan_orders()
    assert result["orders"][0]["supplier"] == "west"
    assert result["outcomes"][0]["units"] == 100
    assert result["outcomes"][0]["delivery_gap"] == "2026-03-02"
    assert result["outcomes"][0]["alternatives"][0]["effective_lead_days"] == 21


def test_budget_planner_shrinks_by_packs_and_groups_orders():
    products = [product("paper", on_hand=20), product("markers", on_hand=40)]
    offers = [offer(sku, "desk", 5, fee=20, shipping=30, free_shipping_at=600) for sku in ("paper", "markers")]
    sales = [{"sku": sku, "day": "2026-02-28", "units": 1800} for sku in ("paper", "markers")]
    service = InventoryService(Stub(products, offers, sales, reserved=18050))
    result = service.plan_orders()
    assert [item["sku"] for item in result["outcomes"]] == ["paper", "markers"]
    assert len(result["orders"]) == 1
    assert len(result["orders"][0]["lines"]) == 2
    assert Decimal(result["total"]) <= 1950
    assert any(item["reduced"] for item in result["outcomes"])


def test_structured_tools_and_rpc_inputs():
    stub = Stub([product("paper")], [offer("paper", "north", 5)])
    stub.draft = dict(merchandise=500, fee=0, shipping=0, total=500)
    tools = {tool.name: tool for tool in build_tools(InventoryService(stub))}
    assert {"receive_due", "reset_scenario", "advance_clock"}.isdisjoint(tools)
    for tool in tools.values():
        assert {"sql", "key", "budget", "cap", "client_key"}.isdisjoint(tool.args)
        assert tool.args_schema.model_json_schema()["type"] == "object"
    output = tools["create_purchase_order"].invoke({
        "run_id": str(RUN), "supplier": "north",
        "lines": [{"sku": "paper", "units": 100}],
    })
    assert output["total"] == "500.00"
    assert stub.calls[-1] == ("inventory_create_draft", {
        "p_run": str(RUN), "p_key": "disruption:north", "p_supplier": "north",
        "p_lines": [{"sku": "paper", "units": 100}],
    })


def test_model_registry_matches_assignment_and_keeps_order_lookup():
    stub = Stub([product("paper")])
    service = InventoryService(stub)
    names = [tool.name for tool in build_tools(service)]
    assert names == [
        "list_inventory", "get_sales_history", "get_supplier_options",
        "get_supplier_messages", "estimate_demand", "calculate_eoq", "reorder_point",
        "predict_stockout", "order_total_cost", "plan_orders", "create_purchase_order",
        "send_purchase_order", "cancel_purchase_order", "log_decision",
    ]
    assert service.list_orders(RUN) == []
    assert stub.calls == [("inventory_list_orders", {"p_run": str(RUN)})]


def test_all_tools_reject_unexpected_top_level_fields_before_rpc():
    stub = Stub([product("paper")])
    for tool in build_tools(InventoryService(stub)):
        assert tool.args_schema.model_json_schema()["additionalProperties"] is False
        for field in ("sql", "client_key", "budget_override", "quantity_cap_override", "unexpected"):
            with pytest.raises(ValidationError) as error:
                tool.invoke({field: "placeholder"})
            assert any(
                issue["loc"] == (field,) and issue["type"] == "extra_forbidden"
                for issue in error.value.errors()
            )
    assert stub.calls == []


def test_nested_order_lines_and_sales_ids_reject_unexpected_fields():
    stub = Stub([product("PEN-BLU")])
    tools = {tool.name: tool for tool in build_tools(InventoryService(stub))}
    cases = [
        ("create_purchase_order", {
            "run_id": str(RUN), "supplier": "desk",
            "lines": [{"sku": "PEN-BLU", "units": 100, "quantity_cap_override": 5000}],
        }, ("lines", 0, "quantity_cap_override")),
        ("estimate_demand", {
            "sku": "PEN-BLU",
            "exclude": [{"sku": "PEN-BLU", "day": "2026-02-14", "sql": "placeholder"}],
        }, ("exclude", 0, "sql")),
    ]
    for name, payload, location in cases:
        with pytest.raises(ValidationError) as error:
            tools[name].invoke(payload)
        assert any(
            issue["loc"] == location and issue["type"] == "extra_forbidden"
            for issue in error.value.errors()
        )
    assert stub.calls == []


@pytest.mark.parametrize("key", [
    "sb_secret_" + "T" * 32,
    ".".join(("eyJhbGciOiJIUzI1NiJ9", "eyJyb2xlIjoic2VydmljZV9yb2xlIn0", "synthetic")),
], ids=["modern-secret-format", "legacy-service-role-format"])
def test_real_supabase_constructor_supports_sync_options_and_privileged_key_formats(monkeypatch, key):
    from httpx import Headers

    monkeypatch.setenv("SUPABASE_URL", "https://fqztfufxfwsacmkthjsq.supabase.co")
    monkeypatch.setenv("SUPABASE_KEY", key)
    service = InventoryService.from_environment()
    request = service._client.rpc("inventory_snapshot", {}).request
    # This builds a request only. No credential is sent and no RPC executes.
    assert Headers(request.headers).get("apikey") == key
    assert service._client.options.auto_refresh_token is False
    assert service._client.options.persist_session is False


@pytest.mark.parametrize("error, expected", [
    (AttributeError("sensitive placeholder", name="storage"), "synchronous ClientOptions is missing storage"),
    (ValueError("sensitive placeholder"), "ValueError during local client construction"),
])
def test_supabase_initialization_error_is_diagnostic_and_redacted(monkeypatch, error, expected):
    import supabase

    monkeypatch.setenv("SUPABASE_URL", "https://fqztfufxfwsacmkthjsq.supabase.co")
    monkeypatch.setenv("SUPABASE_KEY", "sensitive placeholder")

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(supabase, "create_client", fail)
    with pytest.raises(RuntimeError, match=expected) as caught:
        InventoryService.from_environment()
    assert "sensitive placeholder" not in str(caught.value)
    assert caught.value.__suppress_context__
