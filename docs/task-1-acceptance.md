# Task 1 acceptance · Inventory Manager

Automated verification uses a scripted model with the existing LangGraph graph
and an isolated PostgreSQL database. Browser verification uses Chrome against
the actual local Gradio application and the same database fixture.

| Instructor requirement | Implementation | Evidence |
|---|---|---|
| Type a request and get an answer from the notebook's graph, tools, and database | The Gradio callback calls `run_turn` on the existing graph. Checkpoint messages and streamed events feed the chat and trace. | PostgreSQL workflow asserts the exact scripted Markdown answer and the original 13 tools. Chrome submits with Enter and Send. |
| Reload and continue the same conversation | Gradio BrowserState stores signed thread pointers. The PostgreSQL checkpointer loads the actual saved messages. | PostgreSQL workflow checks restoration after reconnect, signed code recovery, and previous-run read-only behavior. Chrome reloads, changes the saved selection, and reconnects to an app restarted at the same URL. |
| Reset a chosen scenario | Selection is pending until confirmed. Reset uses `reset_for_notebook` and returns a new run and conversation. | PostgreSQL workflow and Chrome cover unconfirmed and confirmed reset, with Chrome checking selection alone. |
| Advance the simulated clock | The UI validates positive whole days and invokes the notebook clock and receipt utilities. It checks for actual order status changes. | PostgreSQL workflow and Chrome verify the date, actual receipt count, order status, and current conversation. |
| Keep reset and the clock outside model tools | The Gradio callbacks use the runner's operator lock. The existing model registry supplies all 13 tools. | Scripted graph asserts the tool count and the absence of reset, clock, and receipt controls. |
| Show simulated date, remaining budget, and current orders after each answer | The UI reads the service's authoritative state and refreshed order list. One table row holds all lines of an order with one total. | PostgreSQL workflow and Chrome cover empty and sent order states, the three-line USD 620 basket, and the USD 19,380 remaining balance. |
| Use Colab Secrets or environment variables for application credentials | The local launcher binds to loopback. The explicit Colab launch requires Gradio authentication. Model, Supabase, and database credentials stay server-side. | Notebook probe checks that loading the source and session controls invokes no model or public launch. Browser and PostgreSQL tests check that private provider fields are omitted. The actual Colab tunnel remains a manual check. |

## Additional checks

- Python 3.12.16 passed 130 tests and 54 subtests, including the Chrome browser
  test. Python 3.13.18 passed 129 tests and 54 subtests, with the opt-in browser
  test skipped there. Both used isolated PostgreSQL 17.12. The runs reported
  Supabase client deprecations and, for the browser run, pandas deprecations
  inside Gradio.
- The generated notebook matches its sources. All 17 code cells parse, have
  empty saved outputs, and have cleared execution counts.
- The UI reconstructs the trace from checkpoints after reload. It displays actual
  streamed progress during turns and uses fixed error messages for uncertain
  outcomes. Browser and PostgreSQL tests cover a scripted timeout and concurrent
  actions. The graph ties decision writes to the active thread's run ID.
- Browser coverage includes desktop and mobile viewports, trace expansion,
  order table refresh, inventory and supplier views, signed code restoration,
  and earlier-run chat restoration. The screenshots show scripted data on
  disposable PostgreSQL. [Desktop](screenshots/inventory-manager-desktop.png)
  · [Mobile](screenshots/inventory-manager-mobile.png)
- The application stores chat in existing checkpoint tables. No schema migration
  is required. The preserved Homework 5 reports and scenarios use the same
  presentation helpers.

## Reproduce

Set `TEST_DATABASE_URL` to an empty disposable standalone PostgreSQL database.
Install `requirements.lock` and the existing Academy test supplements
`nbformat==5.10.4` and `ipywidgets==8.1.8`. Then run:

```sh
python -m pytest -q
python build_notebook.py
python build_notebook.py --check
```

For browser verification, also install Playwright in the test environment,
set `INVENTORY_UI_BROWSER` to a local Chrome or Chromium executable, and run
`python -m pytest -q tests/test_postgres.py -k in_browser`. If you set
`INVENTORY_UI_SCREENSHOTS` to a directory, the test saves both screenshots there.
The browser test uses loopback port 7860.

## Live Colab verification

The operator reported a successful launch in default Colab Python 3.13.18
against the existing Homework 5 project. Dependencies installed, the protected
link required authentication, and the interface displayed existing simulation
data. The live answer reported 160 paper reams on hand, 180 incoming from West
on March 4, and USD 18,992 remaining. The trace showed successful expandable
`list_inventory` and `log_decision` calls. Refresh preserved the conversation.
New Conversation created empty Conversation 2 and selecting Conversation 1
restored its answer. Resetting Disruption showed March 1, USD 20,000, zero
active orders, and Conversation 3. A live replenishment turn reported 180
reams sent from West for USD 1,008 due March 4 and explained the supplier choice.
After advancing time, the observed stock was 340 on hand and zero on order
under the original receipt-only behavior. The final budget, date, order status,
and complete expanded tool payloads were not separately captured.

The follow-up layout puts the conversation heading above the log, aligns the
composer controls, and uses native checkboxes with a visible focus ring.
Bottleneck 1.5.0 meets the reported pandas minimum without changing pandas.

After approved deployment of subsequent tasks, confirm the model and project
credentials in an authorized Colab session. Verify the protected tunnel displays
a login before it displays inventory, then verify a read-only live model turn and
reload. Exercise reset, clock, and replenishment against the agreed simulation
target. Local scripted runs require no model payment or hosted database access.
