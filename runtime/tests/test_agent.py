import json

import httpx
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from langgraph.types import Command

from pnp_runtime.agent import build_agent
from pnp_runtime.tools import build_tools
from test_executor import FakeApp, client_for


class ScriptedModel(FakeMessagesListChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


def call(name, **args):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": f"call_{name}"}])


CONFIG = {"configurable": {"thread_id": "t"}}


def test_tools_expose_package_schema(package):
    with httpx.Client(base_url="http://app.test") as client:
        tools = {tool.name: tool for tool in build_tools(package, client)}
    assert set(tools) == {op.capability_id for op in package.operations}
    schema = tools["set_two_hour_estimate_and_add_ai_tag"].tool_call_schema
    assert schema["required"] == ["task_id", "estimate_minutes", "tag"]


def test_read_only_tool_runs_without_confirmation(package):
    app = FakeApp({"id": 7})
    model = ScriptedModel(responses=[call("show_project_board", project_id=1), AIMessage(content="готово")])
    with client_for(app) as client:
        state = build_agent(package, client, model).invoke({"messages": [("user", "покажи доску")]}, CONFIG)
    assert "__interrupt__" not in state
    assert app.requests == [("GET", "/api/projects/1/board", None)]
    assert state["messages"][-1].content == "готово"


def test_write_waits_for_approval(package):
    app = FakeApp({"id": 7, "tags": [], "subtasks": []})
    model = ScriptedModel(responses=[call("complete_task_if_subtasks_done", task_id=7), AIMessage(content="завершено")])
    with client_for(app) as client:
        agent = build_agent(package, client, model)
        state = agent.invoke({"messages": [("user", "заверши задачу 7")]}, CONFIG)
        request = state["__interrupt__"][0].value["action_requests"][0]
        assert request["name"] == "complete_task_if_subtasks_done"
        assert request["args"] == {"task_id": 7}
        assert app.requests == []
        state = agent.invoke(Command(resume={"decisions": [{"type": "approve"}]}), CONFIG)
    assert [method for method, _, _ in app.requests] == ["GET", "POST"]
    assert json.loads(state["messages"][-2].content)["status"] == "completed"


def test_rejected_write_sends_nothing(package):
    app = FakeApp({"id": 7, "tags": [], "subtasks": []})
    model = ScriptedModel(responses=[call("complete_task_if_subtasks_done", task_id=7), AIMessage(content="отменено")])
    with client_for(app) as client:
        agent = build_agent(package, client, model)
        agent.invoke({"messages": [("user", "заверши задачу 7")]}, CONFIG)
        state = agent.invoke(Command(resume={"decisions": [{"type": "reject"}]}), CONFIG)
    assert app.requests == []
    assert state["messages"][-1].content == "отменено"


def test_runaway_loop_is_stopped(package):
    app = FakeApp({"id": 7})
    loop = [
        AIMessage(content="", tool_calls=[{"name": "show_project_board", "args": {"project_id": 1}, "id": f"call_{n}"}])
        for n in range(10)
    ]
    with client_for(app) as client:
        agent = build_agent(package, client, ScriptedModel(responses=loop), max_model_calls=3)
        state = agent.invoke({"messages": [("user", "покажи доску")]}, CONFIG)
    assert len(app.requests) == 3
    assert state["messages"][-1].type == "ai" and not state["messages"][-1].tool_calls


def test_credentials_in_api_responses_never_reach_the_model(package):
    app = FakeApp({"id": 7, "title": "Демо", "subtasks": [], "owner": {"name": "Анна", "password": "$2a$10$hash", "apiKey": "k"},
                   "sessions": [{"refreshToken": "r", "device": "phone"}]})
    with client_for(app) as client:
        tool = next(tool for tool in build_tools(package, client) if tool.name == "complete_task_if_subtasks_done")
        text = tool.invoke({"task_id": 7})
    assert "Анна" in text and "phone" in text
    assert "$2a$10$hash" not in text and "refreshToken" not in text and "apiKey" not in text


def test_assistant_can_learn_who_it_works_for(package):
    def app(request):
        assert request.headers["cookie"] == "sid=anna" and request.url.path == "/me"
        return httpx.Response(200, json={"user": {"id": "u1", "username": "anna", "password": "$2a$hash"}})

    model = ScriptedModel(responses=[call("current_user"), AIMessage(content="Вы anna")])
    with client_for(app, headers={"cookie": "sid=anna"}) as client:
        agent = build_agent(package, client, model, identity_request="GET /me")
        state = agent.invoke({"messages": [("user", "кто я?")]}, CONFIG)
    answer = next(message.content for message in state["messages"] if message.type == "tool")
    assert '"username": "anna"' in answer and "hash" not in answer
    # Without an identity request the assistant has no such tool.
    with client_for(app) as client:
        names = [tool.name for tool in build_agent(package, client, model).nodes["tools"].bound.tools_by_name.values()]
    assert "current_user" not in names


def test_only_a_successful_change_is_marked_for_the_widget(package):
    tools = lambda client: {tool.name: tool for tool in build_tools(package, client)}  # noqa: E731
    with client_for(FakeApp({"id": 7, "title": "Демо", "subtasks": []})) as client:
        changed = tools(client)["complete_task_if_subtasks_done"].invoke({"task_id": 7})
    assert changed.startswith('{"changed": true')  # first field: the widget finds it even in a cut result
    with client_for(FakeApp({"id": 7, "title": "Демо", "subtasks": [{"id": 1, "completed": False}]})) as client:
        refused = tools(client)["complete_task_if_subtasks_done"].invoke({"task_id": 7})
    assert "changed" not in refused


def test_assistant_knows_what_day_it_is(package):
    from datetime import date

    model = ScriptedModel(responses=[AIMessage(content="ок")])
    seen = []
    model._generate = (lambda original: lambda messages, *a, **k: (seen.extend(messages), original(messages, *a, **k))[1])(model._generate)
    with client_for(FakeApp({})) as client:
        build_agent(package, client, model, today=date(2026, 12, 22)).invoke({"messages": [("user", "что на завтра?")]}, CONFIG)
    assert "Сегодня 2026-12-22, вторник." in seen[0].content
