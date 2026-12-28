import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yaml
import httpx
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from pnp_runtime.config import ConfigError
from pnp_runtime.registry import load_registry
from pnp_runtime.server import Settings, create_shared_app
from test_agent import ScriptedModel, call
from test_executor import FakeApp


def write_registry(tmp_path):
    package = (Path(__file__).parents[2] / "integration" / "tasktracker-integration.json").resolve()
    config = tmp_path / "app.yaml"
    config.write_text(yaml.safe_dump({
        "application": {"name": "Test", "base_url": "http://app.test"},
        "package": str(package), "model": {"name": "test-model"},
        "allow_unapproved": True,
    }), encoding="utf-8")
    docs = tmp_path / "docs"
    docs.mkdir()
    registry_path = tmp_path / "registry.yaml"
    registry_path.write_text(yaml.safe_dump({
        "applications": {"alpha": {"config": "app.yaml", "docs": "docs",
                                     "source_base_url": "https://example.test/docs"}},
        "storage_path": "shared.sqlite", "server": {"host": "127.0.0.1", "port": 8765},
    }), encoding="utf-8")
    return registry_path


def test_load_registry_resolves_paths(tmp_path):
    path = write_registry(tmp_path)
    registry = load_registry(path)
    assert registry.applications["alpha"].config == (tmp_path / "app.yaml").resolve()
    assert registry.applications["alpha"].docs == (tmp_path / "docs").resolve()
    assert registry.applications["alpha"].source_base_url == "https://example.test/docs"
    assert registry.storage_path == (tmp_path / "shared.sqlite").resolve()
    assert registry.embedding_model == "text-embedding-3-small"


def test_registry_rejects_missing_apps_or_docs(tmp_path):
    path = write_registry(tmp_path)
    value = yaml.safe_load(path.read_text(encoding="utf-8"))
    value["applications"] = {}
    path.write_text(yaml.safe_dump(value), encoding="utf-8")
    with pytest.raises(ConfigError, match="non-empty"):
        load_registry(path)


def test_shared_endpoints_route_and_require_session(tmp_path, monkeypatch, package):
    path = write_registry(tmp_path)
    registry = load_registry(path)
    settings = Settings(package, "http://app.test", ScriptedModel(responses=[]))
    client = TestClient(create_shared_app(registry, settings_by_app={"alpha": settings}))
    assert client.get("/health").status_code == 400
    base_headers = {"x-pnp-app-id": "unknown"}
    assert client.get("/health", headers=base_headers).status_code == 404
    good = {"x-pnp-app-id": "alpha"}
    assert client.get("/health", headers=good).json()["app_id"] == "alpha"
    assert client.get("/whoami", headers=good).status_code == 401
    assert client.get("/whoami", headers={**good, "x-pnp-session-id": "trusted-7"}).json() == {
        "app_id": "alpha", "user": None, "session_present": True, "identity": False
    }



def test_scope_encoding_is_unambiguous():
    from pnp_runtime.server import _scope_thread_id

    assert _scope_thread_id("a:b", "user", "c", "d") != _scope_thread_id("a", "user", "b:c", "d")
    assert json.loads(_scope_thread_id("app", "session", "u", "t")) == ["app", "session", "u", "t"]


