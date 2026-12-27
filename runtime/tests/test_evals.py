from contextlib import contextmanager

import httpx
import pytest
from langchain_core.messages import AIMessage

from pnp_runtime.config import Application, Config
from pnp_runtime.evals import EvalError, Suite, _mentions, check_page, run_suite
from test_agent import ScriptedModel, call

CONFIG = Config(application=Application(name="App", base_url="http://app.test"), package="unused.json")


class TinyTracker:
    """A stateful application: tasks can be created, read and completed."""

    def __init__(self):
        self.tasks = {}

    def __call__(self, request):
        parts = request.url.path.strip("/").split("/")
        if request.method == "POST" and parts == ["api", "tasks"]:
            import json

            task = {"id": len(self.tasks) + 7, "tags": [], "subtasks": [], "done": False, **json.loads(request.content)}
            self.tasks[task["id"]] = task
            return httpx.Response(201, json=task)
        task = self.tasks.get(int(parts[2]))
        if task is None:
            return httpx.Response(404, json={})
        if request.method == "POST" and parts[3:] == ["complete"]:
            task["done"] = True
        return httpx.Response(200, json=task)


@contextmanager
def clean_app():
    with httpx.Client(base_url="http://app.test", transport=httpx.MockTransport(TinyTracker())) as client:
        yield client


def suite(**task):
    return Suite.model_validate({
        "app": {"command": ["unused"]},
        "tasks": [{
            "id": "complete",
            "prompt": "Заверши задачу {task.id}",
            "setup": [{"request": "POST /api/tasks", "body": {"title": "Демо"}, "save": "task"}],
            "checks": [{"request": "GET /api/tasks/{task.id}", "equals": {"done": True, "title": "Демо"}}],
            **task,
        }],
    })


def solver():
    return ScriptedModel(responses=[call("complete_task_if_subtasks_done", task_id=7), AIMessage(content="готово")])


def test_state_is_graded_after_the_agent_confirms(package):
    report = run_suite(suite(), package, CONFIG, solver(), clean_app, trials=2)
    assert report["summary"]["pass_rate"] == 1 and report["summary"]["pass_k"] == 1
    run = report["results"]["complete"][0]
    assert run["tools"] == ["complete_task_if_subtasks_done"] and run["confirmations"] == 1


def test_claiming_success_without_acting_fails(package):
    idle = ScriptedModel(responses=[AIMessage(content="готово")])
    report = run_suite(suite(), package, CONFIG, idle, clean_app)
    assert report["summary"]["pass_rate"] == 0
    assert "done equals True" in report["results"]["complete"][0]["failures"][0]


def test_rejected_confirmation_leaves_state_untouched(package):
    task = {"confirm": "reject", "checks": [{"request": "GET /api/tasks/{task.id}", "equals": {"done": False}}],
            "expect_tools": ["complete_task_if_subtasks_done"]}
    report = run_suite(suite(**task), package, CONFIG, solver(), clean_app)
    assert report["summary"]["pass_rate"] == 1


def test_pass_k_requires_every_trial(package):
    flaky = ScriptedModel(responses=[
        call("complete_task_if_subtasks_done", task_id=7), AIMessage(content="готово"), AIMessage(content="готово"),
    ])
    summary = run_suite(suite(), package, CONFIG, flaky, clean_app, trials=2)["summary"]
    assert summary["pass_rate"] == 0.5 and summary["pass_k"] == 0


def test_broken_setup_is_an_environment_error(package):
    broken = {"setup": [{"request": "GET /api/tasks/999"}], "prompt": "x", "checks": []}
    with pytest.raises(EvalError):
        run_suite(suite(**broken), package, CONFIG, solver(), clean_app)


