"""Execute notebook cells in an isolated interpreter with no project imports."""

from contextlib import redirect_stdout
import importlib.abc
import io
import json
import os
import re
from pathlib import Path
import sys
from types import SimpleNamespace
from uuid import UUID

from langchain_core.messages import AIMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver


LOCAL = {"inventory_service", "inventory_tools", "inventory_agent", "notebook_utilities",
         "notebook_runner", "inventory_ui", "build_notebook"}


class DenyLocalImports(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in LOCAL:
            raise ImportError("Notebook tried to import a project module")


sys.meta_path.insert(0, DenyLocalImports())
path = Path(sys.argv[1]).resolve()
assert path.parent not in [Path(entry).resolve() for entry in sys.path]
notebook = json.loads(path.read_text(encoding="utf-8"))
assert notebook["nbformat"] == 4
app = {"__name__": "__embedded_inventory__"}
inline_cells = 0
for index, cell in enumerate(notebook["cells"]):
    if cell["cell_type"] != "code":
        continue
    assert cell["outputs"] == [] and cell["execution_count"] is None
    source = "".join(cell["source"])
    tags = cell["metadata"]["tags"]
    if "setup" in tags:
        import ast
        assignments = {item.targets[0].id: ast.literal_eval(item.value)
                       for item in ast.parse(source).body if isinstance(item, ast.Assign)}
        assert assignments["supported_python"] == ((3, 12), (3, 13))
        assert all("==" in pin for pin in assignments["pinned_dependencies"].splitlines() if pin.strip())
        assert '"-r", str(lock_path)' in source
        continue
    compiled = compile(source, f"notebook cell {index}", "exec")
    if "inline-application" in tags:
        exec(compiled, app)
        inline_cells += 1
    if "inline-runner" in tags:
        exec(compiled, app)
    if "inline-inventory-ui" in tags or "launch-inventory-ui" in tags:
        exec(compiled, app)
assert inline_cells == 3 and LOCAL.isdisjoint(sys.modules)
assert callable(app["create_inventory_ui"]) and "inventory_gradio_app" not in app
session_source = next("".join(cell["source"]) for cell in notebook["cells"]
                      if "session" in cell["metadata"].get("tags", []))
assert session_source.index("service.list_inventory()") < session_source.index("validated_openai_model(")
assert session_source.index("validated_openai_model(") < session_source.index("build_graph(")
buttons = {}
exec(session_source, {"operator_panel": lambda actions: buttons.update(actions)})
assert list(buttons) == ["Open graph session"]
all_source = "\n".join("".join(cell["source"]) for cell in notebook["cells"])
secret_formats = (
    r"\bsk-(?:proj-)?[A-Za-z0-9_-]{18,}",
    r"\bsb_(?:secret|publishable)_[A-Za-z0-9_-]{12,}",
    r"\beyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+",
    r"postgres(?:ql)?://[^\s/:'\x22]+:[^\s/@'\x22]+@",
    r"-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----",
)
assert not any(re.search(pattern, all_source) for pattern in secret_formats)


class ScriptedModel:
    def __init__(self, *steps):
        self.steps = iter(steps)
        self.seen = []

    def bind_tools(self, tools):
        assert len(tools) == 14
        assert {"list_orders", "reset_scenario", "receive_due", "advance_clock", "check_tool_call"}.isdisjoint(
            {tool.name for tool in tools})
        return self

    def invoke(self, messages):
        self.seen.append(messages)
        return next(self.steps)


def call(name, call_id, **args):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


RUN = str(UUID(int=57))


class SupabaseStub:
    def __init__(self):
        self.calls = []

    def rpc(self, name, params):
        self.calls.append((name, params))
        fixtures = {
            "inventory_snapshot": {
                "state": {"scenario": "injection", "run_id": RUN, "budget": 20000},
                "products": [], "offers": [{"supplier": "north", "sku": "paper"}], "reserved_budget": 0,
            },
            "inventory_list_orders": [],
            "inventory_create_draft": {"merchandise": 500, "fee": 0, "shipping": 0, "total": 500},
        }
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=fixtures[name]))


stub = SupabaseStub()
service = app["AgentInventoryService"](stub)
thread = app["new_thread_id"]("injection", RUN)
assert app["thread_config"](thread)["recursion_limit"] == 30
write_args = {"run_id": RUN,
              "supplier": "north", "lines": [{"sku": "paper", "units": 100}]}