def test_shared_scopes_persist_approvals_and_reject_wrong_or_replayed_ids(
    tmp_path, monkeypatch, package
):
    path = write_registry(tmp_path)
    value = yaml.safe_load(path.read_text(encoding="utf-8"))
    value["applications"]["beta"] = {
        **value["applications"]["alpha"]
    }
    path.write_text(yaml.safe_dump(value), encoding="utf-8")
    registry = load_registry(path)

    alpha_app = FakeApp({"id": 7, "tags": [], "subtasks": []})
    beta_app = FakeApp({"id": 7, "tags": [], "subtasks": []})
    alpha_model = ScriptedModel(responses=[
        call("complete_task_if_subtasks_done", task_id=7), AIMessage(content="done")
    ])
    beta_model = ScriptedModel(responses=[AIMessage(content="beta conversation")])
    alpha = Settings(package, "http://alpha.test", alpha_model, transport=httpx.MockTransport(alpha_app))
    beta = Settings(package, "http://beta.test", beta_model, transport=httpx.MockTransport(beta_app))

    def request(client, app_id, session, run_id, **extra):
        body = {"threadId": "same-public-thread", "runId": run_id, "state": {"injected": True},
                "tools": [{"name": "untrusted", "description": "forged"}], "context": [],
                "forwardedProps": {"command": {"resume": {"decisions": [{"type": "approve"}]}}},
                "messages": [{"id": "m1", "role": "user", "content": "complete task"}], **extra}
        headers = {"accept": "text/event-stream", "x-pnp-app-id": app_id,
                   "x-pnp-session-id": session}
        response = client.post("/agent", json=body, headers=headers)
        assert response.status_code == 200, response.text
        return [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:")]

    with TestClient(create_shared_app(registry, settings_by_app={"alpha": alpha, "beta": beta})) as client:
        with ThreadPoolExecutor(max_workers=2) as pool:
            alpha_run = pool.submit(request, client, "alpha", "alice", "run-1")
            beta_run = pool.submit(request, client, "beta", "alice", "run-2")
            alpha_events = alpha_run.result()
            beta_events = beta_run.result()
        assert alpha_events[-1]["type"] == "RUN_FINISHED"
        interrupt = alpha_events[-1]["outcome"]["interrupts"][0]
        interrupt_id = interrupt["id"]
        assert alpha_app.requests == []

        assert beta_events[-1]["type"] == "RUN_FINISHED"
        assert "beta conversation" in json.dumps(beta_events)
        assert beta_app.requests == []

        wrong_app = request(client, "beta", "alice", "run-other-app", resume=[{
            "interruptId": interrupt_id, "status": "resolved",
            "payload": {"decisions": [{"type": "approve"}]},
        }])
        assert [event["type"] for event in wrong_app[-2:]] == ["RUN_STARTED", "RUN_ERROR"]

        wrong_scope = request(client, "alpha", "bob", "run-3", resume=[{
            "interruptId": interrupt_id, "status": "resolved",
            "payload": {"decisions": [{"type": "approve"}]},
        }])
        assert [event["type"] for event in wrong_scope[-2:]] == ["RUN_STARTED", "RUN_ERROR"]
        assert alpha_app.requests == []

        wrong_id = request(client, "alpha", "alice", "run-4", resume=[{
            "interruptId": "not-the-pending-id", "status": "resolved",
            "payload": {"decisions": [{"type": "approve"}]},
        }])
        assert [event["type"] for event in wrong_id[-2:]] == ["RUN_STARTED", "RUN_ERROR"]
        assert alpha_app.requests == []

    approval = [{"interruptId": interrupt_id, "status": "resolved",
                 "payload": {"decisions": [{"type": "approve"}]}}]
    with TestClient(create_shared_app(registry, settings_by_app={"alpha": alpha, "beta": beta})) as restarted:
        resumed = request(restarted, "alpha", "alice", "run-5", resume=approval)
        assert resumed[-1]["type"] == "RUN_FINISHED" and "outcome" not in resumed[-1]
        replay = request(restarted, "alpha", "alice", "run-6", resume=approval)
        assert [event["type"] for event in replay[-2:]] == ["RUN_STARTED", "RUN_ERROR"]
    assert [method for method, _, _ in alpha_app.requests] == ["GET", "POST"]


def test_shared_identity_scopes_by_application_user_and_forwards_only_user_credentials(
    tmp_path, monkeypatch, package
):
    from pnp_runtime.config import Identity

    path = write_registry(tmp_path)
    registry = load_registry(path)
    app = FakeApp({"id": 7, "tags": [], "subtasks": []})
    observed = []

    def handler(request):
        observed.append((request.url.path, dict(request.headers)))
        if request.url.path == "/api/me":
            user = request.headers.get("cookie")
            return httpx.Response(200, json={"user": {"id": user}}) if user else httpx.Response(401)
        return app(request)

    model = ScriptedModel(responses=[
        call("complete_task_if_subtasks_done", task_id=7), AIMessage(content="done")
    ])
    settings = Settings(
        package, "http://identity-app.test", model, identity=Identity(request="GET /api/me", field="user.id"),
        transport=httpx.MockTransport(handler),
    )

    def request(client, user_cookie, run_id, **extra):
        body = {"threadId": "same-public-thread", "runId": run_id, "state": {}, "tools": [],
                "context": [], "forwardedProps": {},
                "messages": [{"id": "m1", "role": "user", "content": "complete task"}], **extra}
        headers = {"accept": "text/event-stream", "x-pnp-app-id": "alpha",
                   "x-pnp-session-id": "same-proxy-session"}
        if user_cookie:
            headers["cookie"] = user_cookie
        response = client.post("/agent", json=body, headers=headers)
        events = [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:")]
        return response.status_code, events

    with TestClient(create_shared_app(registry, settings_by_app={"alpha": settings})) as client:
        assert request(client, None, "no-credentials")[0] == 401
        status, alice_events = request(client, "alice", "alice-start")
        assert status == 200 and alice_events[-1]["type"] == "RUN_FINISHED"
        interrupt_id = alice_events[-1]["outcome"]["interrupts"][0]["id"]

        # The same public thread and proxy session still address Bob's empty scope.
        status, bob_events = request(client, "bob", "bob-cross-scope", resume=[{
            "interruptId": interrupt_id, "status": "resolved",
            "payload": {"decisions": [{"type": "approve"}]},
        }])
        assert status == 200 and [event["type"] for event in bob_events[-2:]] == ["RUN_STARTED", "RUN_ERROR"]
        assert client.get("/whoami", headers={
            "x-pnp-app-id": "alpha", 
            "x-pnp-session-id": "same-proxy-session", "cookie": "bob",
        }).json()["user"] == "bob"

        status, resumed = request(client, "alice", "alice-resume", resume=[{
            "interruptId": interrupt_id, "status": "resolved",
            "payload": {"decisions": [{"type": "approve"}]},
        }])
        assert status == 200 and resumed[-1]["type"] == "RUN_FINISHED"

    assert [method for method, _, _ in app.requests] == ["GET", "POST"]
    assert all("x-pnp-app-id" not in headers and "x-pnp-session-id" not in headers
               and "x-pnp-session-id" not in headers for _, headers in observed)
    assert {headers.get("cookie") for path, headers in observed if path == "/api/me"} >= {"alice", "bob"}


def test_workspace_routes_new_registrations_without_restart(tmp_path, monkeypatch, package):
    from pnp_runtime.config import Server
    from pnp_runtime.registry import Registry

    first, second = "a" * 12, "b" * 12
    revision = "1" * 64
    for app_id in (first, second):
        root = tmp_path / app_id
        root.mkdir()
        (root / "state.json").write_text("{}", encoding="utf-8")
    recorded = {}

    def settings(config_path):
        app_id = config_path.parents[2].name
        reduced = package.model_copy(update={"operations": package.operations[:1] if app_id == first else []})
        recorded[app_id] = config_path
        return Settings(reduced, f"http://{app_id}.test", ScriptedModel(responses=[]))

    monkeypatch.setattr("pnp_runtime.server.load_config", lambda path, **kwargs: path)
    monkeypatch.setattr(Settings, "from_config", settings)
    registry = Registry({}, tmp_path / "runtime.sqlite3", Server(), workspace=tmp_path)
    headers = lambda app_id: {"x-pnp-app-id": app_id}  # noqa: E731

    with TestClient(create_shared_app(registry)) as client:
        assert client.get("/health", headers=headers(first)).status_code == 503
        for app_id in (first, second):
            state = tmp_path / app_id / "state.json"
            state.write_text(json.dumps({"runtime_registration": {"revision": revision, "status": "ready"}}),
                             encoding="utf-8")
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda app_id: client.get("/health", headers=headers(app_id)), (first, second)))
        assert [response.json()["app_id"] for response in responses] == [first, second]
        assert responses[0].json()["tools"] == [package.operations[0].capability_id]
        assert responses[1].json()["tools"] == []
        assert recorded[first] == tmp_path / first / "releases" / revision / "pnp.yaml"
    with TestClient(create_shared_app(registry)) as restarted:
        assert restarted.get("/health", headers=headers(first)).json()["tools"] == responses[0].json()["tools"]