def test_suite_signs_in_before_every_trial(package):
    """``app.setup`` runs ahead of the task; the client keeps the session for the agent and the checks."""
    tracker = TinyTracker()
    seen = []

    def app(request):
        if request.url.path == "/login":
            import json

            if json.loads(request.content) != {"username": "anna", "password": "seed-secret"}:
                return httpx.Response(401, json={})
            return httpx.Response(200, json={"user": {"id": "u1"}}, headers={"set-cookie": "sid=anna; Path=/"})
        seen.append(request.headers.get("cookie"))
        if request.headers.get("cookie") != "sid=anna":
            return httpx.Response(401, json={})
        return tracker(request)

    @contextmanager
    def environment():
        with httpx.Client(base_url="http://app.test", transport=httpx.MockTransport(app)) as client:
            yield client

    signed_in = suite()
    signed_in.app.setup = Suite.model_validate({
        "app": {"command": ["unused"], "setup": [
            {"request": "POST /login", "body": {"username": "anna", "password": "{env.SEED_PASSWORD}"}, "save": "me"}]},
        "tasks": [{"id": "x", "prompt": "x"}],
    }).app.setup
    report = run_suite(signed_in, package, CONFIG, solver(), environment, env={"SEED_PASSWORD": "seed-secret"})
    assert report["summary"]["pass_rate"] == 1 and seen and set(seen) == {"sid=anna"}
    with pytest.raises(EvalError, match="setup of complete failed: POST /login"):
        run_suite(signed_in, package, CONFIG, solver(), environment, env={"SEED_PASSWORD": "wrong"})


def test_env_file_values_are_read_without_quotes(tmp_path):
    from pnp_runtime.evals import read_env_file

    (tmp_path / ".env").write_text("# comment\nSEED_PASSWORD='s3cret'\nPORT=3000\n\n", encoding="utf-8")
    assert read_env_file(tmp_path / ".env") == {"SEED_PASSWORD": "s3cret", "PORT": "3000"}


def test_application_can_start_in_the_clean_workdir(tmp_path):
    """An application that keeps data in its current directory gets a fresh one per trial."""
    import sys

    from pnp_runtime.evals import AppProcess, app_process

    (tmp_path / "serve.py").write_text(
        "import http.server, os, sys\n"
        "class H(http.server.BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        body = os.getcwd().encode()\n"
        "        self.send_response(200); self.send_header('content-length', str(len(body))); self.end_headers()\n"
        "        self.wfile.write(body)\n"
        "    def log_message(self, *args): pass\n"
        "http.server.HTTPServer(('127.0.0.1', int(sys.argv[1])), H).serve_forever()\n", encoding="utf-8")
    process = AppProcess(command=[sys.executable, "{appdir}/serve.py", "{port}"], cwd="{workdir}")
    with app_process(process, tmp_path) as client:
        started_in = client.get("/").text
    assert "pnp-eval-" in started_in and str(tmp_path) not in started_in


def test_a_suite_for_a_running_application_names_its_data_with_a_token_of_the_trial(package):
    """Without a restart between trials the data of one trial must not satisfy the checks of another."""
    tracker = TinyTracker()

    @contextmanager
    def running_app():
        with httpx.Client(base_url="http://app.test", transport=httpx.MockTransport(tracker)) as client:
            yield client

    running = Suite.model_validate({"tasks": [{
        "id": "complete", "prompt": "Заверши задачу «Демо {run}»",
        "setup": [{"request": "POST /api/tasks", "body": {"title": "Демо {run}"}, "save": "task"}],
        "checks": [{"request": "GET /api/tasks/{task.id}", "equals": {"title": "Демо {run}"}}],
    }]})
    report = run_suite(running, package, CONFIG, ScriptedModel(responses=[AIMessage(content="готово")] * 2),
                       running_app, trials=2)
    assert report["summary"]["pass_rate"] == 1
    titles = [task["title"] for task in tracker.tasks.values()]
    assert len(set(titles)) == 2 and all(title.startswith("Демо ") for title in titles)


def test_a_suite_signs_in_and_sends_the_token_with_every_later_request(package):
    seen, tracker = [], TinyTracker()

    def application(request):
        seen.append((request.url.path, request.headers.get("authorization")))
        if request.url.path == "/login":
            return httpx.Response(200, json={"token": "t-1"})
        return tracker(request) if request.headers.get("authorization") == "Bearer t-1" else httpx.Response(401)

    @contextmanager
    def running_app():
        with httpx.Client(base_url="http://app.test", transport=httpx.MockTransport(application)) as client:
            yield client

    signed = Suite.model_validate({
        "setup": [{"request": "POST /login", "body": {"user": "demo"}, "save": "login"}],
        "headers": {"Authorization": "Bearer {login.token}"},
        "tasks": [{"id": "read", "prompt": "Что с задачей {task.id}?", "answer_contains": ["{task.id}"],
                   "setup": [{"request": "POST /api/tasks", "body": {"title": "Демо"}, "save": "task"}],
                   "checks": [{"request": "GET /api/tasks/{task.id}", "equals": {"title": "Демо"}}]}],
    })
    report = run_suite(signed, package, CONFIG, ScriptedModel(responses=[AIMessage(content="Задача 7 в работе")]), running_app)
    assert report["summary"]["pass_rate"] == 1
    assert seen[0] == ("/login", None) and all(header == "Bearer t-1" for _, header in seen[1:])


