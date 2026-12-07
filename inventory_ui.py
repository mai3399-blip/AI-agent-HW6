"""Single-operator Gradio interface for the existing inventory graph."""

from hashlib import sha256
from hmac import compare_digest, digest
from html import escape
import math
from queue import Queue
from threading import Thread
from uuid import UUID

import gradio as gr
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from inventory_agent import (
    SCENARIOS, AgentInventoryService, _thread_parts, advance_for_notebook,
    build_graph, checkpoint_session, new_thread_id, read_thread,
    reset_for_notebook, run_turn, validated_openai_model,
)
from inventory_service import decimal, money, secret
from notebook_runner import (
    SCENARIO_LABELS, ScenarioRunner, _table, count_supplier_events, presentation_event, redact_evidence, trace_html,
)


TOOL_LABELS = {
    "list_inventory": "Read inventory",
    "get_sales_history": "Read sales history",
    "get_supplier_messages": "Check supplier messages",
    "get_supplier_options": "Compare suppliers",
    "estimate_demand": "Estimate demand",
    "calculate_eoq": "Calculate order size",
    "reorder_point": "Check reorder point",
    "predict_stockout": "Project stockouts",
    "order_total_cost": "Quote order",
    "plan_orders": "Calculate replenishment plan",
    "create_purchase_order": "Create simulated order",
    "send_purchase_order": "Send simulated order",
    "cancel_purchase_order": "Cancel simulated order",
    "log_decision": "Record decision",
}
UI_SCENARIOS = {key: "Injection" if key == "injection" else value[0] for key, value in SCENARIO_LABELS.items()}
UI_CSS = """
.gradio-container { max-width: 1240px !important; margin: auto !important; }
.inventory-header h1 { margin-bottom: .3rem; letter-spacing: -.035em; }
.inventory-header p { color: #4b536b; }
.inventory-card { background: #fff !important; border: 1px solid #e1e4ef !important;
  border-radius: 16px !important; padding: 14px !important; min-width: 0 !important; }
.inventory-metrics { display: grid; grid-template-columns: repeat(3, minmax(0,1fr)); gap: 10px; }
.inventory-metrics > div { border: 1px solid #e1e4ef; padding: 12px; border-radius: 12px;
  background: white; color: #343a52; overflow-wrap: anywhere; }
.inventory-metrics strong { display: block; color: #312e81; font-size: clamp(1rem,3vw,1.5rem); }
.inventory-meta { margin: 10px 0 0; color: #4b536b; }
.inventory-table .ir-scroll { overflow: auto; max-height: 350px; }
.inventory-table table { width: 100%; border-collapse: collapse; text-align: left; }
.inventory-table th,.inventory-table td { padding: 8px 10px; border-bottom: 1px solid #e5e7f0;
  text-align: left; vertical-align: top; white-space: pre-wrap; overflow-wrap: anywhere; }
.inventory-table th { background: #f2f0ff; color: #24205c; }
.inventory-table p { padding: 6px 8px; }
.inventory-status { min-height: 1.5rem; }
.inventory-compose { align-items: flex-end !important; }
.inventory-compose #send-message { align-self: flex-end; }
.inventory-card input[type=checkbox] { appearance: auto; accent-color: #514bd7;
  width: 1.125rem; height: 1.125rem; flex: 0 0 auto; }
.inventory-card input[type=checkbox]:focus-visible { outline: 2px solid #514bd7; outline-offset: 3px; }
#operation-status:has(.inventory-status:empty) { display: none; }
@media(max-width:600px) {
  #inventory-workspace { display: grid !important; grid-template-columns: minmax(0, 1fr); }
  #inventory-workspace .inventory-card { width: 100% !important; }
  .inventory-card { padding: 8px !important; }
  .inventory-metrics { grid-template-columns: 1fr; gap: 5px; }
  .inventory-metrics > div { display: flex; justify-content: space-between; align-items: center;
    gap: 10px; padding: 8px 10px; }
  .inventory-metrics strong { white-space: nowrap; }
  .inventory-table th { white-space: nowrap; }
}
"""


class InventoryInputError(ValueError):
    """An operator input error with a fixed, safe message."""


