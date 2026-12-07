"""Operator-only entry points. Keep this module outside the model tool registry."""

from uuid import UUID

import psycopg
from psycopg.conninfo import conninfo_to_dict

from inventory_agent import advance_simulation
from inventory_service import InventoryService, secret


def _operator_connection():
    dsn = secret("SUPABASE_OPERATOR_DATABASE_URL")
    try:
        info = conninfo_to_dict(dsn)
        host = info.get("host", "")
        direct = host == "db.fqztfufxfwsacmkthjsq.supabase.co"
        pooler = host.endswith(".pooler.supabase.com") and info.get("user", "").endswith(".fqztfufxfwsacmkthjsq")
        if not (direct or pooler) or any(key in info for key in ("hostaddr", "service")):
            raise ValueError
        return psycopg.connect(dsn)
    except Exception:
        raise RuntimeError("Configure an operator connection to the selected Homework 5 project") from None


def reset_scenario(scenario: str, seed: int = 0) -> UUID:
    """Restore a scenario and return the new run UUID."""
    with _operator_connection() as conn:
        try:
            return conn.execute("select inventory.reset_demo_seeded(%s,%s)", (scenario, seed)).fetchone()[0]
        except psycopg.Error:
            raise RuntimeError("Scenario reset failed") from None


def advance_clock(run_id: UUID, days: int, *, expected_date: str):
    """Advance from the date the operator inspected and return the actual activity."""
    with _operator_connection() as conn:
        return advance_simulation(conn, run_id, expected_date, days)


def receive_due(service: InventoryService, run_id: UUID) -> int:
    """Receive due orders once, after the operator advances the clock."""
    return service._rpc("inventory_receive_due", p_run=str(run_id))