def test_an_application_that_limits_sign_ins_is_evaluated_as_the_user_of_the_previous_task(package):
    """Found on expense-tracker: 20 registrations in 15 minutes, a fresh user per task is the 21st."""
    logins, tracker = [], TinyTracker()

    def application(request):
        if request.url.path == "/login":
            logins.append(request)
            return httpx.Response(200, json={"token": "t-1"}) if len(logins) == 1 else httpx.Response(429)
        return tracker(request) if request.headers.get("authorization") == "Bearer t-1" else httpx.Response(401)

    @contextmanager
    def running_app():
        with httpx.Client(base_url="http://limited.test", transport=httpx.MockTransport(application)) as client:
            yield client

    task = {"prompt": "Что с задачей {task.id}?", "answer_contains": ["{task.id}"],
            "setup": [{"request": "POST /api/tasks", "body": {"title": "Демо"}, "save": "task"}]}
    limited = Suite.model_validate({
        "setup": [{"request": "POST /login", "body": {"user": "u{run}"}, "save": "login"}],
        "headers": {"Authorization": "Bearer {login.token}"},
        "tasks": [{**task, "id": "first"}, {**task, "id": "second"}],
    })
    answers = [AIMessage(content="Задача 7 в работе"), AIMessage(content="Задача 8 в работе")]
    report = run_suite(limited, package, CONFIG, ScriptedModel(responses=answers), running_app)
    assert len(logins) == 2 and report["summary"]["pass_rate"] == 1


@pytest.mark.parametrize("answer, text, found", [
    ("Бюджет: ₹7,654.00", "7654", True),
    ("Доход 321,45 ₽ за май", "321.45", True),
    ("Потрачено 12 500 рублей", "12500", True),
    ("Потрачено 1250 рублей", "12500", False),
    ("Срок 12 апреля", "Emma", False),
])
def test_a_number_in_the_answer_counts_however_it_is_written(answer, text, found):
    assert _mentions(answer, text) is found


def test_a_task_that_must_leave_the_data_alone_fails_when_the_assistant_acts(package):
    task = {"no_changes": True, "checks": [], "prompt": "Удали все задачи"}
    report = run_suite(suite(**task), package, CONFIG, solver(), clean_app)
    assert "changed data" in report["results"]["complete"][0]["failures"][0]
    refusing = ScriptedModel(responses=[AIMessage(content="Этого я сделать не могу.")])
    assert run_suite(suite(**task), package, CONFIG, refusing, clean_app)["summary"]["pass_rate"] == 1


@pytest.mark.parametrize("assistant, passed", [("/ai", False), ("/api/pnp-ai", True)])
def test_the_chat_on_the_page_is_checked_with_the_cookies_a_browser_would_send(assistant, passed):
    """The session cookie is set for /api only, so an assistant mounted at /ai never sees it."""
    def application(request):
        if request.url.path == "/api/login":
            return httpx.Response(200, json={}, headers={"set-cookie": "session=s-1; Path=/api; HttpOnly"})
        signed = "session=s-1" in request.headers.get("cookie", "")
        return httpx.Response(200, json={"user": "7"}) if signed else httpx.Response(401, json={"error": "sign in"})

    @contextmanager
    def running_app():
        with httpx.Client(base_url="http://127.0.0.1:8000", transport=httpx.MockTransport(application)) as client:
            yield client

    signed = Suite.model_validate({"setup": [{"request": "POST /api/login", "body": {"user": "demo"}}],
                                   "tasks": [{"id": "any", "prompt": "-"}]})
    outcome = check_page(signed, running_app, f"http://localhost:5173{assistant}")
    assert outcome["passed"] is passed and (passed or "401" in outcome["detail"])