def first_turn(saver):
    model = ScriptedModel(call("list_inventory", "read-1"),
                          call("create_purchase_order", "write-1", **write_args),
                          call("log_decision", "wrong-run", run_id=str(UUID(int=0)), rationale="Wrong run"),
                          AIMessage(content="Analysis finished."))
    graph = app["build_graph"](model, service, saver)
    assert {"__start__", "agent", "tools", "__end__"} <= graph.get_graph().nodes.keys()
    transcript = io.StringIO()
    with redirect_stdout(transcript):
        assert app["run_turn"](graph, service, thread, "Analyze paper. This is analysis only.")
    assert "AGENT Analysis finished." in transcript.getvalue()
    assert "TOOL CALL [list_inventory" in transcript.getvalue()
    assert "TOOL RESULT [create_purchase_order" in transcript.getvalue()
    messages = app["read_thread"](graph, thread)
    rejection = next(m for m in messages if isinstance(m, ToolMessage) and m.tool_call_id == "write-1")
    assert rejection.status == "error" and "analysis-only" in rejection.content
    wrong_run = next(m for m in messages if isinstance(m, ToolMessage) and m.tool_call_id == "wrong-run")
    assert wrong_run.status == "error" and "thread's current run ID" in wrong_run.content
    assert all(name != "inventory_create_draft" for name, _ in stub.calls)
    assert all(name != "inventory_record_decision" for name, _ in stub.calls)
    return graph


def followup(saver):
    model = ScriptedModel(
        call("create_purchase_order", "write-no-read", **write_args),
        call("list_inventory", "read-2"),
        call("create_purchase_order", "write-bad-key", **{**write_args, "idempotency_key": "invented"}),
        call("create_purchase_order", "write-2", **write_args),
        AIMessage(content="Draft recorded."),
    )
    graph = app["build_graph"](model, service, saver)
    assert any(m.content == "Analysis finished." for m in app["read_thread"](graph, thread))
    with redirect_stdout(io.StringIO()):
        assert app["run_turn"](graph, service, thread, "Replenish paper and create a draft.",
                               allow_replenishment=True)
    messages = app["read_thread"](graph, thread)
    results = {m.tool_call_id: m for m in messages if isinstance(m, ToolMessage)}
    assert results["write-no-read"].status == "error"
    assert results["write-bad-key"].status == "error"
    assert "Invalid arguments" in results["write-bad-key"].content and "invented" not in results["write-bad-key"].content
    assert results["write-2"].status == "success"
    assert len([name for name, _ in stub.calls if name == "inventory_create_draft"]) == 1
    assert any(message.content == "Analysis finished." for message in model.seen[0])
    assert app["read_thread"](graph, app["new_thread_id"]("injection", RUN)) == []


if len(sys.argv) > 2:
    dsn = os.environ["TEST_DATABASE_URL"]
    close_source = next("".join(cell["source"]) for cell in notebook["cells"]
                        if "close" in cell["metadata"].get("tags", []))
    session = app["checkpoint_session"](dsn, local_test=True)
    first_connection, saver = session.__enter__()
    close_cell_scope = {"database_session": session}
    try:
        # Mimic running the closing cell with the notebook's default settings.
        exec(compile(close_source, "notebook close cell", "exec"), close_cell_scope)
        assert close_cell_scope["database_session"] is session and not first_connection.closed
        assert first_connection.execute("select current_schema() as schema").fetchone()["schema"] == "inventory_checkpoints"
        graph = first_turn(saver)
        assert not first_connection.closed

        # Turn on the explicit operator flag and execute the generated cell again.
        opted_in_source = close_source.replace("close_session_now = False", "close_session_now = True", 1)
        assert opted_in_source != close_source
        with redirect_stdout(io.StringIO()):
            exec(compile(opted_in_source, "notebook close cell with opt-in", "exec"), close_cell_scope)
        assert close_cell_scope["database_session"] is None and first_connection.closed
        output = io.StringIO()
        calls_before = len(stub.calls)
        with redirect_stdout(output):
            assert not app["run_turn"](graph, service, thread, "Test after deliberate closure")
        assert "No turn started." in output.getvalue() and len(stub.calls) == calls_before
    finally:
        if close_cell_scope["database_session"] is not None:
            session.__exit__(None, None, None)
    assert first_connection.closed
    with app["checkpoint_session"](dsn, local_test=True) as (second_connection, saver):
        assert second_connection is not first_connection
        assert second_connection.execute("show search_path").fetchone()["search_path"] == "inventory_checkpoints, pg_catalog"
        followup(saver)
    assert second_connection.closed
else:
    saver = InMemorySaver()
    first_turn(saver)
    followup(saver)

print("Notebook source isolation, tool guards, and conversation restoration passed.")
