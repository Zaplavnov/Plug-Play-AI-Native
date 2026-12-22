"""The workflow stages with a scripted model: checks and feedback, no network."""

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))

from discover import Snapshot  # noqa: E402
from generate import generate, runtime_config  # noqa: E402
from propose import propose  # noqa: E402
from survey import survey  # noqa: E402

SERVER = """const app = require('./app');
// tasks
app.get('/api/tasks/:id', (req) => store.get(req.params.id));
app.post('/api/tasks/:id/complete', (req) => store.complete(req.params.id));
"""


class Script:
    """Stands in for the OpenAI client: replies in order and records what it was asked."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, *, model, messages, **options):
        self.requests.append(list(messages))
        reply = self.replies.pop(0)
        calls = None
        if isinstance(reply, tuple):  # a tool call: (name, arguments)
            function = SimpleNamespace(name=reply[0], arguments=json.dumps(reply[1]))
            calls = [SimpleNamespace(id="call", function=function)]
        content = None if calls else json.dumps(reply, ensure_ascii=False)
        dump = {"role": "assistant", **({"content": content} if content else {})}
        if calls:
            dump["tool_calls"] = [{"id": "call", "type": "function",
                                   "function": {"name": reply[0], "arguments": json.dumps(reply[1])}}]
        message = SimpleNamespace(content=content, tool_calls=calls, model_dump=lambda **_: dump)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


@pytest.fixture
def snapshot(tmp_path):
    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / "server.js").write_text(SERVER, encoding="utf-8")
    git("add", ".")
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "init")
    return Snapshot(tmp_path, "HEAD")


APP = {"name": "Tracker", "description": "Доска задач.", "authentication": "нет",
       "concepts": [{"name": "Задача", "meaning": "Единица работы."}]}
ROUTES = [{"method": "GET", "path": "/api/tasks/:id", "file": "server.js", "line": 3},
          {"method": "POST", "path": "/api/tasks/:id/complete", "file": "server.js", "line": 4}]
TASK_ID = {"name": "id", "location": "path", "type": "integer", "required": True, "description": "Задача."}


def action(id, method, path, effect, evidence=(3, 4)):
    return {"id": id, "method": method, "path": path, "title": id, "effect": effect, "parameters": [TASK_ID],
            "behavior": "Работает с задачей.", "returns": "subtasks: массив с полем done", "uncertainty": [],
            "evidence": [{"path": "server.js", "start": evidence[0], "end": evidence[1]}]}


ACTIONS = {"actions": [action("get_task", "GET", "/api/tasks/:id", "read"),
                       action("complete_task", "POST", "/api/tasks/:id/complete", "write")]}


def test_survey_lists_every_route_and_requires_read_evidence(snapshot):
    client = Script(
        {"app": APP, "routes": ROUTES},
        ACTIONS,                                               # cites lines it has not read
        ("read", {"path": "server.js", "start": 1, "end": 4}),
        ACTIONS,
    )
    document = survey(client, "m", snapshot, workers=1)
    assert [item["id"] for item in document["actions"]] == ["get_task", "complete_task"]
    assert document["app"]["name"] == "Tracker" and document["commit"] == snapshot.commit
    assert "app.get('/api/tasks/:id'" in document["actions"][0]["evidence"][0]["excerpt"]
    assert "read the evidence" in client.requests[2][-1]["content"]


def test_survey_rejects_invented_routes(snapshot):
    invented = [*ROUTES, {"method": "DELETE", "path": "/api/projects/:id", "file": "server.js", "line": 2}]
    client = Script({"app": APP, "routes": invented}, {"app": APP, "routes": ROUTES},
                    ("read", {"path": "server.js", "start": 1, "end": 4}), ACTIONS)
    survey(client, "m", snapshot, workers=1)
    assert "not declared near" in client.requests[1][-1]["content"]


def test_survey_resumes_from_cache(snapshot, tmp_path_factory):
    cache = tmp_path_factory.mktemp("out") / "survey.partial.json"
    replies = [{"app": APP, "routes": ROUTES}, ("read", {"path": "server.js", "start": 1, "end": 4}), ACTIONS]
    first = survey(Script(*replies), "m", snapshot, workers=1, cache=cache)
    assert survey(Script(), "m", snapshot, workers=1, cache=cache)["actions"] == first["actions"]


@pytest.fixture
def surveyed(snapshot):
    client = Script({"app": APP, "routes": ROUTES}, ("read", {"path": "server.js", "start": 1, "end": 4}), ACTIONS)
    return survey(client, "m", snapshot, workers=1)


SCENARIO = {"id": "complete_task_when_ready", "title": "Завершить задачу, если подзадачи закрыты",
            "kind": "scenario", "uses": ["get_task", "complete_task"],
            "inputs": [{"name": "task_id", "type": "integer", "description": "Задача.", "required": True}],
            "behavior": "Читает задачу и завершает её, если все подзадачи выполнены.",
            "value": "Не даёт закрыть незаконченную работу.", "uncertainty": []}


def test_proposals_become_a_catalog_built_from_surveyed_actions(surveyed):
    unknown = {**SCENARIO, "uses": ["get_task", "archive_task"]}
    client = Script({"capabilities": [unknown], "coverage_notes": []},
                    {"capabilities": [SCENARIO], "coverage_notes": ["Удаление не предложено."]})
    catalog = propose(client, "m", surveyed)
    capability = catalog["capabilities"][0]
    assert "unknown atomic actions ['archive_task']" in client.requests[1][-1]["content"]
    assert capability["effect"] == "mixed"
    assert [(b["method"], b["path"]) for b in capability["bindings"]] == [
        ("GET", "/api/tasks/:id"), ("POST", "/api/tasks/:id/complete")]
    assert "id (path, integer, обязателен)" in capability["bindings"][0]["inputs"]
    assert catalog["app"] == APP and catalog["commit"] == surveyed["commit"]
    assert "excerpt" in capability["evidence"][0]


def step(id, method, path, guard=None):
    return {"id": id, "method": method, "path": path, "body": None, "only_if_all_true": guard,
            "path_params": {"id": {"kind": "input", "name": "task_id"}}}


def operation(inputs):
    guard = {"source": {"kind": "response_field", "step": "task", "field": "subtasks"}, "field": "done"}
    return {"operations": [{"capability_id": "complete_task_when_ready", "inputs": inputs, "steps": [
        step("task", "GET", "/api/tasks/:id"), step("complete", "POST", "/api/tasks/:id/complete", guard)]}]}


def test_generation_keeps_approved_inputs_and_writes_runtime_config(surveyed):
    catalog = propose(Script({"capabilities": [SCENARIO], "coverage_notes": []}), "m", surveyed)
    renamed = operation({"id": {"type": "integer", "description": "Задача."}})
    renamed["operations"][0]["steps"][0]["path_params"]["id"]["name"] = "id"
    renamed["operations"][0]["steps"][1]["path_params"]["id"]["name"] = "id"
    client = Script(renamed, operation({"task_id": {"type": "integer", "description": "Задача."}}))
    package = generate(client, "m", catalog, workers=1)
    assert "must be exactly {'task_id': ('integer', True)}" in client.requests[1][-1]["content"]
    published = package.operations[0]
    assert published.review_required and published.input_schema["required"] == ["task_id"]
    assert published.steps[1].only_if_all_true.field == "done"

    config = runtime_config(catalog, base_url="http://127.0.0.1:1717", package="package.approved.json", model="m")
    assert 'name: "Tracker"' in config and 'base_url: "http://127.0.0.1:1717"' in config


def test_generation_supports_optional_inputs_and_query(surveyed):
    search = {"id": "find_task", "title": "Найти задачу", "kind": "atomic", "uses": ["get_task"],
              "inputs": [{"name": "task_id", "type": "integer", "description": "Задача.", "required": True},
                         {"name": "fields", "type": "string", "description": "Какие поля вернуть.", "required": False}],
              "behavior": "Читает задачу; fields уходит в query.", "value": "Быстрый просмотр.", "uncertainty": []}
    catalog = propose(Script({"capabilities": [search], "coverage_notes": []}), "m", surveyed)
    reply = {"operations": [{"capability_id": "find_task", "inputs": {
        "task_id": {"type": "integer", "description": "Задача."},
        "fields": {"type": "string", "description": "Какие поля вернуть.", "required": False}},
        "steps": [{**step("task", "GET", "/api/tasks/:id"), "query": {"fields": {"kind": "input", "name": "fields"}}}]}]}
    published = generate(Script(reply), "m", catalog, workers=1).operations[0]
    assert published.input_schema["required"] == ["task_id"]
    assert set(published.input_schema["properties"]) == {"task_id", "fields"}
    assert "required" not in published.input_schema["properties"]["fields"]
    assert published.steps[0].query["fields"].name == "fields"
