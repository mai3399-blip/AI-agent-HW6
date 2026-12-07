"""Exercise the OpenAI preflight without credentials, network calls, or API costs."""

from decimal import Decimal
import json
from uuid import UUID

import httpx
from langchain_core.messages import HumanMessage, ToolMessage
from langchain_core.utils.function_calling import convert_to_openai_tool
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.memory import InMemorySaver
from openai import APIConnectionError, APIStatusError, APITimeoutError
from pydantic import ValidationError
import pytest

import inventory_agent
from inventory_service import SalesRecordID
from inventory_tools import build_tools


REDACTED_INPUT = "must-never-appear-in-diagnostics"
MODEL_NAME = "configured-test-model"


def api_error(status, code=None, kind=None, param=None):
    request = httpx.Request("POST", "https://api.openai.com/v1/responses",
                            headers={"Authorization": REDACTED_INPUT})
    response = httpx.Response(status, request=request)
    return APIStatusError(REDACTED_INPUT, response=response,
                          body={"code": code, "type": kind, "param": param})


@pytest.mark.parametrize(
    ("status", "code", "kind", "param", "diagnostic"),
    [
        (401, None, None, None, "Authentication failed"),
        (403, None, None, None, "Permission denied"),
        (404, None, None, None, "configured model is unavailable"),
        (400, "model_not_found", None, None, "configured model is unavailable"),
        (400, "unsupported_parameter", None, "tool_choice", "tool_choice parameter"),
        (400, None, None, REDACTED_INPUT, "rejected the request"),
        (429, "insufficient_quota", None, None, "credits or quota are exhausted"),
        (429, "credit_balance_exhausted", None, None, "credits or quota are exhausted"),
        (429, None, "insufficient_quota", None, "credits or quota are exhausted"),
        (429, "rate_limit_exceeded", None, None, "temporarily rate-limiting"),
        (429, "slow_down", None, None, "temporarily rate-limiting"),
        (429, None, "rate_limit_error", None, "temporarily rate-limiting"),
        (429, REDACTED_INPUT, None, None, "without a recognized subtype"),
        (408, None, None, None, "request timeout"),
        (503, None, None, None, "server error"),
        (422, None, None, None, "unclassified HTTP status"),
    ],
)
def test_api_error_diagnostics(monkeypatch, status, code, kind, param, diagnostic):
    assert_failed_probe(monkeypatch, api_error(status, code, kind, param), diagnostic)


@pytest.mark.parametrize(("factory", "diagnostic"), [
    (lambda request: APITimeoutError(request), "timed out"),
    (lambda request: APIConnectionError(message=REDACTED_INPUT, request=request), "Could not connect"),
    (lambda request: ValueError(REDACTED_INPUT), "Local OpenAI client"),
])
def test_transport_and_local_error_diagnostics(monkeypatch, factory, diagnostic):
    request = httpx.Request("POST", "https://api.openai.com/v1/responses")
    assert_failed_probe(monkeypatch, factory(request), diagnostic)


def assert_failed_probe(monkeypatch, error, diagnostic):
    class FailingModel:
        def bind_tools(self, tools, *, tool_choice):
            assert [item.name for item in tools] == ["check_tool_call"]
            assert tool_choice == "required"
            return self

        def invoke(self, messages):
            raise error

    monkeypatch.setattr(inventory_agent, "ChatOpenAI", lambda **kwargs: FailingModel())
    with pytest.raises(RuntimeError, match=diagnostic) as caught:
        inventory_agent.validated_openai_model(REDACTED_INPUT, MODEL_NAME)
    assert REDACTED_INPUT not in str(caught.value)
    assert caught.value.__suppress_context__


def test_preflight_rejects_successful_reply_without_expected_call(monkeypatch):
    class NonCallingModel:
        def bind_tools(self, tools, *, tool_choice):
            return self

        def invoke(self, messages):
            return type("Reply", (), {"tool_calls": []})()

    monkeypatch.setattr(inventory_agent, "ChatOpenAI", lambda **kwargs: NonCallingModel())
    with pytest.raises(RuntimeError, match="without the expected tool call"):
        inventory_agent.validated_openai_model(REDACTED_INPUT, MODEL_NAME)


def response_body(sequence, output):
    return {"id": f"resp_{sequence}", "object": "response", "created_at": 1,
            "status": "completed", "model": MODEL_NAME, "output": output}


def response_call(name, call_id, arguments):
    return {"type": "function_call", "id": f"fc_{call_id}", "call_id": call_id,
            "name": name, "arguments": json.dumps(arguments), "status": "completed"}