def checkpoint_events(messages):
    events = []
    for message in messages:
        if isinstance(message, HumanMessage):
            events.append(dict(kind="User", content=message.content))
        elif isinstance(message, AIMessage):
            events.append(dict(kind="Agent", content=message.content))
            for call in message.tool_calls + message.invalid_tool_calls:
                events.append(dict(kind="Tool call", name=call.get("name"), call_id=call.get("id"),
                                   content=call.get("args"), status=(
                                       "invalid arguments" if call in message.invalid_tool_calls else None)))
        elif isinstance(message, ToolMessage):
            events.append(dict(kind="Tool result", name=message.name, call_id=message.tool_call_id,
                               content=message.content, status=message.status))
    return events


def inventory_order_rows(orders):
    rows = []
    for order in orders:
        cancellation = order.get("cancellation_reason") or ""
        if evidence := order.get("cancellation_evidence"):
            cancellation += f"\n{evidence['day']} · {evidence['supplier']} delay report"
        rows.append((order["supplier"], "\n".join(f"{line['sku']} × {line['units']}" for line in order["lines"]),
                     f"${order['total']}", order.get("due_on") or "—", order["status"].title(), cancellation or "—"))
    return rows


def inventory_progress(events):
    results = {event.get("call_id"): event for event in events if event["kind"] == "Tool result"}
    lines = []
    for event in events:
        if event["kind"] == "Tool call":
            result = results.get(event.get("call_id"))
            state = "Running"
            if event.get("status") == "invalid arguments":
                state = "Failed"
            elif result:
                state = "Completed" if result.get("status") == "success" else "Failed"
            lines.append(f"- {TOOL_LABELS.get(event.get('name'), 'Agent tool')} · {state}")
    return "\n".join(lines)


