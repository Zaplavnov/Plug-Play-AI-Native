from contextlib import contextmanager

import httpx
import pytest
from langchain_core.messages import AIMessage

from pnp_runtime.config import Application, Config
from pnp_runtime.evals import EvalError, Suite, run_suite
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
