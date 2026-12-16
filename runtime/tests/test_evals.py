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
