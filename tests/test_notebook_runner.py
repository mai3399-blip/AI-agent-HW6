import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

import notebook_runner as operator

from build_notebook import build


@pytest.fixture
def runner(monkeypatch):
    current = {}
    events = []
    connection = SimpleNamespace(closed=False, broken=False)
    connection.execute = lambda sql: SimpleNamespace(fetchone=lambda: {"locked": True})

    def reset(_, key, seed=0):
        run = str(uuid4())
        current.update(scenario=key, run_id=run, clock="2026-03-01", deadline="2026-03-15", budget="20000.00")
        events.append(("reset", key))
        return f"{key}:{run}:{uuid4()}"

    def turn(graph, service, thread, request, *, allow_replenishment, allow_cancellation=False, on_event):
        key = current["scenario"]
        events.append(("turn", key))
        assert thread.split(":")[1] == current["run_id"]
        assert (request, allow_replenishment) == operator.SCENARIOS[key]
        on_event({"kind": "Agent", "content": "Checking"})
        on_event({"kind": "Tool call", "name": "list_inventory", "call_id": "1", "content": {}})
        on_event({"kind": "Tool result", "name": "list_inventory", "call_id": "1", "status": "error",
                  "content": {"reason": "Example failure"}})
        on_event({"kind": "Agent", "content": "<escaped> fake-private-value", "final": True})
        return key != "budget"

    service = SimpleNamespace(list_inventory=lambda: {"state": dict(current), "reserved_budget": "0",
                                                     "orders": [], "products": []})
    monkeypatch.setattr(operator, "reset_for_notebook", reset)
    monkeypatch.setattr(operator, "run_turn", turn)
    monkeypatch.setattr(operator, "scenario_outcomes", lambda *_: {"analysis_only_no_orders": True})
    monkeypatch.setattr(operator, "read_decisions_for_notebook", lambda *_: {"decisions_logged": True})
    return operator.ScenarioRunner(object(), service, connection, ("fake-private-value",)), events


def test_confirmation_batch_fresh_threads_preserve_reports_and_stop_on_incomplete_turn(runner):
    app, events = runner
    with pytest.raises(ValueError, match="Confirm"):
        app.run()
    assert not events
    results = app.run(confirmed=True)
    assert [record["scenario"] for record in results] == list(operator.SCENARIOS)[:4]
    assert events == [(kind, record["scenario"]) for record in results for kind in ("reset", "turn")]
    assert len({record["thread_id"] for record in results}) == 4
    assert not app.history["injection"]
    assert results[0]["before"]["run_id"] != results[1]["after"]["run_id"]
    assert results[0]["status"] == "NOT VERIFIED"
    for check in results[0]["review"]:
        app.review(results[0], check, True)
    assert results[0]["status"] == "PASS"
    app.review(results[0], check, False)
    assert results[0]["status"] == "FAIL"
    assert results[-1]["status"] == "FAIL"
    assert "NOT RUN" in operator.summary_html(app)


def test_trace_is_chronological_sanitized_and_safe_to_render(runner):
    app, _ = runner
    result, = app.run("injection", confirmed=True)
    assert [event["kind"] for event in result["trace"]] == ["Agent", "Tool call", "Tool result", "Agent"]
    assert "fake-private-value" not in repr(app.report())
    formatted = operator.scenario_html(result)
    assert "View complete trace" in formatted and "Tool result list_inventory · Failed" in formatted
    assert "Step 3 · list_inventory · Failed" in formatted
    assert "&lt;escaped&gt; [redacted]" in formatted and "<escaped>" not in formatted
    assert "Example failure" in formatted


def test_progress_observer_failure_does_not_stop_the_turn(runner):
    app, _ = runner

    def unavailable(*_):
        raise RuntimeError("A widget is unavailable")

    record, = app.run("injection", confirmed=True, on_event=unavailable)
    assert record["completed"]
    assert [event["kind"] for event in record["trace"]] == [
        "Agent", "Tool call", "Tool result", "Agent", "Warning",
    ]


def test_runner_blocks_overlaps_and_does_not_reset_if_project_lock_is_held(runner):
    app, events = runner
    with app.operation():
        with pytest.raises(RuntimeError, match="already running"):
            app.run("anomaly", confirmed=True)
    app.connection.execute = lambda sql: SimpleNamespace(fetchone=lambda: {"locked": False})
    with pytest.raises(RuntimeError, match="Another runner"):
        app.run("anomaly", confirmed=True)
    assert not events


def test_follow_up_uses_restored_thread_without_reset(runner, monkeypatch):
    app, events = runner
    record, = app.run("anomaly", confirmed=True)
    thread = record["thread_id"]
    app.thread_id = None
    monkeypatch.setattr(operator, "read_thread", lambda *args: [SimpleNamespace(type="ai", content="Persisted")])
    assert app.restore(thread)[0]["content"] == "Persisted"
    assert app.follow_up(operator.SCENARIOS["anomaly"][0])["status"] == "PASS"
    assert events.count(("reset", "anomaly")) == 1


def test_generated_operator_cells_only_register_actions(runner, monkeypatch):
    import sys

    app, events = runner
    configured = []
    widgets = SimpleNamespace(**{name: lambda **kwargs: SimpleNamespace(**kwargs) for name in
                                ("Dropdown", "Checkbox", "Text", "Textarea", "BoundedIntText")})
    monkeypatch.setitem(sys.modules, "ipywidgets", widgets)
    scope = {"runner": app, "database_session": object(), "SCENARIOS": operator.SCENARIOS,
             "operator_panel": lambda actions, *_: configured.extend(label for label, _ in actions),
             "scenario_panel": lambda *_: configured.append("Scenario runner")}
    skip = {"setup", "inline-application", "inline-runner", "inline-inventory-ui", "session"}
    for cell in build()["cells"]:
        if cell["cell_type"] == "code" and not (set(cell["metadata"]["tags"]) & skip):
            assert not cell["outputs"] and cell["execution_count"] is None
            exec("".join(cell["source"]), dict(scope))
    assert {"Reset scenario", "Inspect current outcomes", "Send follow-up",
            "Advance clock", "Receive due orders", "Close graph session", "Scenario runner",
            "Launch protected Inventory Manager", "Stop Inventory Manager"} <= set(configured)
    assert not events
    assert app.thread_id is None


def test_setup_cell_embeds_exact_lock():
    import ast

    source = "".join(next(cell["source"] for cell in build()["cells"]
                          if cell["metadata"].get("tags") == ["setup"]))
    lock = next(node.value for node in ast.parse(source).body if isinstance(node, ast.Assign)
                and node.targets[0].id == "pinned_dependencies")
    assert ast.literal_eval(lock) == (Path(__file__).resolve().parents[1] / "requirements.lock").read_text(encoding="utf-8")


def test_redaction_recurses_and_removes_uri_password(runner):
    app, _ = runner
    protected = operator.ScenarioRunner(app.graph, app.service, app.connection,
                                        ("postgresql://user:example%21password@localhost/postgres",))
    rendered = json.dumps(operator.redact_evidence({"data": ["example!password", "example%21password"]},
                                                   protected.secrets))
    assert "password" not in rendered
