"""Evaluation tasks from the catalog: what is accepted and what goes back to the model."""

import json

import httpx
import pytest

from test_stages import Script

import tasks

SURVEY = {"app": {"name": "Todo"}, "actions": [
    {"method": "GET", "path": "/todos", "parameters": [], "returns": "список"},
    {"method": "POST", "path": "/todos", "parameters": [{"name": "title"}], "returns": "задача"},
    {"method": "DELETE", "path": "/todos/:id", "parameters": [], "returns": ""},
]}
CATALOG = {"capabilities": [
    {"id": "list_todos", "title": "Список", "effect": "read", "behavior": "", "inputs": []},
    {"id": "add_todo", "title": "Добавить", "effect": "write", "behavior": "", "inputs": []},
]}
LIST = {"id": "list", "prompt": "Что в списке?", "capability": "list_todos", "answer_contains": ["Молоко {run}"],
        "setup": [{"request": "POST /todos", "body": {"title": "Молоко {run}"}, "save": "todo"}]}
ADD = {"id": "add", "prompt": "Добавь задачу «Хлеб {run}»", "capability": "add_todo",
       "checks": [{"request": "GET /todos", "contains": {"*.title": "Хлеб {run}"}}]}


def check(*items, client=None):
    return tasks.check_tasks(json.dumps({"tasks": list(items)}), routes={"GET /todos", "POST /todos", "DELETE /todos/{}"},
                             capabilities={"list_todos": "read", "add_todo": "write"}, client=client)


@pytest.mark.parametrize("items, message", [
    ([LIST], "no task for"),
    ([LIST, {**ADD, "checks": []}], "needs a check"),
    ([LIST, {**ADD, "prompt": "Добавь задачу «Хлеб»"}], "{run}"),
    ([LIST, {**ADD, "checks": [{"request": "GET /tasks"}]}], "not a request of the application"),
    ([LIST, {**ADD, "capability": "remove_todo"}], "capability must be one of"),
    ([{**LIST, "answer_contains": []}, ADD], "needs answer_contains"),
    ([{**LIST, "answer_contains": ["2031-04-12"]}, ADD], "writes dates"),
    ([LIST, {**ADD, "checks": [{"request": "GET /todos", "contains": {"*": {"title": "Хлеб {run}"}}}]}], "not whole records"),
])
def test_a_suite_that_cannot_judge_the_assistant_is_rejected(items, message):
    with pytest.raises(ValueError, match=message):
        check(*items)


def test_a_task_whose_own_setup_fails_goes_back_to_the_model():
    """The application rejects the first setup body; the model is told why and corrects it."""
    def application(request):
        if request.method == "POST" and "title" not in json.loads(request.content):
            return httpx.Response(422, json={"detail": "title is required"})
        return httpx.Response(200, json=[] if request.method == "GET" else {"id": 1})

    broken = {**LIST, "setup": [{"request": "POST /todos", "body": {"name": "Молоко {run}"}}]}
    model = Script({"tasks": [broken, ADD]}, {"tasks": [LIST, ADD]})
    with httpx.Client(base_url="http://app.test", transport=httpx.MockTransport(application)) as app:
        written = tasks.write_tasks(model, "m", SURVEY, CATALOG, app=app)
    assert [task.id for task in written.tasks] == ["list", "add"]
    assert "title is required" in model.requests[1][-1]["content"]