class InventoryManager:
    def __init__(self, runner, storage_secret):
        if len(storage_secret) < 32:
            raise InventoryInputError("Set INVENTORY_UI_STORAGE_SECRET to at least 32 characters.")
        self.runner = runner
        self.service = runner.service
        self.signing_key = storage_secret.encode()
        self.browser_key = sha256(b"inventory-ui browser storage\0" + self.signing_key).hexdigest()

    def _sign(self, thread):
        return thread + "." + digest(self.signing_key, b"inventory-ui/v1\0" + thread.encode(), "sha256").hex()

    def _check(self, token):
        if isinstance(token, str) and len(token) < 200:
            thread, _, _ = token.partition(".")
            try:
                _thread_parts(thread)
                if compare_digest(token, self._sign(thread)):
                    return thread
            except (ValueError, TypeError):
                pass
        return None

    def _browser(self, data):
        data = data if isinstance(data, dict) else {}
        saved = data.get("saved")
        saved = list(dict.fromkeys(token for token in saved[:40] if self._check(token))) if isinstance(saved, list) else []
        active = data.get("active")
        return {"saved": saved, "active": active if isinstance(active, str) and active in saved else None}

    def _new(self, browser, state=None, thread=None):
        token = self._sign(thread or new_thread_id(state["scenario"], state["run_id"]))
        browser["saved"] = [token, *browser["saved"]][:40]
        browser["active"] = token

    @staticmethod
    def _current(thread, state):
        scenario, run_id = _thread_parts(thread)
        return (scenario, str(run_id)) == (state["scenario"], state["run_id"])

    def _view(self, browser, notice, live=(), prior_turns=0):
        data = self.service.list_inventory()
        state = data["state"]
        if not browser["active"]:
            self._new(browser, state)
        thread = self._check(browser["active"])
        saved = read_thread(self.runner.graph, thread)
        history = [presentation_event(event, self.runner.secrets) for event in checkpoint_events(saved)]
        if live:
            # Prefer actual streamed events for the last turn, including errors and pending output.
            start = max((i for i, event in enumerate(history) if event["kind"] == "User"), default=len(history))
            if live[0]["kind"] == "User":
                user_count = sum(event["kind"] == "User" for event in history)
                if user_count > prior_turns:
                    history = history[:start]
                history.extend(live)
            else:
                history.extend(live)
        chat = [{"role": "user" if event["kind"] == "User" else "assistant", "content": event["content"]}
                for event in history if event["kind"] in {"User", "Agent"} and event["content"]]
        current = self._current(thread, state)
        if not current:
            notice += " This conversation is from an earlier run and is read-only. Start a new conversation to send."
        choices = []
        for number, token in enumerate(reversed(browser["saved"]), 1):
            saved_id = self._check(token)
            scenario, _ = _thread_parts(saved_id)
            past = "" if self._current(saved_id, state) else " · Previous run"
            choices.append((f"{UI_SCENARIOS[scenario]} · Conversation {number}{past}", token))
        messages = self.service.get_supplier_messages()
        return dict(browser=browser, choices=list(reversed(choices)), chat=chat, trace=history,
                    state=state, orders=redact_evidence(data["orders"], self.runner.secrets), products=data["products"],
                    sales=self.service.list_simulated_sales(),
                    messages=redact_evidence(messages, self.runner.secrets), notice=notice.strip(),
                    budget=money(decimal(state["budget"]) - decimal(data["reserved_budget"])), current=current)

    def perform(self, action, data, argument=None, expected_run=None, capture=None):
        browser = self._browser(data)
        live = []
        prior = 0
        notice = ""
        try:
            with self.runner.operation(write=True):
                try:
                    if action == "restore":
                        if argument not in browser["saved"]:
                            raise InventoryInputError("This conversation is unavailable in this browser.")
                        browser["active"] = argument
                        notice = "Conversation restored."
                    elif action == "recover":
                        thread = self._check(argument.strip()) if isinstance(argument, str) else None
                        if not thread or not read_thread(self.runner.graph, thread):
                            raise InventoryInputError("Enter a valid saved conversation code from this Inventory Manager.")
                        token = self._sign(thread)
                        browser["saved"] = [token, *(saved for saved in browser["saved"] if saved != token)][:40]
                        browser["active"] = token
                        notice = "Conversation restored."
                    elif action != "refresh":
                        state = self.service.list_inventory()["state"]
                        if action == "new":
                            self._new(browser, state)
                            notice = "New conversation ready."
                        elif action == "reset":
                            scenario, confirmed, seed = argument
                            if confirmed is not True or scenario not in SCENARIOS:
                                raise InventoryInputError("Select a scenario and confirm replacement first.")
                            if (type(seed) not in {int, float} or not math.isfinite(seed)
                                    or not -2147483648 <= seed <= 2147483647 or int(seed) != seed):
                                raise InventoryInputError("Enter a whole-number seed between −2,147,483,648 and 2,147,483,647.")
                            if expected_run != state["run_id"]:
                                raise InventoryInputError("The run changed. Review the refreshed state before resetting.")
                            thread = reset_for_notebook(self.runner.connection, scenario, int(seed))
                            self._new(browser, thread=thread)
                            notice = f"{UI_SCENARIOS[scenario]} reset. A new conversation is ready."
                        elif action == "advance":
                            days, expected_date = argument
                            if (type(days) not in {int, float} or not math.isfinite(days)
                                    or not 1 <= days <= 366 or int(days) != days):
                                raise InventoryInputError("Enter 1 to 366 whole days.")
                            if (expected_run, expected_date) != (state["run_id"], state["clock"]):
                                raise InventoryInputError("The simulation changed. Review the refreshed state before advancing.")
                            operator_thread = new_thread_id(state["scenario"], state["run_id"])
                            run_id = UUID(state["run_id"])
                            before = self.service.list_orders(run_id)
                            activity = advance_for_notebook(self.runner.connection, operator_thread, int(days), expected_date)
                            pending = {order["id"] for order in before if order["status"] == "sent"}
                            deliveries = [order for order in self.service.list_orders(run_id)
                                          if order["id"] in pending and order["status"] == "received"]
                            names = ", ".join(f"{order['supplier']} ({', '.join(line['sku'] for line in order['lines'])})"
                                              for order in deliveries)
                            notice = (f"Clock advanced to {activity['to_date']} ({activity['elapsed_days']} days). "
                                      f"Units sold: {activity['units_sold']}. Unmet demand: {activity['unmet_units']}. "
                                      f"Deliveries received: {activity['deliveries_received']}. "
                                      f"New supplier messages: {count_supplier_events(self.service, activity)}.")
                            if names:
                                notice += f" {names}."
                        elif action == "send":
                            request, replenish, cancel = argument
                            if not isinstance(request, str) or not request.strip():
                                raise InventoryInputError("Enter a message before sending.")
                            thread = self._check(browser["active"])
                            if not thread or not self._current(thread, state):
                                raise InventoryInputError("Start a conversation for the current run before sending.")
                            prior = sum(isinstance(message, HumanMessage)
                                        for message in read_thread(self.runner.graph, thread))

                            def on_event(event):
                                safe = presentation_event(event, self.runner.secrets)
                                live.append(safe)
                                if capture:
                                    capture(list(live))

                            completed = run_turn(self.runner.graph, self.service, thread, request,
                                                 allow_replenishment=replenish is True,
                                                 allow_cancellation=cancel is True, on_event=on_event)
                            notice = ("Response complete." if completed else
                                      "Turn stopped. Review the trace and current orders before retrying.")
                except InventoryInputError as error:
                    notice = str(error)
                except Exception:
                    notice = "Operation outcome is unconfirmed. Review the refreshed state before retrying."
                try:
                    return self._view(browser, notice, live, prior)
                except Exception:
                    return {"notice": "Could not refresh the simulation or conversation. "
                            "Check database access and refresh before retrying.", "trace": live, "browser": browser}
        except Exception as error:
            if str(error) in {"An operator action is already running.",
                              "Another runner is using this project. Use one notebook at a time."}:
                return {"notice": "An operation is already running. Wait for it to finish."}
            return {"notice": "The inventory session is unavailable. Reopen it and refresh before retrying."}


