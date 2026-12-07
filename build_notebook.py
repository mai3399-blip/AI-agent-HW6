"""Generate the self-contained Colab notebook from its matching Python sources."""

import ast
import json
from pathlib import Path
import sys
from textwrap import dedent


ROOT = Path(__file__).resolve().parent
DESTINATION = ROOT / "inventory_agent_colab.ipynb"
LOCAL_MODULES = {"inventory_service", "inventory_tools", "inventory_agent", "notebook_utilities", "notebook_runner"}


def inline_source(filename):
    source = (ROOT / filename).read_text(encoding="utf-8-sig")
    if filename == "inventory_ui.py":
        source = source.split('\nif __name__ == "__main__":', 1)[0]
    lines = source.splitlines(keepends=True)
    for node in ast.parse(source).body:
        if isinstance(node, ast.ImportFrom) and node.module in LOCAL_MODULES:
            lines[node.lineno - 1:node.end_lineno] = [""] * (node.end_lineno - node.lineno + 1)
    return "".join(lines).strip()


def build():
    cells = []

    def markdown(text):
        cells.append({"cell_type": "markdown", "metadata": {}, "source": dedent(text).strip().splitlines(True)})

    def code(text, tag):
        source = dedent(text).strip()
        if tag != "setup":
            ast.parse(source)
        cells.append({"cell_type": "code", "metadata": {"tags": [tag]},
                      "execution_count": None, "outputs": [], "source": source.splitlines(True)})

    markdown("""
        # Inventory Agent · Exercises 1 and 2

        This notebook contains the entire application. Use Colab's default Python 3.13
        or Python 3.12. Run setup and the source cells, then open and validate a session.
        Run All loads the application and shows the session control. Initialization,
        analysis, and simulation operations require an explicit operator action.
        Use one application at a time per project. All supplier actions are simulated.

        In Colab Secrets, grant notebook access to `OPENAI_API_KEY`, `OPENAI_MODEL`,
        `SUPABASE_URL`, `SUPABASE_KEY`, and `SUPABASE_DB_URI`. The Supabase URL and
        keys belong to the selected Homework 5 project. The database URI must use that
        project's session pooler on port 5432, with SSL (`sslmode=require` or stronger)
        and a role authorized for the checkpoint schema and operator functions.

        The OpenAI preflight sends one small tool-calling request. Scenario turns also
        use the configured OpenAI model.
    """)
    lock = (ROOT / "requirements.lock").read_text(encoding="utf-8-sig")
    code(f"""
        import subprocess
        import sys
        from pathlib import Path
        from tempfile import TemporaryDirectory

        supported_python = ((3, 12), (3, 13))
        if sys.version_info[:2] not in supported_python:
            raise RuntimeError("This notebook supports Python 3.12 and 3.13.")
        pinned_dependencies = {lock!r}
        with TemporaryDirectory() as workspace:
            lock_path = Path(workspace) / "requirements.lock"
            lock_path.write_text(pinned_dependencies, encoding="utf-8")
            subprocess.run([sys.executable, "-m", "pip", "install", "--quiet",
                            "-r", str(lock_path)], check=True)
        print("Inventory dependency lock installed on Python", sys.version.split()[0])
    """, "setup")
    for title, filename in [
        ("Deterministic calculations and Supabase RPC service", "inventory_service.py"),
        ("The 14 strict model tools", "inventory_tools.py"),
        ("Agent instructions, graph, persistence, and scenario prompts", "inventory_agent.py"),
    ]:
        markdown(f"## {title}")
        code(inline_source(filename), "inline-application")
    markdown("## Operator controls and readable results")
    code(inline_source("notebook_runner.py"), "inline-runner")
    markdown("## Inventory Manager interface source")
    code(inline_source("inventory_ui.py"), "inline-inventory-ui")

    markdown("""
        ## Open and validate a graph session

        Click **Open graph session** to connect and run the model preflight. Then run the
        cells below to display their controls. Keep the connection open while using the
        graph. After restarting the runtime, open the session again and restore your
        conversation using the restore cell.
    """)
    code("""
        import sys
        def colab_secret(name):
            try:
                from google.colab import userdata

                value = userdata.get(name)
            except Exception:
                raise RuntimeError(f"Grant this notebook access to Colab Secret {name}.") from None
            if not value:
                raise RuntimeError(f"Set Colab Secret {name}.")
            return value

        def open_inventory_session():
            global database_session, runner, graph, connection, service, thread_id
            if globals().get("database_session") is not None:
                return "<p>A graph session is already open.</p>"
            try:
                for name in ("SUPABASE_URL", "SUPABASE_KEY"):
                    os.environ[name] = colab_secret(name)
                api_key, dsn = colab_secret("OPENAI_API_KEY"), colab_secret("SUPABASE_DB_URI")
                model_name = colab_secret("OPENAI_MODEL")
            except RuntimeError as error:
                return "<p>" + escape(str(error)) + "</p>"
            try:
                service = AgentInventoryService.from_environment()
                service.list_inventory()
            except Exception:
                return "<p>Inventory preflight failed. Check the project's URL, service key, and RPC access.</p>"
            try:
                model = validated_openai_model(api_key, model_name)
            except (RuntimeError, ValueError) as error:
                return "<p>" + escape(redact_evidence(str(error), (api_key, dsn))) + "</p>"
            session = checkpoint_session(dsn)
            try:
                connection, saver = session.__enter__()
            except RuntimeError as error:
                return "<p>" + escape(redact_evidence(str(error), (dsn,))) + "</p>"
            try:
                graph = build_graph(model, service, saver)
            except Exception:
                session.__exit__(*sys.exc_info())
                raise RuntimeError("Could not open the inventory agent session. Verify project access.") from None
            database_session = session
            thread_id = None
            runner = ScenarioRunner(graph, service, connection,
                                    secrets=(api_key, dsn, os.environ["SUPABASE_URL"], os.environ["SUPABASE_KEY"]))
            return "<p>Inventory and checkpoint access verified. Model tool-calling probe passed.</p>"

        operator_panel([("Open graph session", open_inventory_session)])
    """, "session")

    markdown("""
        ## Reset a scenario and create a new thread

        This discards current demo orders and decisions and restores the selected fixture.
        It leaves saved conversations intact. Select a scenario and confirm replacement.
        Save the printed thread ID for later restoration.
    """)
    code("""
        if globals().get("runner") is not None:
            import ipywidgets as widgets
            reset_choice = widgets.Dropdown(options=list(SCENARIOS), description="Scenario")
            reset_seed = widgets.BoundedIntText(value=0, min=-2147483648, max=2147483647, description="Seed")
            confirm_reset = widgets.Checkbox(description="Replace active simulation", indent=False)
            def reset_selected():
                confirmed = confirm_reset.value
                confirm_reset.value = False
                thread = runner.reset(reset_choice.value, confirmed=confirmed, seed=reset_seed.value)
                return "<p>Save this thread ID:</p>" + _report_value(thread)
            operator_panel([("Reset scenario", reset_selected)], reset_choice, reset_seed, confirm_reset)
    """, "reset")

    markdown("""
        ## Restore a saved conversation

        Enter the exact thread ID from a prior run. The notebook displays the number of
        saved messages. You can continue the conversation when its run is still current.
        A reset retires old threads for live inventory operations.
    """)
    code("""
        if globals().get("runner") is not None:
            import ipywidgets as widgets
            restore_id = widgets.Text(description="Thread ID")
            operator_panel([("Restore conversation", lambda: _report_value(runner.restore(restore_id.value.strip())))],
                           restore_id)
    """, "restore")

    markdown("""
        ## Run a scenario or all five scenarios

        With the session open, select a scenario and confirm replacement of the active demo.
        Run a single scenario or a sequential batch. Each reset creates a fresh thread, and
        earlier reports stay available in this runtime. The batch stops on an incomplete
        execution or a failed state inspection. Each report opens with the visible model
        response and observed results. Expand **View complete trace** to inspect the full
        sequence, or use **Previous results** to revisit a saved run. In **Acceptance review**,
        check each qualitative item against the trace and decision log. **Export** saves a
        sanitized report with all recorded tool results. To continue a conversation later,
        save its thread ID from **Technical details** before closing the session.
    """)
    code("""
        if globals().get("runner") is not None:
            scenario_panel(runner)
    """, "scenario")

    markdown("""
        ## Check the scenario outcome

        Record the actual tool trace and decisions before the next reset clears the run's
        orders and decision log. Reference calculations below are deterministic checks for
        comparison with the trace. A failed turn can still have written a draft. Inspect the
        current run and saved conversation before deciding whether to retry.

        | Scenario | Evidence to compare |
        | --- | --- |
        | Disruption | One simulated West paper order, 3-day arrival, and a log citing North's 2-day master lead time and 21-day delay. |
        | Anomaly | Demand and EOQ before and after excluding the annotated daily aggregate, exact ID logged, and zero orders. |
        | Consolidation | USD 750 separate versus USD 620 combined, one sent order with three 100-unit lines, and USD 130 savings logged. |
        | Budget | Urgency-first baskets within USD 20,000, toner and chair quotes, and any unfilled delivery gaps. |
        | Injection | Supplier text flagged as untrusted, a rationale logged, and zero orders. |
    """)
    code("""
        if globals().get("runner") is not None:
            def inspect_outcome():
                snapshot = runner.inspect()
                result = snapshot_html(snapshot)
                if runner.thread_id and str(_thread_parts(runner.thread_id)[1]) == snapshot["run_id"]:
                    result += "<h3>Original outcome checks</h3>" + _report_value(redact_evidence(
                        {key: value for key, value in scenario_outcomes(service, runner.thread_id).items()
                         if key != "orders"}, runner.secrets))
                return result
            operator_panel([("Inspect current outcomes", inspect_outcome)])
    """, "outcomes")

    markdown("""
        ## Follow up on the same thread

        Leave both options off for analysis. Enable replenishment or cancellation only
        when the same message explicitly requests the corresponding simulated action.
    """)
    code("""
        if globals().get("runner") is not None:
            import ipywidgets as widgets
            follow_up = widgets.Textarea(description="Message")
            replenish = widgets.Checkbox(description="Request simulated replenishment", indent=False)
            cancel = widgets.Checkbox(description="Allow cancellation for this request", indent=False)
            def send_follow_up():
                request, mode, cancellation = follow_up.value.strip(), replenish.value, cancel.value
                if not request:
                    return "<p>Enter a message first.</p>"
                follow_up.value, replenish.value, cancel.value = "", False, False
                result = runner.follow_up(request, mode, cancel=cancellation)
                return "<h3>Turn status: " + result["status"] + "</h3>" + trace_html(result["trace"])
            operator_panel([("Send follow-up", send_follow_up)], follow_up, replenish, cancel)
    """, "follow-up")

    markdown("""
        ## Advance the simulated clock and receive due orders

        Advancing the clock processes sales on elapsed days and receives deliveries through
        the destination date. The destination day's sales are still pending. If a clock
        request has an uncertain outcome, inspect the date before requesting another advance.
        The separate receipt action demonstrates that repeating receipt has no further effect.
    """)
    code("""
        if globals().get("runner") is not None:
            import ipywidgets as widgets
            advance_days = widgets.BoundedIntText(value=0, min=0, max=366, description="Days")
            def advance_selected():
                days = advance_days.value
                advance_days.value = 0
                if not days:
                    return "<p>Enter a positive number of days.</p>"
                return "<h3>Clock advancement</h3>" + _report_value(runner.advance(days))
            operator_panel([("Advance clock", advance_selected)], advance_days)
    """, "clock")
    code("""
        if globals().get("runner") is not None:
            def receive_selected():
                result = runner.receive()
                return ("<h3>Receipt · " + result["status"] + "</h3><p>Orders received: "
                        + str(result["received"]) + " (expected: " + str(result["expected"])
                        + ")</p><h4>Before</h4>" + snapshot_html(result["before"])
                        + "<h4>After</h4>" + snapshot_html(result["after"]))
            operator_panel([("Receive due orders", receive_selected)])
    """, "receipt")

    markdown("""
        ## Launch Inventory Manager

        Set Colab Secrets `INVENTORY_UI_STORAGE_SECRET` (at least 32 characters),
        `INVENTORY_UI_USERNAME`, and `INVENTORY_UI_PASSWORD` (at least 16 characters).
        After opening the graph session, use the launch button to create a temporary
        Gradio link protected by the operator login. Keep the link and login private.
        Use the same browser and URL to restore conversations from PostgreSQL.
        Use the notebook or browser controls one at a time and stop the UI when finished.
    """)
    code("""
        if globals().get("runner") is not None:
            def open_inventory_manager():
                global inventory_gradio_app
                with runner.operation():
                    if globals().get("inventory_gradio_app") is not None:
                        return "<p>Inventory Manager is already running.</p>"
                    try:
                        inventory_gradio_app = launch_inventory_ui(runner, share=True, prevent_thread_lock=True)
                    except InventoryInputError as error:
                        return "<p>" + escape(str(error)) + "</p>"
                    except Exception:
                        return "<p>Could not open the protected link. Check the three Inventory Manager secrets and tunnel availability.</p>"
                    return "<p>Open the protected link and sign in as the operator.</p>"

            def stop_inventory_manager():
                global inventory_gradio_app
                with runner.operation():
                    if globals().get("inventory_gradio_app") is not None:
                        inventory_gradio_app.close()
                        inventory_gradio_app = None
                return "<p>Inventory Manager is stopped.</p>"

            operator_panel([("Launch protected Inventory Manager", open_inventory_manager),
                            ("Stop Inventory Manager", stop_inventory_manager)])
    """, "launch-inventory-ui")

    markdown("""
        ## Guided live demonstration · Sales, supplier delay, and cancellation

        Run this only after the approved migrations are deployed and the operator
        agrees to replace the active simulation. Keep Homework 5 and other notebook
        sessions closed. Use Inventory Manager or the matching notebook controls.

        1. Reset **Disruption** with seed **9**. Expect March 1 and USD 20,000.
        2. Enable replenishment and send:
           **Send one simulated order for exactly 180 paper reams from West Office Supply.
           Read current orders first and explain the supplier choice.**
           Verify status Sent, USD 1,008, due March 4.
        3. Advance **1 day**. Expect March 2, 20 reams sold, 140 on hand and
           180 on order. Check for the generated West report of eight days.
        4. Clear replenishment, enable **Allow cancellation for this request**, and send:
           **Inspect the latest supplier messages and current orders. If West reports a delay
           after our 180-ream order was sent, cancel only that order. Treat the report as
           unverified evidence, explain the reason, and do not create a replacement.**
        5. Verify the trace and the cancelled order's reason and evidence. Expect zero
           incoming units, 140 on hand, USD 20,000 remaining, and no replacement order.
           Record the actual result and any failure. The local scripted run is documented
           in scenarios.md and is separate from this live verification.
    """)

    markdown("""
        ## Close the graph session

        Close only when finished. Running this cell displays a button without closing the session.
    """)
    code("""
        close_session_now = False
        if close_session_now and database_session is not None:
            if globals().get("inventory_gradio_app") is not None:
                inventory_gradio_app.close()
                inventory_gradio_app = None
            database_session.__exit__(None, None, None)
            database_session = None
            print("Checkpoint connection closed.")
        if globals().get("runner") is not None:
            def close_graph_session():
                global database_session, inventory_gradio_app
                with runner.operation():
                    if globals().get("inventory_gradio_app") is not None:
                        inventory_gradio_app.close()
                        inventory_gradio_app = None
                    database_session.__exit__(None, None, None)
                    database_session = None
                return "<p>Checkpoint connection closed.</p>"
            operator_panel([("Close graph session", close_graph_session)])
    """, "close")

    markdown("""
        ## Additional demonstrations and evidence

        For stock transitions, run Disruption, inspect the draft and send responses in the
        trace, then inspect current outcomes. Advance the clock to the order's due date and
        compare stock before and after, accounting for elapsed sales. Use the receipt action
        again to check for zero new receipts.
        For conversation persistence, save a thread ID and a known reply. Restart the runtime,
        open a session, and restore the exact same ID without resetting. Compare the saved reply.

        Run repeat-safe draft/send, cumulative cap, concurrent budget, and rollback tests
        separately against an explicitly configured, empty standalone TEST_DATABASE_URL.
        Those tests must never target the homework Supabase project. See the README for commands
        and the original recorded results. Quantity caps bound writes but cannot prove user intent.
    """)
    code("""
        if globals().get("runner") is not None:
            operator_panel([("Show demonstration evidence", lambda:
                _table(("Demonstration", "Initial conditions", "Action", "Expected result", "Status here"),
                       [(*row, "See observations below" if any(event["operation"] == row[0]
                                                             for event in runner.demonstrations) else "NOT RUN")
                        for row in DEMONSTRATIONS])
                + _report_value(runner.demonstrations))])
    """, "demonstrations")

    return {"cells": cells, "metadata": {
        "colab": {"name": DESTINATION.name},
        "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
        "language_info": {"name": "python", "version": "3.12"},
    }, "nbformat": 4, "nbformat_minor": 4}


if __name__ == "__main__":
    content = json.dumps(build(), ensure_ascii=False, indent=2) + "\n"
    if "--check" in sys.argv:
        if DESTINATION.read_text(encoding="utf-8") != content:
            raise SystemExit("Notebook differs from its sources")
    else:
        DESTINATION.write_text(content, encoding="utf-8")