def test_responses_preflight_and_agent_tool_result_round_trip(monkeypatch):
    requests = []
    endpoints = []

    def handler(request):
        endpoints.append((request.method, request.url.path))
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            output = [response_call("check_tool_call", "call_probe", {"marker": "inventory-ready"})]
        elif len(requests) == 2:
            output = [response_call("list_inventory", "call_inventory", {})]
        else:
            output = [{
                "id": "msg_final", "type": "message", "role": "assistant", "status": "completed",
                "content": [{"type": "output_text", "text": "Inventory checked.", "annotations": []}],
            }]
        return httpx.Response(200, json=response_body(len(requests), output))

    class FixtureService(inventory_agent.AgentInventoryService):
        def list_inventory(self) -> dict:
            return {"fixture": "inventory result"}

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        def configured_client(**kwargs):
            assert kwargs["use_responses_api"] is True
            assert kwargs["timeout"] == 45 and kwargs["max_retries"] == 2
            return ChatOpenAI(**kwargs, http_client=client, base_url="https://api.openai.com/v1")

        monkeypatch.setattr(inventory_agent, "ChatOpenAI", configured_client)
        model = inventory_agent.validated_openai_model(REDACTED_INPUT, MODEL_NAME)
        graph = inventory_agent.build_graph(model, FixtureService(None), InMemorySaver())
        thread_id = inventory_agent.new_thread_id("anomaly", UUID(int=1))
        result = graph.invoke({"messages": [HumanMessage(content="Check inventory.")]},
                              inventory_agent.thread_config(thread_id))

    assert len(requests) == 3
    assert endpoints == [("POST", "/v1/responses")] * 3
    preflight, first_turn, follow_up = requests
    assert all(payload["model"] == MODEL_NAME for payload in requests)
    assert {tool["name"] for tool in preflight["tools"]} == {"check_tool_call"}
    assert preflight["tool_choice"] == "required"
    names = {tool["name"] for tool in first_turn["tools"]}
    assert len(names) == 14 and "check_tool_call" not in names

    class OriginalSchemaService(FixtureService):
        def calculate_eoq(self, sku: str, supplier: str, holding_rate: Decimal,
                          exclude: list[SalesRecordID] | None = None) -> dict:
            return super().calculate_eoq(sku, supplier, holding_rate, exclude)

    original_functions = [
        {"type": "function", **convert_to_openai_tool(tool)["function"]}
        for tool in build_tools(OriginalSchemaService(None))
    ]
    original_eoq = next(tool for tool in original_functions if tool["name"] == "calculate_eoq")
    rate_alternatives = original_eoq["parameters"]["properties"]["holding_rate"]["anyOf"]
    string_rate = next(schema for schema in rate_alternatives if schema["type"] == "string")
    assert string_rate.pop("pattern") == r"^(?!^[-+.]*$)[+-]?0*\d*\.?\d*$"
    assert first_turn["tools"] == original_functions

    eoq_tool = next(tool for tool in build_tools(FixtureService(None)) if tool.name == "calculate_eoq")
    for value in ("0.25", 0.25):
        parsed = eoq_tool.args_schema.model_validate({"sku": "paper", "supplier": "north", "holding_rate": value})
        assert isinstance(parsed.holding_rate, Decimal) and parsed.holding_rate == Decimal("0.25")
    for extra in ({"holding_rate": "invalid"}, {"budget_override": 50}):
        with pytest.raises(ValidationError):
            eoq_tool.args_schema.model_validate({"sku": "paper", "supplier": "north", "holding_rate": "0.25", **extra})
    output = next(item for item in follow_up["input"] if item.get("type") == "function_call_output")
    assert output["call_id"] == "call_inventory"
    assert json.loads(output["output"]) == {"fixture": "inventory result"}
    messages = result["messages"]
    assert any(isinstance(message, ToolMessage) and message.tool_call_id == "call_inventory"
               for message in messages)
    assert "Inventory checked." in str(messages[-1].content)


def test_run_turn_reports_model_rejection_without_printing_response(capsys):
    class RejectingModel:
        def bind_tools(self, tools):
            return self

        def invoke(self, messages):
            raise api_error(400, "invalid_function_parameters", "invalid_request_error", "tools")

    run_id = UUID(int=1)
    class FixtureService(inventory_agent.AgentInventoryService):
        def list_inventory(self) -> dict:
            return {"state": {"scenario": "anomaly", "run_id": str(run_id)}}

    service = FixtureService(None)
    graph = inventory_agent.build_graph(RejectingModel(), service, InMemorySaver())
    thread = inventory_agent.new_thread_id("anomaly", run_id)
    assert not inventory_agent.run_turn(graph, service, thread, "Checkpoint test.")
    output = capsys.readouterr().out
    assert "Model invocation failed" in output
    assert "HTTP 400" in output and "tools parameter" in output
    assert "Inspect current orders and saved messages before retrying" in output
    assert REDACTED_INPUT not in output