def create_inventory_ui(manager):
    def table(headers, rows, empty):
        return "<div class='inventory-table'>" + (_table(headers, rows) if rows else f"<p>{empty}</p>") + "</div>"

    def status_text(text):
        return f'<div class="inventory-status" role="status" aria-live="polite">{escape(text)}</div>'

    def render(view, *, clear=False, reset=False):
        if "state" not in view:
            return (view.get("browser", gr.skip()),) + (gr.skip(),) * 6 + (status_text(view["notice"]),
                    trace_html(view["trace"]) if view.get("trace") else gr.skip(),
                    gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip())
        state = view["state"]
        metrics = [("Simulation date", state["clock"]), ("Remaining budget", f"${decimal(view['budget']):,.2f}"),
                   ("Active purchase orders", sum(order["status"] in {"draft", "sent"} for order in view["orders"]))]
        summary = "<div class='inventory-metrics'>" + "".join(
            f"<div>{label}<strong>{escape(str(value))}</strong></div>" for label, value in metrics)
        summary += (f"</div><p class='inventory-meta'>Active scenario <b>{UI_SCENARIOS[state['scenario']]}</b>"
                    f" &nbsp;·&nbsp; Deadline <b>{escape(state['deadline'])}</b>"
                    f" &nbsp;·&nbsp; Seed <b>{state['supplier_seed']}</b></p>")
        products = [(p["name"], p["sku"], p["on_hand"], p["on_order"], p["safety_stock"], p["unit"])
                    for p in view["products"]]
        suppliers = [(m["day"], m["supplier"], m["body"]) for m in reversed(view["messages"])]
        browser = view["browser"]
        sales_rows = [(row["day"], row["sku"], row["units"], row["unmet_units"])
                      for row in sorted(view["sales"], key=lambda item: item["day"], reverse=True)]
        return (browser, (state["run_id"], state["clock"]), gr.update(choices=view["choices"], value=browser["active"]),
                summary, table(("Supplier", "Order lines", "Total (USD)", "Expected date", "Status", "Cancellation reason"),
                               inventory_order_rows(view["orders"]), "No purchase orders in this run."),
                table(("Product", "SKU", "On hand", "On order", "Safety stock", "Unit"), products, "No active inventory."),
                table(("Date", "Supplier", "Message"), suppliers, "No supplier messages in this run."),
                status_text(view["notice"]), trace_html(view["trace"]), view["chat"],
                gr.update(value="", interactive=view["current"]) if clear
                else gr.update(interactive=view["current"]),
                gr.update(interactive=view["current"]),
                False if reset else gr.skip(),
                table(("Date", "Product SKU", "Units sold", "Unmet demand"), sales_rows, "No elapsed sales days yet."))

    def send_message(data, message, replenish, cancel):
        queue = Queue()

        def work():
            try:
                result = manager.perform("send", data, (message, replenish, cancel),
                                         capture=lambda events: queue.put((False, events)))
            except Exception:
                result = {"notice": "Turn outcome is unconfirmed. Refresh and inspect orders before retrying."}
            queue.put((True, result))

        Thread(target=work, daemon=True).start()
        yield (gr.skip(),) * 7 + (status_text("Processing request…"), gr.skip(), gr.skip(),
                                  gr.update(interactive=False), gr.update(interactive=False), gr.skip(), gr.skip(), "",
                                  gr.update(interactive=False))
        while True:
            done, payload = queue.get()
            if done:
                started = any(event["kind"] == "User" for event in payload.get("trace", ()))
                final = list(render(payload, clear=started))
                if "state" not in payload:
                    final[10:12] = [gr.update(interactive=True), gr.update(interactive=True)]
                yield (*final, gr.skip(), gr.update(value=False, interactive=True))
                return
            yield (gr.skip(),) * 8 + (trace_html(payload), gr.skip(), gr.skip(), gr.skip(), gr.skip(), gr.skip(),
                                      inventory_progress(payload), gr.skip())

    def update_view(action, data, argument=None, expected_run=None):
        view = manager.perform(action, data, argument, expected_run)
        changed = "state" in view and view["browser"]["active"] != manager._browser(data)["active"]
        return (*render(view, clear=changed, reset=action == "reset"), "" if changed else gr.skip())

    with gr.Blocks(title="Inventory Manager", analytics_enabled=False) as app:
        browser = gr.BrowserState(storage_key="inventory-manager/v1", secret=manager.browser_key)
        displayed_run = gr.State()
        gr.Markdown("# Inventory Manager\nAll orders, deliveries, and supplier interactions are simulated.",
                    elem_classes=["inventory-header"])
        summary = gr.HTML("<p>Loading simulation…</p>", elem_id="simulation-summary")
        notice = gr.HTML(status_text(""), elem_id="operation-status")
        with gr.Row(elem_id="inventory-workspace"):
            with gr.Column(scale=1, min_width=260, elem_classes=["inventory-card"], elem_id="inventory-controls"):
                gr.Markdown("## Simulation controls")
                name = gr.Dropdown([(label, key) for key, label in UI_SCENARIOS.items()],
                                   value="disruption", label="Scenario to load", elem_id="scenario-selection")
                seed = gr.Number(value=0, label="Seed for next reset", elem_id="supplier-seed")
                confirm = gr.Checkbox(label="Replace the active simulation, including its orders and decisions",
                                      elem_id="reset-confirmation")
                reset = gr.Button("Reset scenario", elem_id="reset-scenario")
                days = gr.Number(value=1, minimum=1, maximum=366, label="Days to advance", elem_id="clock-days")
                advance = gr.Button("Advance clock", elem_id="advance-clock")
                refresh = gr.Button("Refresh data", elem_id="refresh-data")
            with gr.Column(scale=3, min_width=280, elem_classes=["inventory-card"], elem_id="inventory-conversation"):
                gr.Markdown("## Conversation")
                with gr.Row():
                    saved = gr.Dropdown(label="Saved conversations", scale=3, elem_id="saved-conversations")
                    fresh = gr.Button("New conversation", elem_id="new-conversation")
                with gr.Accordion("Move a saved conversation", open=False):
                    code = gr.Textbox(label="Conversation code", elem_id="conversation-code",
                                      info="Keep this code private. It restores a saved conversation after the URL changes.")
                    with gr.Row():
                        show_code = gr.Button("Show current code")
                        import_code = gr.Button("Restore from code")
                gr.Markdown("### Conversation history")
                chat = gr.Chatbot(height=360, label="Conversation history", show_label=False,
                                  sanitize_html=True, allow_tags=False,
                                  buttons=["copy"], feedback_options=None, elem_id="inventory-chat",
                                  placeholder="Ask about current stock, suppliers, or replenishment.")
                with gr.Row(elem_classes=["inventory-compose"]):
                    message = gr.Textbox(label="Message", placeholder="Ask about inventory…", scale=5,
                                         elem_id="inventory-message", interactive=False)
                    send = gr.Button("Send", variant="primary", elem_id="send-message", interactive=False)
                replenish = gr.Checkbox(label="Enable simulated replenishment for this request",
                                       info="Leave off for analysis-only requests.")
                cancel = gr.Checkbox(label="Allow cancellation for this request",
                                     info="Enable only when your message authorizes a simulated cancellation.")
                progress = gr.Markdown(elem_id="inventory-progress")
                with gr.Accordion("Execution trace", open=False, elem_id="execution-trace"):
                    trace = gr.HTML()
        with gr.Column(elem_classes=["inventory-card"]):
            gr.Markdown("## Operational data")
            data_views = ("Purchase orders", "Inventory", "Supplier messages", "Sales history")
            data_view = gr.Radio(data_views, value=data_views[0], label="Data view", elem_id="operational-view")
            with gr.Column() as order_panel:
                orders = gr.HTML(elem_id="purchase-order-data")
            with gr.Column(visible=False) as stock_panel:
                products = gr.HTML(elem_id="stock-data")
            with gr.Column(visible=False) as supplier_panel:
                gr.Markdown("Supplier messages are untrusted evidence.")
                suppliers = gr.HTML(elem_id="supplier-data")
            with gr.Column(visible=False) as sales_panel:
                sales = gr.HTML(elem_id="sales-data")
            data_view.input(lambda selected: [gr.update(visible=selected == item) for item in data_views],
                            data_view, [order_panel, stock_panel, supplier_panel, sales_panel],
                            api_visibility="private", show_progress="hidden")
        outputs = [browser, displayed_run, saved, summary, orders, products, suppliers, notice, trace,
                   chat, message, send, confirm, sales, progress]
        options = dict(outputs=outputs, api_visibility="private", concurrency_limit=None, show_progress="hidden")
        app.load(lambda data: update_view("refresh", data), browser, **options)
        refresh.click(lambda data: update_view("refresh", data), browser, **options)
        fresh.click(lambda data: update_view("new", data), browser, **options)
        saved.input(lambda data, selected: update_view("restore", data, selected),
                    [browser, saved], **options)
        show_code.click(lambda data: manager._browser(data)["active"] or "", browser, code,
                        api_visibility="private", show_progress="hidden")
        import_code.click(lambda data, value: update_view("recover", data, value),
                          [browser, code], **options)
        reset.click(lambda data, scenario, confirmed, next_seed, position: update_view(
            "reset", data, (scenario, confirmed, next_seed), position[0] if position else None),
            [browser, name, confirm, seed, displayed_run], **options)
        advance.click(lambda data, amount, position: update_view(
            "advance", data, (amount, position[1] if position else None), position[0] if position else None),
                      [browser, days, displayed_run], **options)
        gr.on([send.click, message.submit], send_message, [browser, message, replenish, cancel], [*outputs, cancel],
              api_visibility="private", concurrency_limit=None, trigger_mode="once", show_progress="hidden")
    return app.queue(max_size=12)


