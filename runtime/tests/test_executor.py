import json

import httpx
import pytest

from pnp_runtime.executor import OperationError, run_operation


class FakeApp:
    """In-memory stand-in for the Task Tracker endpoints used by the fixture package."""

    def __init__(self, task):
        self.task = task
        self.requests = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.requests.append((request.method, request.url.path, body))
        if request.url.path == "/api/tasks/7":
            if request.method == "PATCH":
                self.task.update(body)
            return httpx.Response(200, json=self.task)
        if request.url.path == "/api/tasks/7/complete" and request.method == "POST":
            self.task["completedAt"] = "now"
            return httpx.Response(200, json=self.task)
        return httpx.Response(404, json={"error": "not found"})


def client_for(app, **options):
    return httpx.Client(base_url="http://app.test", transport=httpx.MockTransport(app), **options)


def test_read_then_update_keeps_existing_tags(operations):
    app = FakeApp({"id": 7, "tags": ["old"], "subtasks": []})
    operation = operations["set_two_hour_estimate_and_add_ai_tag"]
    inputs = {"task_id": 7, "estimate_minutes": 120, "tag": "ai"}
    with client_for(app) as client:
        outcome = run_operation(operation, inputs, client)
        run_operation(operation, inputs, client)
    assert outcome["status"] == "completed"
    assert [step["method"] for step in outcome["trace"]] == ["GET", "PATCH"]
    assert app.task["estimateMinutes"] == 120
    assert app.task["tags"] == ["old", "ai"]


def test_guard_blocks_write(operations):
    app = FakeApp({"id": 7, "tags": [], "subtasks": [{"done": True}, {"done": False}]})
    with client_for(app) as client:
        outcome = run_operation(operations["complete_task_if_subtasks_done"], {"task_id": 7}, client)
    assert outcome["status"] == "blocked_by_condition"
    assert [method for method, _, _ in app.requests] == ["GET"]


def test_guard_passes(operations):
    app = FakeApp({"id": 7, "tags": [], "subtasks": [{"done": True}]})
    with client_for(app) as client:
        outcome = run_operation(operations["complete_task_if_subtasks_done"], {"task_id": 7}, client)
    assert outcome["status"] == "completed"
    assert app.task["completedAt"] == "now"


def test_http_error_is_reported(operations):
    app = FakeApp({})
    with client_for(app) as client:
        outcome = run_operation(operations["show_project_board"], {"project_id": 1}, client)
    assert outcome["status"] == "http_error"
    assert outcome["http_status"] == 404
    assert outcome["error"] == "NOT_FOUND"


@pytest.mark.parametrize(
    ("status", "code"),
    [(400, "INVALID_ARGUMENT"), (403, "FORBIDDEN"), (409, "CONFLICT"), (429, "TEMPORARY_FAILURE"), (503, "TEMPORARY_FAILURE")],
)
def test_error_types(operations, status, code):
    with client_for(lambda request: httpx.Response(status, json={})) as client:
        outcome = run_operation(operations["show_project_board"], {"project_id": 1}, client)
    assert outcome["error"] == code


def test_credentials_are_forwarded(operations):
    app = FakeApp({"id": 7, "tags": [], "subtasks": []})
    seen = {}

    def handler(request):
        seen.update(request.headers)
        return app(request)

    with client_for(handler, headers={"Cookie": "session=abc"}) as client:
        run_operation(operations["complete_task_if_subtasks_done"], {"task_id": 7}, client)
    assert seen["cookie"] == "session=abc"
    assert seen["x-pnp-agent"] == "assistant"


@pytest.mark.parametrize("inputs", [{}, {"task_id": "7"}, {"task_id": True}, {"task_id": 7, "extra": 1}])
def test_invalid_inputs_send_nothing(operations, inputs):
    app = FakeApp({})
    with client_for(app) as client, pytest.raises(OperationError):
        run_operation(operations["complete_task_if_subtasks_done"], inputs, client)
    assert app.requests == []


def test_the_users_own_record_is_addressed_by_the_identifier_the_application_reports():
    """A route such as /users/:userId for "my profile" takes the id from the application, not from the model."""
    from pnp_runtime.package import Operation

    operation = Operation.model_validate({
        "capability_id": "set_my_name", "title": "Изменить своё имя",
        "inputs": {"first_name": {"type": "string", "description": "Новое имя."}},
        "inputSchema": {"type": "object", "properties": {"first_name": {"type": "string", "description": "Новое имя."}},
                        "required": ["first_name"], "additionalProperties": False},
        "steps": [{"id": "update", "method": "PATCH", "path": "/users/:userId",
                   "path_params": {"userId": {"kind": "current_user"}},
                   "body": {"firstName": {"kind": "input", "name": "first_name"}, "editor": {"kind": "current_user"}},
                   "only_if_all_true": None}],
        "review_required": False, "limitations": [],
        "evidence": [{"path": "routes.ts", "start": 1, "end": 2, "excerpt": "router.patch"}],
    })
    seen = []

    def app(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={})

    with client_for(app) as client:
        assert run_operation(operation, {"first_name": "Анна"}, client, "oq8GWwe4F")["status"] == "completed"
        assert run_operation(operation, {"first_name": "Анна"}, client, "42")["status"] == "completed"
        with pytest.raises(OperationError, match="who the user is"):
            run_operation(operation, {"first_name": "Анна"}, client)
    assert seen == [("/users/oq8GWwe4F", {"firstName": "Анна", "editor": "oq8GWwe4F"}),
                    ("/users/42", {"firstName": "Анна", "editor": 42})]


def test_a_request_may_need_another_field_of_the_user_than_the_identifier():
    """Found on the Real World App: /contacts/:username takes the login, and the identifier there gave HTTP 500."""
    from pnp_runtime.package import Operation
    from pnp_runtime.tools import SignedIn

    operation = Operation.model_validate({
        "capability_id": "my_contacts", "title": "Мои контакты", "inputs": {},
        "inputSchema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        "steps": [{"id": "list", "method": "GET", "path": "/contacts/:username",
                   "path_params": {"username": {"kind": "current_user", "field": "user.username"}},
                   "body": None, "only_if_all_true": None}],
        "review_required": False, "limitations": [],
        "evidence": [{"path": "routes.ts", "start": 1, "end": 2, "excerpt": "router.get"}],
    })
    seen = []

    def app(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json=[])

    user = SignedIn("oq8GWwe4F")
    user.profile = {"user": {"id": "oq8GWwe4F", "username": "anna"}}
    with client_for(app) as client:
        assert run_operation(operation, {}, client, user)["status"] == "completed"
        with pytest.raises(OperationError, match="no field"):
            run_operation(operation, {}, client, "oq8GWwe4F")
    assert seen == ["/contacts/anna"]
