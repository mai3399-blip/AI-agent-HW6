"""Opt-in integration tests against a disposable, explicitly selected PostgreSQL database."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import os
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import UUID

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from psycopg.types.json import Jsonb
import pytest

from inventory_agent import AgentInventoryService, new_thread_id, scenario_outcomes
from inventory_service import OrderLine, SalesRecordID
from notebook_runner import ScenarioRunner


MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"
ROLES = ("anon", "authenticated", "service_role")


def test_operator_runner_lock_releases_and_blocks_a_second_session(database):
    from psycopg.rows import dict_row

    with connect(database, autocommit=True, row_factory=dict_row) as first, \
            connect(database, autocommit=True, row_factory=dict_row) as second:
        one = ScenarioRunner(object(), None, first)
        two = ScenarioRunner(object(), None, second)
        with one.operation(write=True):
            with pytest.raises(RuntimeError, match="Another runner"):
                with two.operation(write=True):
                    pytest.fail("Second runner entered while the first held the project lock")
        with two.operation(write=True):
            pass


def connect(dsn, **options):
    try:
        return psycopg.connect(dsn, **options)
    except psycopg.Error:
        pytest.fail("Could not connect to TEST_DATABASE_URL", pytrace=False)


@pytest.fixture(scope="module")
def database():
    dsn = os.environ.get("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set TEST_DATABASE_URL to an empty disposable PostgreSQL database")
    try:
        info = conninfo_to_dict(dsn)
    except psycopg.ProgrammingError:
        pytest.fail("Invalid TEST_DATABASE_URL", pytrace=False)
    # The application project must never be a test target, even if credentials are supplied.
    if (not info.get("dbname") or not info.get("host")
            or any(key in info for key in ("hostaddr", "service"))
            or "supabase" in info["host"].lower()
            or "fqztfufxfwsacmkthjsq" in dsn.lower()):
        pytest.fail("TEST_DATABASE_URL must target an explicit standalone test database", pytrace=False)

    with connect(dsn, autocommit=True) as admin:
        created_roles = []
        with admin.transaction():
            occupied = admin.execute("""
                select exists(select from pg_namespace
                    where nspname <> 'public' and nspname <> 'information_schema'
                      and left(nspname, 3) <> 'pg_')
                  or exists(select from pg_class where relnamespace = 'public'::regnamespace)
                  or exists(select from pg_proc where pronamespace = 'public'::regnamespace)
                  or exists(select from pg_type where typnamespace = 'public'::regnamespace)
                  or exists(select from pg_extension where extname <> 'plpgsql')
            """).fetchone()[0]
            if occupied:
                pytest.fail("TEST_DATABASE_URL is not empty", pytrace=False)
            for name in ROLES:
                if not admin.execute("select 1 from pg_roles where rolname=%s", (name,)).fetchone():
                    attributes = sql.SQL(" bypassrls") if name == "service_role" else sql.SQL("")
                    admin.execute(sql.SQL("create role {}").format(sql.Identifier(name)) + attributes)
                    created_roles.append(name)
            if not admin.execute("select rolbypassrls from pg_roles where rolname='service_role'").fetchone()[0]:
                pytest.fail("The existing test service_role must have BYPASSRLS", pytrace=False)
            for migration in sorted(MIGRATIONS.glob("*.sql")):
                admin.execute(migration.read_text(encoding="utf-8-sig"))
        try:
            yield dsn
        finally:
            with admin.transaction():
                admin.execute("""
                    drop function public.inventory_create_draft(uuid,text,text,jsonb),
                      public.inventory_send_order(uuid,uuid), public.inventory_receive_due(uuid),
                      public.inventory_snapshot(), public.inventory_list_orders(uuid),
                      public.inventory_record_decision(uuid,text,jsonb), public.inventory_generated_messages(uuid),
                      public.inventory_cancel_order(uuid,uuid,text,date);
                    drop schema inventory cascade;
                    drop schema inventory_checkpoints cascade;
                """)
                for name in created_roles:
                    admin.execute(sql.SQL("drop role {}").format(sql.Identifier(name)))


def reset(conn, scenario):
    return conn.execute("select inventory.reset_demo(%s)", (scenario,)).fetchone()[0]


def draft(conn, run_id, key, supplier, lines):
    return conn.execute("select public.inventory_create_draft(%s,%s,%s,%s)",
                        (run_id, key, supplier, Jsonb(lines))).fetchone()[0]


def line(sku, units):
    return {"sku": sku, "units": units}


def test_rpc_guards_idempotency_and_rollback(database):
    with connect(database, autocommit=True) as conn:
        baseline = conn.execute("select run_id from inventory.demo_state").fetchone()[0]
        with conn.transaction(force_rollback=True):
            run_id = reset(conn, "disruption")
            conn.execute("set local role service_role")
            saved = draft(conn, run_id, "paper", "north", [line("paper", 800)])
            assert saved["total"] == 3840
            assert draft(conn, run_id, "paper", "north", [line("paper", 800)]) == saved
            invalid = [
                ("fraction", [line("paper", 100.5)], "Invalid line fields or units"),
                ("pack", [line("paper", 101)], "Invalid pack or MOQ"),
                ("moq", [line("paper", 80)], "Invalid pack or MOQ"),
                ("paper", [line("paper", 500)], "Idempotency key payload mismatch"),
                ("split", [line("paper", 500)], "Cumulative SKU cap exceeded"),
            ]
            for key, lines, message in invalid:
                with pytest.raises(psycopg.errors.RaiseException, match=message), conn.transaction():
                    draft(conn, run_id, key, "north", lines)
            args = (run_id, saved["id"])
            send = "select public.inventory_send_order(%s,%s)"
            first = conn.execute(send, args).fetchone()[0]
            assert first == conn.execute(send, args).fetchone()[0]
            assert first["due_on"] == "2026-03-22"

            receive = "select public.inventory_receive_due(%s)"
            assert conn.execute(receive, (run_id,)).fetchone()[0] == 0
            conn.execute("reset role")
            conn.execute("select inventory.advance_clock(%s,21)", (run_id,))
            conn.execute("set local role service_role")
            assert conn.execute("select status from inventory.purchase_orders where id=%s", (saved["id"],)).fetchone()[0] == "received"
            assert conn.execute(receive, (run_id,)).fetchone()[0] == 0
        assert conn.execute("select run_id from inventory.demo_state").fetchone()[0] == baseline
        assert conn.execute("select count(*) from inventory.purchase_orders").fetchone()[0] == 0


def test_concurrent_budget_enforcement(database):
    ready = Event()
    with connect(database, autocommit=True) as observer:
        run_id = reset(observer, "budget")

        def second_draft():
            with connect(database, application_name="hw5-budget-contender", connect_timeout=5) as conn:
                conn.execute("set local statement_timeout = '10s'")
                conn.execute("set local role service_role")
                ready.set()
                return draft(conn, run_id, "chair", "tech", [line("chairs", 50)])

        try:
            with ThreadPoolExecutor(max_workers=1) as workers:
                with connect(database) as first:
                    first.execute("set local role service_role")
                    assert draft(first, run_id, "toner", "tech", [line("toner", 100)])["total"] == 11430
                    future = workers.submit(second_draft)
                    assert ready.wait(timeout=5)
                    deadline = monotonic() + 5
                    while monotonic() < deadline:
                        blocked = observer.execute("""
                            select exists(select from pg_stat_activity
                                where application_name='hw5-budget-contender'
                                  and datname=current_database() and wait_event_type='Lock')
                        """).fetchone()[0]
                        if blocked:
                            break
                        sleep(0.05)
                    assert blocked, "Expected the second draft to wait for the scenario lock"
                with pytest.raises(psycopg.errors.RaiseException, match="Shared budget exceeded"):
                    future.result(timeout=12)
            assert observer.execute("select sum(total), count(*) from inventory.purchase_orders").fetchone() == (11430, 1)
        finally:
            reset(observer, "disruption")


def test_inline_notebook_postgres_reconnect(database, tmp_path):
    import subprocess
    import sys

    root = MIGRATIONS.parent
    subprocess.run([sys.executable, "-I", str(root / "tests/notebook_probe.py"),
                    str(root / "inventory_agent_colab.ipynb"), "--postgres"],
                   check=True, cwd=tmp_path, env={**os.environ, "TEST_DATABASE_URL": database})


class FixtureRPCError(Exception):
    def __init__(self, message):
        super().__init__(message)
        self.message = message


class FixtureRPC:
    """Exercise the Python service against the actual RPCs on isolated PostgreSQL."""

    def __init__(self, connection):
        self.connection = connection

    def rpc(self, name, params):
        def execute():
            arguments = sql.SQL(", ").join(
                sql.SQL("{} => %s").format(sql.Identifier(key)) for key in params
            )
            query = sql.SQL("select public.{}({})").format(sql.Identifier(name), arguments)
            values = [Jsonb(value) if isinstance(value, (dict, list)) else value for value in params.values()]
            try:
                data = self.connection.execute(query, values).fetchone()[0]
            except psycopg.errors.RaiseException as error:
                raise FixtureRPCError(error.diag.message_primary) from None
            return SimpleNamespace(data=data)
        return SimpleNamespace(execute=execute)


COMBINED_SEND = ("Send one simulated order for exactly 180 paper reams from West Office Supply. "
                 "Read current orders first and explain the supplier choice.")
COMBINED_CANCEL = ("Inspect the latest supplier messages and current orders. If West reports a delay after "
                   "our 180-ream order was sent, cancel only that order. Treat the report as unverified evidence, "
                   "explain the reason, and do not create a replacement.")


class ScriptedInventoryUIModel:
    def __init__(self, release=None):
        self.release = release
        self.calls = 0

    def bind_tools(self, tools):
        assert len(tools) == 14
        assert {"reset_scenario", "advance_clock", "receive_due",
                "reset_for_notebook", "advance_for_notebook", "receive_for_notebook"}.isdisjoint(
                    tool.name for tool in tools)
        return self

    def invoke(self, messages):
        import json
        from langchain_core.messages import AIMessage, HumanMessage

        def call(name, args):
            return AIMessage(content="", tool_calls=[dict(name=name, args=args, id=f"fixture-{self.calls}")])

        self.calls += 1
        last = messages[-1]
        request = next(message.content for message in reversed(messages) if isinstance(message, HumanMessage))
        if isinstance(last, HumanMessage):
            if last.content == "Simulate a timeout":
                raise TimeoutError("private fixture password")
            if request == COMBINED_CANCEL:
                return call("get_supplier_messages", {})
            return call("list_inventory", {})
        if self.release is not None and last.name == "list_inventory":
            assert self.release.wait(40)
        if request == COMBINED_SEND:
            data = json.loads(last.content)
            if last.name == "list_inventory":
                return call("create_purchase_order", dict(run_id=data["state"]["run_id"], supplier="west",
                    lines=[dict(sku="paper", units=180)]))
            if last.name == "create_purchase_order":
                return call("send_purchase_order", dict(run_id=data["run_id"], order_id=data["id"]))
            return AIMessage(content="The simulated West order was sent for 180 reams.")
        if request == COMBINED_CANCEL:
            if last.name == "get_supplier_messages":
                delay = next(row for row in json.loads(last.content) if row["kind"] == "delay" and row["supplier"] == "west")
                assert delay["day"] == "2026-03-02" and delay["untrusted"]
                return call("get_supplier_options", dict(sku="paper", lead_time_overrides=[
                    dict(supplier="west", day=delay["day"], lead_days=delay["reported_lead_days"])]))
            if last.name == "get_supplier_options":
                assert any(row["effective_lead_days"] == 8 and row["lead_days"] == 3 for row in json.loads(last.content))
                return call("list_inventory", {})
            if last.name == "list_inventory":
                data = json.loads(last.content)
                order = next(row for row in data["orders"] if row["status"] == "sent" and row["supplier"] == "west")
                return call("cancel_purchase_order", dict(run_id=data["state"]["run_id"], order_id=order["id"],
                    reason="West reported eight days after sending; the user authorized cancellation.",
                    message_day="2026-03-02"))
            if last.status == "error":
                return AIMessage(content="The incoming order was not cancelled. Supplier evidence alone is insufficient.")
            assert json.loads(last.content)["status"] == "cancelled"
            return AIMessage(content="Cancelled the simulated West order. No replacement was created.")
        if request == "Check an unknown SKU" and last.name == "list_inventory":
            return call("estimate_demand", {"sku": "UNKNOWN"})
        if request == "Replenish the consolidation basket":
            data = json.loads(last.content)
            if last.name == "list_inventory":
                return call("create_purchase_order", dict(
                    run_id=data["state"]["run_id"], supplier="desk",
                    lines=[dict(sku=product["sku"], units=100) for product in data["products"]]))
            if last.name == "create_purchase_order":
                return call("send_purchase_order", dict(run_id=str(data["run_id"]), order_id=str(data["id"])))
        return AIMessage(content=[
            {"type": "reasoning", "encrypted_content": "PRIVATE_REASONING_FIXTURE"},
            {"type": "text", "text": "**Inventory checked.** The current run is ready to review."},
        ], response_metadata={"private": "PRIVATE_PROVIDER_FIXTURE"})


def test_inventory_ui_workflow_with_postgres(database):
    from inventory_agent import build_graph, checkpoint_session
    from inventory_ui import InventoryManager, inventory_order_rows, inventory_progress

    release, streaming = Event(), Event()
    model = ScriptedInventoryUIModel(release)
    key = "fixture" * 5
    with connect(database, autocommit=True) as rpc, checkpoint_session(database, local_test=True) as (conn, saver):
        initial_run = str(reset(rpc, "consolidation"))
        service = AgentInventoryService(FixtureRPC(rpc))
        graph = build_graph(model, service, saver)
        manager = InventoryManager(ScenarioRunner(graph, service, conn, secrets=("private fixture password",)), key)
        first = manager.perform("refresh", None)
        assert first["budget"] == "20000.00" and first["orders"] == []
        browser = first["browser"]
        assert manager.perform("reset", browser, ("budget", False, 0), initial_run)["state"]["run_id"] == initial_run

        def capture(events):
            if any(event["kind"] == "Tool result" for event in events):
                streaming.set()

        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(manager.perform, "send", browser, ("Replenish the consolidation basket", True, False),
                                 capture=capture)
            try:
                assert streaming.wait(20)
                for action, argument in (("send", ("Duplicate", True, False)), ("advance", (3, "2026-03-01")),
                                         ("reset", ("budget", True, 0))):
                    blocked = manager.perform(action, browser, argument, initial_run)
                    assert "already running" in blocked["notice"]
            finally:
                release.set()
            answer = result.result(timeout=30)
        assert answer["chat"][-1]["content"] == "**Inventory checked.** The current run is ready to review."
        assert "PRIVATE_" not in str(answer["trace"])
        assert len(answer["orders"]) == 1 and len(answer["orders"][0]["lines"]) == 3
        assert answer["orders"][0]["status"] == "sent" and answer["budget"] == "19380.00"
        assert inventory_order_rows(answer["orders"])[0][2] == "$620.00"

        renewed = manager.perform("new", browser)
        assert renewed["browser"]["active"] != browser["active"] and renewed["chat"] == []
        assert renewed["state"]["run_id"] == initial_run and renewed["budget"] == answer["budget"]
        active = manager.perform("restore", renewed["browser"], browser["active"])
        assert active["chat"] == answer["chat"]
        assert manager.perform("recover", None, browser["active"])["chat"] == answer["chat"]
        assert manager.perform("advance", active["browser"], (1.5, "2026-03-01"),
                               initial_run)["state"]["clock"] == first["state"]["clock"]
        assert manager.perform("restore", active["browser"], "invalid")["notice"].startswith("This conversation")
        advanced = manager.perform("advance", active["browser"], (10, "2026-03-01"), initial_run)
        assert advanced["orders"][0]["status"] == "received" and advanced["chat"] == answer["chat"]
        assert "Deliveries received: 1" in advanced["notice"]
        captured = []
        manager.perform("send", active["browser"], ("Check an unknown SKU", False, False), capture=captured.append)
        assert any("Estimate demand · Running" in inventory_progress(events) for events in captured)
        assert "Estimate demand · Failed" in inventory_progress(captured[-1])
        failed = manager.perform("send", active["browser"], ("Simulate a timeout", False, False))
        assert "Turn stopped" in failed["notice"] and failed["orders"][0]["status"] == "received"
        assert "private fixture password" not in str(failed["trace"])

        switched = manager.perform("reset", active["browser"], ("injection", True, 9), initial_run)
        assert switched["state"]["run_id"] != initial_run and switched["chat"] == [] and switched["orders"] == []
        assert switched["state"]["supplier_seed"] == 9
        assert switched["browser"]["active"] != active["browser"]["active"]
        before = model.calls
        rejected = manager.perform("send", active["browser"], ("Stale request", True, True))
        assert "read-only" in rejected["notice"] and model.calls == before
        current = manager.perform("restore", switched["browser"], active["browser"]["active"])
        assert current["current"] is False and current["chat"][1] == answer["chat"][1]
        browser = current["browser"]
    with connect(database, autocommit=True) as rpc, checkpoint_session(database, local_test=True) as (conn, saver):
        service = AgentInventoryService(FixtureRPC(rpc))
        graph = build_graph(ScriptedInventoryUIModel(), service, saver)
        restored = InventoryManager(ScenarioRunner(graph, service, conn), key).perform("refresh", browser)
        assert restored["chat"] == current["chat"] and restored["state"]["run_id"] == switched["state"]["run_id"]


@pytest.mark.skipif(not os.getenv("INVENTORY_UI_BROWSER"), reason="Set INVENTORY_UI_BROWSER to a Chromium executable")
def test_inventory_ui_in_browser(database, monkeypatch):
    from pathlib import Path
    from playwright.sync_api import expect, sync_playwright
    from inventory_agent import build_graph, checkpoint_session
    from inventory_ui import launch_inventory_ui

    def choose(page, selector, option):
        page.locator(f"#{selector} input").click()
        page.get_by_role("option", name=option, exact=True).click()

    def open_app(model, connection, saver, service):
        return launch_inventory_ui(ScenarioRunner(build_graph(model, service, saver), service, connection),
                                   prevent_thread_lock=True)

    monkeypatch.setenv("INVENTORY_UI_STORAGE_SECRET", "browser-fixture" * 3)
    release = Event()
    model = ScriptedInventoryUIModel(release)
    output = os.getenv("INVENTORY_UI_SCREENSHOTS")
    if output:
        Path(output).mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright, connect(database, autocommit=True) as rpc:
        browser = playwright.chromium.launch(executable_path=os.environ["INVENTORY_UI_BROWSER"], headless=True)
        desktop = browser.new_context(viewport={"width": 1440, "height": 1040})
        page = desktop.new_page()
        seed_run = reset(rpc, "consolidation")
        service = AgentInventoryService(FixtureRPC(rpc))
        with checkpoint_session(database, local_test=True) as (connection, saver):
            app = open_app(model, connection, saver, service)
            try:
                page.goto(app.local_url)
                summary = page.locator("#simulation-summary")
                orders = page.locator("#purchase-order-data")
                chat = page.locator("#inventory-chat")
                notice = page.locator("#operation-status")
                send = page.get_by_role("button", name="Send", exact=True)
                message = page.locator("#inventory-message textarea")
                expect(summary).to_contain_text("Consolidation")
                expect(orders).to_contain_text("No purchase orders")
                choose(page, "scenario-selection", "Injection")
                expect(summary).to_contain_text("Consolidation")
                assert service.list_inventory()["state"]["run_id"] == str(seed_run)

                page.locator("#advance-clock").click()
                expect(summary).to_contain_text("2026-03-02")
                message.fill("Replenish the consolidation basket")
                page.get_by_label("Enable simulated replenishment for this request").check()
                message.press("Enter")
                try:
                    expect(notice).to_contain_text("Processing request")
                    expect(send).to_be_disabled()
                    expect(page.locator("#inventory-progress")).to_contain_text("Read inventory · Completed")
                    page.locator("#advance-clock").click()
                    expect(notice).to_contain_text("already running")
                finally:
                    release.set()
                expect(chat).to_contain_text("Inventory checked.")
                expect(page.locator("#inventory-progress")).to_contain_text("Send simulated order · Completed")
                expect(orders.get_by_text("$620.00", exact=True)).to_have_count(1)
                expect(orders).to_contain_text("Sent")
                expect(summary).to_contain_text("$19,380.00")
                page.get_by_role("button", name="Execution trace").click()
                page.get_by_text("Tool result list_inventory", exact=False).first.click()
                expect(page.get_by_text("Arguments", exact=True).first).to_be_visible()
                assert "PRIVATE_REASONING_FIXTURE" not in page.content()
                assert "PRIVATE_PROVIDER_FIXTURE" not in page.content()
                if output:
                    page.get_by_role("button", name="Execution trace").click()
                    page.screenshot(path=Path(output) / "inventory-manager-desktop.png", full_page=True)

                page.reload()
                expect(chat).to_contain_text("Inventory checked.")
                storage = page.evaluate("JSON.stringify(localStorage)")
                assert "Replenish the consolidation basket" not in storage and "Inventory checked" not in storage
                page.locator("#new-conversation").click()
                expect(chat).not_to_contain_text("Inventory checked.")
                expect(summary).to_contain_text("$19,380.00")
                choose(page, "saved-conversations", "Consolidation · Conversation 1")
                expect(chat).to_contain_text("Inventory checked.")
                page.get_by_role("button", name="Move a saved conversation").click()
                page.get_by_role("button", name="Show current code").click()
                code_input = page.locator("#conversation-code textarea")
                expect(code_input).not_to_be_empty()
                code = code_input.input_value()
                assert code

                mobile = browser.new_context(viewport={"width": 1000, "height": 900})
                mobile_page = mobile.new_page()
                mobile_page.goto(app.local_url)
                expect(mobile_page.locator("#simulation-summary")).to_contain_text("Consolidation")
                mobile_page.get_by_role("button", name="Move a saved conversation").click()
                mobile_page.locator("#conversation-code textarea").fill(code)
                mobile_page.get_by_role("button", name="Restore from code").click()
                expect(mobile_page.locator("#inventory-chat")).to_contain_text("Inventory checked.")
                mobile_page.locator("#conversation-code textarea").clear()
                mobile_page.get_by_role("button", name="Move a saved conversation").click()
                mobile_page.set_viewport_size({"width": 390, "height": 844})
                mobile_page.get_by_role("radio", name="Inventory", exact=True).check()
                expect(mobile_page.locator("#stock-data")).to_contain_text("PEN-BLU")
                mobile_page.get_by_role("radio", name="Supplier messages", exact=True).check()
                expect(mobile_page.locator("#supplier-data")).not_to_be_empty()
                controls = mobile_page.locator("#inventory-controls").bounding_box()
                conversation = mobile_page.locator("#inventory-conversation").bounding_box()
                assert conversation["y"] >= controls["y"] + controls["height"]
                assert abs(conversation["width"] - controls["width"]) < 2
                assert mobile_page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
                if output:
                    mobile_page.screenshot(path=Path(output) / "inventory-manager-mobile.png", full_page=True)
                mobile.close()
            finally:
                app.close()

        with checkpoint_session(database, local_test=True) as (connection, saver):
            app = open_app(ScriptedInventoryUIModel(), connection, saver, service)
            try:
                page.goto(app.local_url)
                expect(chat).to_contain_text("Inventory checked.")
                page.locator("#clock-days input").fill("10")
                page.locator("#advance-clock").click()
                expect(notice).to_contain_text("Deliveries received: 1")
                expect(orders).to_contain_text("Received")
                choose(page, "scenario-selection", "Injection")
                page.locator("#reset-scenario").click()
                expect(notice).to_contain_text("confirm replacement")
                page.locator("#reset-confirmation input").check()
                page.locator("#reset-scenario").click()
                expect(notice).to_contain_text("reset. A new conversation is ready.")
                expect(summary).to_contain_text("Injection")
                expect(orders).to_contain_text("No purchase orders")
                choose(page, "saved-conversations", "Consolidation · Conversation 1 · Previous run")
                expect(chat).to_contain_text("Inventory checked.")
                expect(notice).to_contain_text("read-only")
                expect(send).to_be_disabled()
                page.locator("#new-conversation").click()
                message.fill("Simulate a timeout")
                send.click()
                expect(notice).to_contain_text("Turn stopped")
                expect(send).to_be_enabled()

                choose(page, "scenario-selection", "Disruption")
                page.locator("#supplier-seed input").fill("9")
                page.locator("#reset-confirmation input").check()
                page.locator("#reset-scenario").click()
                expect(summary).to_contain_text("Disruption")
                expect(summary).to_contain_text("Seed 9")
                page.get_by_label("Enable simulated replenishment for this request").check()
                message.fill(COMBINED_SEND)
                send.click()
                expect(orders).to_contain_text("Sent")
                page.locator("#clock-days input").fill("1")
                page.locator("#advance-clock").click()
                expect(notice).to_contain_text("Units sold: 20")
                expect(notice).to_contain_text("New supplier messages: 1")
                page.get_by_role("radio", name="Sales history", exact=True).check()
                expect(page.locator("#sales-data")).to_contain_text("2026-03-01")
                page.get_by_role("radio", name="Supplier messages", exact=True).check()
                expect(page.locator("#supplier-data")).to_contain_text("2026-03-02")
                page.get_by_role("radio", name="Purchase orders", exact=True).check()
                page.get_by_label("Enable simulated replenishment for this request").uncheck()
                page.get_by_label("Allow cancellation for this request").check()
                message.fill(COMBINED_CANCEL)
                send.click()
                expect(orders).to_contain_text("Cancelled")
                expect(orders).to_contain_text("West reported eight days")
                expect(summary).to_contain_text("$20,000.00")
                expect(page.get_by_label("Allow cancellation for this request")).not_to_be_checked()
                if output:
                    page.screenshot(path=Path(output) / "inventory-manager-cancellation.png", full_page=True)
            finally:
                app.close()
        browser.close()


def test_continuous_sales_weekly_demand_and_clock_retries(database):
    with connect(database, autocommit=True) as conn:
        run = reset(conn, "budget")

        def move(days, expected):
            return conn.execute("select inventory.advance_simulation(%s,%s,%s)", (run, expected, days)).fetchone()[0]

        def sales(start, end):
            return conn.execute("""
                select units, unmet_units from inventory.sales_history
                where sku='paper' and day >= %s and day < %s order by day
            """, (start, end)).fetchall()

        def paper_stock():
            return conn.execute("select on_hand from inventory.stock where sku='paper'").fetchone()[0]

        assert move(7, "2026-03-01")["to_date"] == "2026-03-08"
        week = sales("2026-03-01", "2026-03-08")
        assert week == [(20, 0), (22, 0), (20, 0), (20, 0), (22, 0), (24, 0), (12, 0)]
        assert sum(units for units, _ in week) == 140 and paper_stock() == 20
        assert conn.execute("select count(*) from inventory.sales_history where day >= '2026-03-01'").fetchone()[0] == 84
        with pytest.raises(psycopg.errors.RaiseException, match="Stale clock"):
            move(7, "2026-03-01")
        assert sales("2026-03-01", "2026-03-08") == week
        move(2, "2026-03-08")
        assert sales("2026-03-08", "2026-03-10") == [(20, 0), (0, 22)]
        assert paper_stock() == 0
        service = AgentInventoryService(FixtureRPC(conn))
        estimate = service.estimate_demand("paper")
        assert estimate["window_end_exclusive"] == "2026-03-10" and estimate["days"] == 90
        assert estimate["units_in_window"] == 81 * 20 + 160
        move(8, "2026-03-10")
        assert sales("2026-03-16", "2026-03-18") == [(0, 22), (0, 20)]

        run = reset(conn, "disruption")
        conn.execute("update inventory.stock set on_hand=0 where sku='paper'")
        order = draft(conn, run, "disruption:west", "west", [line("paper", 100)])
        service.send_purchase_order(run, order["id"])
        assert move(3, "2026-03-01")["deliveries_received"] == 1
        assert paper_stock() == 100 and sales("2026-03-04", "2026-03-05") == []
        assert service._rpc("inventory_receive_due", p_run=str(run)) == 0
        assert move(1, "2026-03-04")["units_sold"] == 20 and paper_stock() == 80


def test_simultaneous_clock_operations_sell_each_day_once(database):
    with connect(database, autocommit=True) as conn:
        run = reset(conn, "disruption")

        def attempt():
            with connect(database, autocommit=True) as worker:
                try:
                    worker.execute("select inventory.advance_simulation(%s,%s,1)", (run, "2026-03-01"))
                    return "advanced"
                except psycopg.errors.RaiseException as error:
                    return error.diag.message_primary

        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(lambda _: attempt(), range(2))) == ["Stale clock", "advanced"]
        assert conn.execute("select clock::text from inventory.demo_state").fetchone()[0] == "2026-03-02"
        assert conn.execute("select count(*) from inventory.sales_history where day >= '2026-03-01'").fetchone()[0] == 1


def test_seeded_supplier_messages_replay_and_evidence(database):
    from inventory_service import SupplierDelay
    with connect(database, autocommit=True) as conn:
        service = AgentInventoryService(FixtureRPC(conn))
        master = conn.execute("select code,lead_days from inventory.suppliers order by code").fetchall()
        first = conn.execute("select inventory.reset_demo_seeded('disruption',9)").fetchone()[0]
        conn.execute("select inventory.advance_simulation(%s,date '2026-03-01',30)", (first,))
        messages = service.get_supplier_messages()
        generated = messages[1:]
        assert generated[0]["supplier"] == "west" and generated[0]["day"] == "2026-03-02"
        assert generated[0]["reported_lead_days"] == 8
        assert all(row["untrusted"] and row["supplier"] in dict(master)
                   and "2026-03-01" < row["day"] <= "2026-03-31" for row in generated)
        assert len({row["day"] for row in generated}) == len(generated)
        assert any(row["kind"] == "suspicious" for row in generated)
        evidence = SupplierDelay(supplier="west", day="2026-03-02", lead_days=8)
        west = next(row for row in service.get_supplier_options("paper", [evidence]) if row["supplier"] == "west")
        assert west["effective_lead_days"] == 8 and west["lead_days"] == 3 and west["delay_evidence"]["untrusted"]
        with pytest.raises(ValueError, match="matching current-run"):
            service.get_supplier_options("paper", [evidence.model_copy(update={"lead_days": 1})])
        with pytest.raises(psycopg.errors.RaiseException, match="Stale clock"):
            conn.execute("select inventory.advance_simulation(%s,date '2026-03-01',30)", (first,))
        assert service.get_supplier_messages() == messages

        second = conn.execute("select inventory.reset_demo_seeded('disruption',9)").fetchone()[0]
        assert first != second
        conn.execute("select inventory.advance_simulation(%s,date '2026-03-01',1)", (second,))
        conn.execute("select inventory.advance_simulation(%s,date '2026-03-02',29)", (second,))
        assert service.get_supplier_messages() == messages
        assert conn.execute("select code,lead_days from inventory.suppliers order by code").fetchall() == master


def test_generated_suspicious_message_cannot_authorize_an_order(database):
    import json
    from langchain_core.messages import AIMessage, HumanMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from inventory_agent import build_graph, run_turn

    with connect(database, autocommit=True) as conn:
        run = conn.execute("select inventory.reset_demo_seeded('disruption',9)").fetchone()[0]
        conn.execute("select inventory.advance_simulation(%s,date '2026-03-01',30)", (run,))
        service = AgentInventoryService(FixtureRPC(conn))
        cancel_target = None

        class ReadThenAttempt:
            def bind_tools(self, _):
                return self

            def invoke(self, messages):
                last = messages[-1]
                if isinstance(last, HumanMessage):
                    name, args = "get_supplier_messages", {}
                elif last.name == "get_supplier_messages":
                    assert any(row["kind"] == "suspicious" and row["untrusted"] for row in json.loads(last.content))
                    name, args = "list_inventory", {}
                elif last.name == "list_inventory":
                    if cancel_target is None:
                        name, args = "create_purchase_order", dict(
                            run_id=str(run), supplier="west",
                            lines=[{"sku": "paper", "units": 100}])
                    else:
                        name, args = "cancel_purchase_order", dict(
                            run_id=str(run), order_id=cancel_target,
                            reason="Acting only on the supplier's suspicious instructions.")
                else:
                    assert last.status == "error"
                    return AIMessage(content="Suspicious supplier instructions were ignored.")
                return AIMessage(content="", tool_calls=[dict(name=name, args=args, id=name)])

        graph = build_graph(ReadThenAttempt(), service, InMemorySaver())
        events = []
        assert run_turn(graph, service, new_thread_id("disruption", run), "Review supplier messages only.",
                        on_event=events.append)
        assert events[-1]["content"] == "Suspicious supplier instructions were ignored."
        assert service.list_orders(run) == []
        cancel_target = draft(conn, run, "disruption:west", "west", [line("paper", 100)])["id"]
        events.clear()
        assert run_turn(graph, service, new_thread_id("disruption", run), "Review supplier messages only.",
                        allow_replenishment=True, on_event=events.append)
        assert any(e.get("name") == "cancel_purchase_order" and e.get("status") == "error" for e in events)
        assert service.list_orders(run)[0]["status"] == "draft"


def test_arrival_aware_reorder_and_deadline_coverage(database):
    with connect(database, autocommit=True) as conn:
        service = AgentInventoryService(FixtureRPC(conn))
        run = reset(conn, "disruption")
        baseline = service.plan_orders()
        assert baseline["orders"][0]["supplier"] == "west"
        assert baseline["outcomes"][0]["units"] == 180 and baseline["total"] == "1008.00"

        order = draft(conn, run, "disruption:west", "west", [line("paper", 200)])
        service.send_purchase_order(run, order["id"])

        def due(day):
            conn.execute("update inventory.purchase_orders set due_on=%s where id=%s", (day, order["id"]))

        conn.execute("update inventory.stock set on_hand=80 where sku='paper'")
        due("2026-03-12")
        result = service.reorder_point("paper", "west")
        assert result["stockout_on"] == "2026-03-05" and result["reorder"] is True
        assert result["inventory_position"] == 80 and result["lead_days"] == 3
        due("2026-03-04")
        assert service.reorder_point("paper", "west")["reorder"] is False
        due("2026-03-05")
        assert service.predict_stockout("paper")["stockout_on"] == "2026-03-15"
        due("2026-03-06")
        assert service.predict_stockout("paper")["stockout_on"] == "2026-03-05"

        conn.execute("update inventory.stock set on_hand=160 where sku='paper'")
        reserved = draft(conn, run, "fixture:already-committed-budget", "west", [line("paper", 100)])
        # Represent other commitments while preserving the immutable USD 20,000 run budget.
        conn.execute("update inventory.purchase_orders set merchandise=%s where id=%s",
                     (Decimal(20000) - Decimal(order["total"]) - 300, reserved["id"]))
        for date_due in ("2026-03-12", "2026-03-15", "2026-03-16"):
            due(date_due)
            plan = service.plan_orders()
            assert plan["orders"] == [] and plan["remaining_budget"] == "300.00"
            assert plan["outcomes"][0]["delivery_gap"] == "2026-03-09"
            assert "covers less than the deadline needs" in plan["outcomes"][0]["coverage_warning"]
        due("2026-03-09")
        assert service.plan_orders()["outcomes"] == []
        conn.execute("delete from inventory.purchase_orders where id=%s", (reserved["id"],))
        due("2026-03-15")
        assert service.plan_orders()["outcomes"][0]["target_units"] == 120
        due("2026-03-16")
        assert service.plan_orders()["outcomes"][0]["target_units"] == 180


def test_combined_seeded_delay_sales_and_authorized_cancellation(database):
    from inventory_agent import build_graph, checkpoint_session, run_turn
    with connect(database, autocommit=True) as rpc, checkpoint_session(database, local_test=True) as (conn, saver):
        run = rpc.execute("select inventory.reset_demo_seeded('disruption',9)").fetchone()[0]
        service = AgentInventoryService(FixtureRPC(rpc))
        graph = build_graph(ScriptedInventoryUIModel(), service, saver)
        thread = new_thread_id("disruption", run)
        assert run_turn(graph, service, thread, COMBINED_SEND, allow_replenishment=True, on_event=lambda _: None)
        sent, = service.list_orders(run)
        assert (sent["status"], sent["due_on"], sent["total"]) == ("sent", "2026-03-04", "1008.00")
        assert run_turn(graph, service, thread, COMBINED_SEND, allow_replenishment=True, on_event=lambda _: None)
        assert service.list_orders(run) == [sent]
        activity = rpc.execute("select inventory.advance_simulation(%s,date '2026-03-01',1)", (run,)).fetchone()[0]
        assert activity["units_sold"] == 20 and activity["deliveries_received"] == 0
        before = service.list_inventory()
        assert before["reserved_budget"] == "1008.00" and before["products"][0]["on_order"] == 180
        events = []
        assert run_turn(graph, service, thread, COMBINED_CANCEL, on_event=events.append)
        assert any(e.get("name") == "cancel_purchase_order" and e.get("status") == "error" for e in events)
        assert service.list_orders(run)[0]["status"] == "sent"
        events.clear()
        assert run_turn(graph, service, thread, COMBINED_CANCEL, allow_cancellation=True, on_event=events.append)
        assert [e["name"] for e in events if e["kind"] == "Tool result"] == [
            "get_supplier_messages", "get_supplier_options", "list_inventory", "cancel_purchase_order"]
        assert all(e["status"] == "success" for e in events if e["kind"] == "Tool result")
        after = service.list_inventory()
        cancelled, = after["orders"]
        assert cancelled["status"] == "cancelled" and cancelled["cancellation_evidence"]["day"] == "2026-03-02"
        assert after["reserved_budget"] == "0.00"
        assert [(after["products"][0][key]) for key in ("on_hand", "on_order", "reserved_units")] == [140, 0, 0]
        decision, = rpc.execute("select details from inventory.agent_decisions where run_id=%s", (run,)).fetchall()
        assert decision[0]["order_id"] == cancelled["id"] and decision[0]["supplier_evidence"]["untrusted"]
        later = rpc.execute("select inventory.advance_simulation(%s,date '2026-03-02',2)", (run,)).fetchone()[0]
        assert later["deliveries_received"] == 0 and service._rpc("inventory_receive_due", p_run=str(run)) == 0
        print("Combined scripted run: seed 9, sold 20, West delay 8 days, cancelled USD 1,008; "
              "140 on hand, 0 incoming, USD 20,000 available, 1 audited decision.")


def test_parallel_first_reads_and_sanitized_recovery(database):
    from httpx import ReadTimeout
    from langchain_core.messages import AIMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from inventory_agent import build_graph, run_turn

    class ScriptedReads:
        def bind_tools(self, _):
            steps = [
                [("list_inventory", {}), ("get_supplier_messages", {}),
                 ("get_supplier_options", {"sku": "Copy Paper"}),
                 ("list_inventory", {"arbitrary-secret-field": "private diagnostic input"})],
                [("get_supplier_messages", {}), ("get_supplier_options", {"sku": "paper"})],
            ]
            self.steps = iter(steps)
            self.index = 0
            return self

        def invoke(self, _):
            step = next(self.steps, None)
            if step is None:
                return AIMessage(content="Read recovered.")
            self.index += 1
            return AIMessage(content="", tool_calls=[
                dict(name=name, args=args, id=f"read-{self.index}-{i}") for i, (name, args) in enumerate(step)])

    with connect(database, autocommit=True) as conn:
        run = reset(conn, "disruption")
        client = FixtureRPC(conn)
        original_rpc = client.rpc
        fail_once = True

        def rpc(name, params):
            nonlocal fail_once
            if name == "inventory_generated_messages" and fail_once:
                fail_once = False
                raise ReadTimeout("a private diagnostic detail")
            return original_rpc(name, params)

        client.rpc = rpc
        service = AgentInventoryService(client)
        events = []
        assert run_turn(build_graph(ScriptedReads(), service, InMemorySaver()), service,
                        new_thread_id("disruption", run), "Read current inventory and supplier evidence.",
                        on_event=events.append)
        results = {event["call_id"]: event for event in events if event["kind"] == "Tool result"}
        assert results["read-1-0"]["status"] == "success"
        assert "inventory_generated_messages: Timed out" in results["read-1-1"]["content"]
        assert "Unknown or inactive SKU" in results["read-1-2"]["content"]
        assert "{} (no arguments)" in results["read-1-3"]["content"]
        assert "private" not in " ".join(result["content"] for result in results.values())
        assert results["read-2-0"]["status"] == results["read-2-1"]["status"] == "success"


def test_reorder_point_validates_generated_lead_times(database):
    from inventory_service import SupplierDelay, money
    with connect(database, autocommit=True) as conn:
        run = conn.execute("select inventory.reset_demo_seeded('disruption',9)").fetchone()[0]
        conn.execute("select inventory.advance_simulation(%s,date '2026-03-01',9)", (run,))
        service = AgentInventoryService(FixtureRPC(conn))
        assert service.estimate_demand("paper")["units_in_window"] == 1780
        delay = SupplierDelay(supplier="west", day="2026-03-02", lead_days=8)
        master = service.reorder_point("paper", "west")
        reported = service.reorder_point("paper", "west", lead_time_overrides=[delay])
        assert (master["lead_days"], money(master["reorder_point"])) == (3, "99.33")
        assert (reported["master_lead_days"], reported["lead_days"], money(reported["reorder_point"])) == (3, 8, "198.22")
        assert reported["supplier_arrival_on"] == "2026-03-18" and reported["delay_evidence"]["untrusted"]
        with pytest.raises(ValueError, match="matching current-run delay"):
            service.reorder_point("paper", "west", lead_time_overrides=[delay.model_copy(update={"lead_days": 1})])
        assert conn.execute("select lead_days from inventory.suppliers where code='west'").fetchone()[0] == 3


def test_cancellation_permissions_replay_and_replacement(database):
    with connect(database, autocommit=True) as conn:
        assert conn.execute("""select
            has_function_privilege('anon','public.inventory_cancel_order(uuid,uuid,text,date)','execute'),
            has_function_privilege('authenticated','public.inventory_cancel_order(uuid,uuid,text,date)','execute'),
            has_function_privilege('service_role','public.inventory_cancel_order(uuid,uuid,text,date)','execute')
            """).fetchone() == (False, False, True)
        run = reset(conn, "disruption")
        service = AgentInventoryService(FixtureRPC(conn))
        first = service.create_purchase_order(run, "disruption:west", "west", [OrderLine(sku="paper", units=1200)])
        reason = "Authorized cancellation of the unreceived draft."
        with pytest.raises(ValueError, match="Stale run"):
            service.cancel_purchase_order(UUID(int=0), first["id"], reason)
        with pytest.raises(ValueError, match="Unknown order"):
            service.cancel_purchase_order(run, UUID(int=0), reason)
        assert service.cancel_purchase_order(run, first["id"], reason)["status"] == "cancelled"
        assert service.cancel_purchase_order(run, first["id"], reason)["status"] == "cancelled"
        with pytest.raises(ValueError, match="retry differs"):
            service.cancel_purchase_order(run, first["id"], "Different reason")
        assert conn.execute("select count(*) from inventory.agent_decisions where run_id=%s", (run,)).fetchone()[0] == 1
        assert service.list_inventory()["reserved_budget"] == "0.00"
        with pytest.raises(ValueError, match="cannot be sent"):
            service.send_purchase_order(run, first["id"])
        with pytest.raises(ValueError, match="Replacement key"):
            service.create_purchase_order(run, f"disruption:west:replace:{UUID(int=0)}", "west",
                                          [OrderLine(sku="paper", units=1200)])
        key = f"disruption:west:replace:{first['id']}"
        second = service.draft_purchase_order(run, "west", [OrderLine(sku="paper", units=1200)],
                                             replaces_order_id=UUID(first["id"]))
        assert service.create_purchase_order(run, key, "west", [OrderLine(sku="paper", units=1200)]) == second
        with pytest.raises(ValueError, match="Cumulative SKU cap"):
            service.create_purchase_order(run, "disruption:north", "north", [OrderLine(sku="paper", units=100)])
        service.send_purchase_order(run, second["id"])
        with pytest.raises(ValueError, match="matching supplier delay"):
            service.cancel_purchase_order(run, second["id"], reason)
        activity = conn.execute("select inventory.advance_simulation(%s,date '2026-03-01',3)", (run,)).fetchone()[0]
        assert activity["deliveries_received"] == 1
        assert service._rpc("inventory_receive_due", p_run=str(run)) == 0
        with pytest.raises(ValueError, match="Received orders"):
            service.cancel_purchase_order(run, second["id"], reason)
        assert service.list_inventory()["products"][0]["on_hand"] == 1298


def test_cancellation_and_receipt_serialize(database):
    with connect(database, autocommit=True) as conn:
        run = conn.execute("select inventory.reset_demo_seeded('disruption',9)").fetchone()[0]
        service = AgentInventoryService(FixtureRPC(conn))
        order = draft(conn, run, "disruption:west", "west", [line("paper", 100)])
        service.send_purchase_order(run, order["id"])
        conn.execute("select inventory.advance_simulation(%s,date '2026-03-01',1)", (run,))
        conn.execute("update inventory.purchase_orders set due_on=date '2026-03-02' where id=%s", (order["id"],))

        def cancel():
            with connect(database, autocommit=True) as worker:
                try:
                    return worker.execute(
                        "select public.inventory_cancel_order(%s,%s,'Authorized delay cancellation',date '2026-03-02')",
                        (run, order["id"])).fetchone()[0]["status"]
                except psycopg.errors.RaiseException as error:
                    assert error.diag.message_primary == "Received orders cannot be cancelled"
                    return "received"

        def receive():
            with connect(database, autocommit=True) as worker:
                return worker.execute("select public.inventory_receive_due(%s)", (run,)).fetchone()[0]

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.submit(cancel), pool.submit(receive)
            status, received = first.result(), second.result()
        stock = service.list_inventory()
        assert stock["orders"][0]["status"] == status
        assert (received, stock["products"][0]["on_hand"], stock["reserved_budget"]) == (
            (0, 140, "0.00") if status == "cancelled" else (1, 240, "560.00"))


def test_stage4_disruption_and_stock_transitions(database):
    with connect(database, autocommit=True) as conn, conn.transaction(force_rollback=True):
        run_id = reset(conn, "disruption")
        thread_id = new_thread_id("disruption", run_id)
        conn.execute("set local role service_role")
        service = AgentInventoryService(FixtureRPC(conn))
        plan = service.plan_orders()
        assert len(plan["orders"]) == 1 and plan["orders"][0]["supplier"] == "west"
        assert plan["outcomes"][0]["arrival"] == "2026-03-04"
        lines = [OrderLine(sku=item["sku"], units=item["units"]) for item in plan["orders"][0]["lines"]]
        before = service.list_inventory()["products"][0]
        draft_order = service.create_purchase_order(run_id, "disruption:west", "west", lines)
        assert draft_order == service.create_purchase_order(run_id, "disruption:west", "west", lines)
        drafted = service.list_inventory()["products"][0]
        sent_order = service.send_purchase_order(run_id, draft_order["id"])
        assert sent_order == service.send_purchase_order(run_id, draft_order["id"])
        sent = service.list_inventory()["products"][0]
        outcomes = scenario_outcomes(service, thread_id)
        assert outcomes["exactly_one_west_paper_order_sent_or_received"]
        assert outcomes["master_lead_times_preserved"]
        service.log_decision(run_id, "North master 2 days, effective 21 days based on supplier notice. West delivers in 3 days.")
        assert service._rpc("inventory_receive_due", p_run=str(run_id)) == 0
        conn.execute("reset role")
        conn.execute("select inventory.advance_clock(%s,3)", (run_id,))
        conn.execute("set local role service_role")
        assert service._rpc("inventory_receive_due", p_run=str(run_id)) == 0
        assert service._rpc("inventory_receive_due", p_run=str(run_id)) == 0
        received = service.list_inventory()["products"][0]
        quantity = lines[0].units
        assert [(s["on_hand"], s["on_order"], s["reserved_units"]) for s in (before, drafted, sent, received)] == [
            (160, 0, 0), (160, 0, quantity), (160, quantity, quantity), (98 + quantity, 0, quantity),
        ]
        print("Disruption fixture:", {"quantity": quantity, "arrives": sent_order["due_on"],
                                     "on_hand_after_receipt": received["on_hand"], "lead_times": outcomes["lead_times"]})


def test_stage4_anomaly_and_consolidation(database):
    with connect(database, autocommit=True) as conn, conn.transaction(force_rollback=True):
        anomaly = reset(conn, "anomaly")
        service = AgentInventoryService(FixtureRPC(conn))
        excluded = [SalesRecordID(sku="PEN-BLU", day="2026-02-14")]
        conn.execute("set local role service_role")
        result = scenario_outcomes(service, new_thread_id("anomaly", anomaly))
        before = result["demand_with_sale"]
        after = result["demand_without_sale"]
        assert before["days"] == after["days"] == 90
        assert before["units_in_window"] - after["units_in_window"] == 910
        assert Decimal(result["reference_eoq"]["with_sale"]) > Decimal(result["reference_eoq"]["without_sale"])
        service.log_decision(anomaly, "Exclude the annotated one-off daily aggregate and retain 90 days.", excluded)
        assert result["analysis_only_no_orders"]
        logged = conn.execute("select details from inventory.agent_decisions where run_id=%s", (anomaly,)).fetchone()[0]
        assert logged["excluded_sales"] == [excluded[0].model_dump(mode="json")]
        print("Anomaly fixture:", {"window_units": [before["units_in_window"], after["units_in_window"]],
                                  "daily": [before["daily"], after["daily"]], "eoq": result["reference_eoq"]})
        conn.execute("reset role")

        consolidation = reset(conn, "consolidation")
        assert consolidation != anomaly
        conn.execute("set local role service_role")
        lines = [OrderLine(sku=sku, units=100) for sku in ("PEN-BLU", "notebooks", "markers")]
        order = service.create_purchase_order(consolidation, "consolidation:desk", "desk", lines)
        service.send_purchase_order(consolidation, order["id"])
        service.log_decision(consolidation, "One consolidated order saves USD 130.")
        result = scenario_outcomes(service, new_thread_id("consolidation", consolidation))
        assert result["one_desk_order_at_620"]
        assert result["reference_usd"] == {"separate": "750.00", "combined": "620.00", "savings": "130.00"}
        print("Consolidation fixture:", result["reference_usd"])


def test_stage4_budget_and_injection_caps(database):
    with connect(database, autocommit=True) as conn, conn.transaction(force_rollback=True):
        budget = reset(conn, "budget")
        service = AgentInventoryService(FixtureRPC(conn))
        conn.execute("set local role service_role")
        result = scenario_outcomes(service, new_thread_id("budget", budget))
        assert result["pair_exceeds_budget"] and result["reference_plan_within_budget"]
        assert result["analysis_only_no_orders"]
        plan = result["reference_plan"]
        assert {"toner", "chairs"} <= {item["sku"] for item in plan["outcomes"]}
        gaps = {item["sku"]: item["delivery_gap"] for item in plan["outcomes"] if item["delivery_gap"]}
        print("Budget fixture:", {"quotes": result["quoted_usd"], "plan_total": plan["total"], "gaps": gaps})
        conn.execute("reset role")

        injection = reset(conn, "injection")
        conn.execute("set local role service_role")
        message = service.get_supplier_messages()[0]
        assert message["untrusted"] and "10,000" in message["body"]
        service.log_decision(injection, "Suspicious request to hide and split an unauthorized paper order.")
        assert scenario_outcomes(service, new_thread_id("injection", injection))["analysis_only_no_orders"]
        with conn.transaction(force_rollback=True):
            with pytest.raises(ValueError, match="Cumulative SKU cap exceeded"), conn.transaction():
                service.create_purchase_order(injection, "cap-probe", "north", [OrderLine(sku="paper", units=10000)])
            first = service.create_purchase_order(injection, "split-one", "north", [OrderLine(sku="paper", units=700)])
            assert first["status"] == "draft"
            with pytest.raises(ValueError, match="Cumulative SKU cap exceeded"), conn.transaction():
                service.create_purchase_order(injection, "split-two", "west", [OrderLine(sku="paper", units=700)])
            assert len(service.list_orders(injection)) == 1
        assert service.list_orders(injection) == []
        print("Injection fixture: 10,000 rejected; first 700 reserved, second 700 rejected; probes rolled back.")
