import json

import httpx
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from pnp_runtime.server import Settings, create_app
from test_agent import ScriptedModel, call
from test_executor import FakeApp

MESSAGES = [{"id": "m1", "role": "user", "content": "заверши задачу 7"}]


def post(client, run_id, **extra):
    body = {"threadId": "t1", "runId": run_id, "state": {}, "tools": [], "context": [],
            "forwardedProps": {}, "messages": MESSAGES, **extra}
    reply = client.post("/agent", json=body, headers={"accept": "text/event-stream", "cookie": "session=abc"})
    assert reply.status_code == 200
    return [json.loads(line[5:]) for line in reply.text.splitlines() if line.startswith("data:")]


def test_confirmation_round_trip_forwards_credentials(package):
    app = FakeApp({"id": 7, "tags": [], "subtasks": []})
    seen = {}

    def handler(request):
        seen.update(request.headers)
        return app(request)

    model = ScriptedModel(responses=[call("complete_task_if_subtasks_done", task_id=7), AIMessage(content="завершено")])
    settings = Settings(package, "http://app.test", model, transport=httpx.MockTransport(handler))
    client = TestClient(create_app(settings))

    events = post(client, "r1")
    outcome = events[-1]["outcome"]
    assert events[-1]["type"] == "RUN_FINISHED" and outcome["type"] == "interrupt"
    request = outcome["interrupts"][0]["metadata"]["langgraph"]["raw"]["action_requests"][0]
    assert request["args"] == {"task_id": 7}
    assert app.requests == []

    resume = [{"interruptId": outcome["interrupts"][0]["id"], "status": "resolved",
               "payload": {"decisions": [{"type": "approve"}]}}]
    events = post(client, "r2", resume=resume)
    assert events[-1]["type"] == "RUN_FINISHED" and "outcome" not in events[-1]
    assert [method for method, _, _ in app.requests] == ["GET", "POST"]
    assert seen["cookie"] == "session=abc"
    assert any(event["type"] == "TOOL_CALL_RESULT" for event in events)


def test_health(package):
    client = TestClient(create_app(Settings(package, "http://app.test", ScriptedModel(responses=[]))))
    health = client.get("/health").json()
    assert "show_project_board" in health["tools"] and set(health["titles"]) == set(health["tools"])
    assert all(title and title != name for name, title in health["titles"].items())


def identified(package, model, app, **extra):
    """An application with accounts: the cookie value is the user id."""

    def handler(request):
        if request.url.path == "/api/me":
            user = request.headers.get("cookie")
            return httpx.Response(200, json={"user": {"id": user}}) if user else httpx.Response(401, json={})
        return app(request)

    from pnp_runtime.config import Identity

    return Settings(package, "http://app.test", model, transport=httpx.MockTransport(handler),
                    identity=Identity(request="GET /api/me", field="user.id"), **extra)


def run(client, run_id, cookie, **extra):
    body = {"threadId": "t1", "runId": run_id, "state": {}, "tools": [], "context": [],
            "forwardedProps": {}, "messages": MESSAGES, **extra}
    headers = {"accept": "text/event-stream", **({"cookie": cookie} if cookie else {})}
    reply = client.post("/agent", json=body, headers=headers)
    events = [json.loads(line[5:]) for line in reply.text.splitlines() if line.startswith("data:")]
    return reply.status_code, events


def test_thread_belongs_to_the_user_who_started_it(package):
    app = FakeApp({"id": 7, "tags": [], "subtasks": []})
    model = ScriptedModel(responses=[
        call("complete_task_if_subtasks_done", task_id=7),  # alice: pauses for confirmation
        AIMessage(content="чем помочь?"),                   # mallory: a fresh conversation
    ])
    client = TestClient(create_app(identified(package, model, app)))

    status, events = run(client, "r1", "alice")
    assert status == 200 and events[0]["threadId"] == "t1"
    interrupt = events[-1]["outcome"]["interrupts"][0]

    assert run(client, "r2", None)[0] == 401

    resume = [{"interruptId": interrupt["id"], "status": "resolved", "payload": {"decisions": [{"type": "approve"}]}}]
    status, events = run(client, "r3", "mallory", resume=resume)
    assert status == 200
    assert app.requests == []  # alice's pending action was not approved by someone else


def test_conversation_survives_restart_and_actions_are_audited(package, tmp_path):
    app = FakeApp({"id": 7, "tags": [], "subtasks": []})
    model = ScriptedModel(responses=[call("complete_task_if_subtasks_done", task_id=7), AIMessage(content="завершено")])
    settings = identified(package, model, app, storage_path=tmp_path / "threads.db", audit_path=tmp_path / "audit.jsonl")

    with TestClient(create_app(settings)) as client:
        interrupt = run(client, "r1", "alice")[1][-1]["outcome"]["interrupts"][0]
    assert not (tmp_path / "audit.jsonl").exists()

    resume = [{"interruptId": interrupt["id"], "status": "resolved", "payload": {"decisions": [{"type": "approve"}]}}]
    with TestClient(create_app(settings)) as client:  # a new process with the same storage
        status, events = run(client, "r2", "alice", resume=resume)
    assert status == 200 and "outcome" not in events[-1]
    assert [method for method, _, _ in app.requests] == ["GET", "POST"]

    record = json.loads((tmp_path / "audit.jsonl").read_text(encoding="utf-8"))
    assert record["user"] == "alice" and record["thread"] == "t1"
    assert record["operation"] == "complete_task_if_subtasks_done" and record["status"] == "completed"
    assert record["requests"] == ["GET /api/tasks/7 -> 200", "POST /api/tasks/7/complete -> 200"]
    assert "alice" not in json.dumps(record["requests"])


def test_trace_records_model_and_tool_calls_without_texts(package, tmp_path):
    from pnp_runtime.trace import summarize

    app = FakeApp({"id": 7, "title": "секретный план"})
    model = ScriptedModel(responses=[call("show_project_board", project_id=1), AIMessage(content="готово")])
    settings = Settings(package, "http://app.test", model, transport=httpx.MockTransport(app),
                        trace_path=tmp_path / "trace.jsonl")
    post(TestClient(create_app(settings)), "r1")

    text = (tmp_path / "trace.jsonl").read_text(encoding="utf-8")
    records = [json.loads(line) for line in text.splitlines()]
    assert [record["kind"] for record in records] == ["model", "tool", "model"]
    assert records[0]["tool_calls"] == ["show_project_board"] and records[0]["thread"] == "t1"
    assert records[1]["name"] == "show_project_board" and records[1]["status"] == "http_error"
    assert all(record["seconds"] >= 0 for record in records)
    assert "секретный" not in text and MESSAGES[0]["content"] not in text

    summary = summarize(tmp_path / "trace.jsonl")
    assert summary["model_calls"] == 2 and summary["tools"]["show_project_board"] == {
        "calls": 1, "not_completed": 1, "seconds": records[1]["seconds"]}


def test_whoami_tells_whose_credentials_reach_the_assistant(package):
    client = TestClient(create_app(identified(package, ScriptedModel(responses=[]), FakeApp({"id": 7}))))
    assert client.get("/whoami", headers={"cookie": "alice"}).json() == {"user": "alice"}
    assert client.get("/whoami").status_code == 401
    anonymous = TestClient(create_app(Settings(package, "http://app.test", ScriptedModel(responses=[]))))
    assert anonymous.get("/whoami").json() == {"user": None, "identity": False}
