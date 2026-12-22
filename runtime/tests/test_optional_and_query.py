"""Optional inputs and query-string parameters, on the generated Task Tracker example."""

from pathlib import Path

import httpx
import pytest

from pnp_runtime.executor import OperationError, run_operation
from pnp_runtime.package import Operation, load_package
from pnp_runtime.tools import build_tools

EXAMPLE = Path(__file__).parents[1] / "examples" / "tasktracker" / "package.json"


@pytest.fixture(scope="module")
def generated():
    return {op.capability_id: op for op in load_package(EXAMPLE).operations}


def record(seen):
    def handler(request):
        seen.append((request.method, request.url.path, dict(request.url.params), request.content.decode()))
        return httpx.Response(200, json=[])

    return httpx.Client(base_url="http://app.test", transport=httpx.MockTransport(handler))


def test_omitted_optional_inputs_are_not_sent(generated):
    seen = []
    with record(seen) as client:
        run_operation(generated["find_tasks"], {"q": "договор", "due_within_days": 7}, client)
        run_operation(generated["create_task"], {"title": "Демо", "priority": "high"}, client)
    assert seen[0][:3] == ("GET", "/api/tasks", {"q": "договор", "dueWithinDays": "7"})
    assert seen[1][3] == '{"title":"Демо","priority":"high"}'


def test_required_and_unknown_inputs_are_checked(generated):
    with record([]) as client:
        with pytest.raises(OperationError, match="required inputs are \\['title'\\]"):
            run_operation(generated["create_task"], {"priority": "high"}, client)
        with pytest.raises(OperationError):
            run_operation(generated["find_tasks"], {"colour": "red"}, client)
        with pytest.raises(OperationError, match="limit must be integer"):
            run_operation(generated["find_tasks"], {"limit": "5"}, client)


def test_tool_schema_marks_optional_inputs_and_null_means_omitted(generated):
    seen = []
    with record(seen) as client:
        package = load_package(EXAMPLE)
        tool = next(tool for tool in build_tools(package, client) if tool.name == "find_tasks")
        assert tool.tool_call_schema["required"] == [] and "q" in tool.tool_call_schema["properties"]
        tool.invoke({"q": "отчёт", "tag": None})
    assert seen[0][2] == {"q": "отчёт"}


def test_route_parameter_cannot_be_optional(generated):
    data = generated["show_task"].model_dump(by_alias=True)
    data["inputs"]["task_id"]["required"] = False
    data["inputSchema"]["required"] = []
    with pytest.raises(ValueError, match="route parameter needs a required input"):
        Operation.model_validate(data)


def test_route_keeps_a_trailing_slash_and_dots():
    """FastAPI routers declare "/items/": dropping the slash would turn a request into a redirect."""
    from pnp_runtime.package import Step

    for path in ("/items/", "/api/v1.2/items/:id/"):
        params = {"id": {"kind": "input", "name": "id"}} if ":id" in path else {}
        step = Step.model_validate({"id": "s", "method": "GET", "path": path, "path_params": params,
                                    "body": None, "only_if_all_true": None})
        assert step.path == path
