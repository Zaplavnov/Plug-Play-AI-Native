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
    assert "show_project_board" in client.get("/health").json()["tools"]