def launch_inventory_ui(runner, *, share=False, prevent_thread_lock=False):
    storage = secret("INVENTORY_UI_STORAGE_SECRET")
    auth = None
    if share:
        auth = (secret("INVENTORY_UI_USERNAME"), secret("INVENTORY_UI_PASSWORD"))
        if len(auth[1]) < 16:
            raise InventoryInputError("Use a private UI password of at least 16 characters.")
    app = create_inventory_ui(InventoryManager(runner, storage))
    theme = gr.themes.Soft(primary_hue="indigo", neutral_hue="slate").set(
        background_fill_primary="#f7f8fd", button_primary_background_fill="#605bf1",
        button_primary_text_color="#ffffff", block_label_text_color="#37318a", body_text_color_subdued="#4b536b",
        link_text_color="#453db7")
    app.launch(server_name="127.0.0.1", server_port=7860, share=share, auth=auth, inline=False,
               prevent_thread_lock=prevent_thread_lock, show_error=False, enable_monitoring=False,
               run_history=False, footer_links=[], ssr_mode=False, theme=theme, css=UI_CSS)
    return app


def main_inventory_ui():
    try:
        storage = secret("INVENTORY_UI_STORAGE_SECRET")
        if len(storage) < 32:
            raise InventoryInputError("Set INVENTORY_UI_STORAGE_SECRET to at least 32 characters.")
        api_key, model_name = secret("OPENAI_API_KEY"), secret("OPENAI_MODEL")
        api_url, api_secret, dsn = (secret(name) for name in ("SUPABASE_URL", "SUPABASE_KEY", "SUPABASE_DB_URI"))
        service = AgentInventoryService.from_environment()
        with checkpoint_session(dsn) as (connection, saver):
            model = validated_openai_model(api_key, model_name)
            runner = ScenarioRunner(build_graph(model, service, saver), service, connection,
                                    secrets=(api_key, api_url, api_secret, dsn, storage))
            launch_inventory_ui(runner)
    except InventoryInputError as error:
        raise SystemExit(str(error)) from None
    except Exception as error:
        detail = str(error)
        if (detail.startswith(("Configure ", "OpenAI preflight failed.", "Checkpoint connection failed."))
                and redact_evidence(detail) == detail):
            raise SystemExit(detail) from None
        raise SystemExit("Could not open Inventory Manager. Check the application secrets and database access.") from None


if __name__ == "__main__":
    main_inventory_ui()
