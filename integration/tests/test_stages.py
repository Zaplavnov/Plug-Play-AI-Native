"""The workflow stages with a scripted model: checks and feedback, no network."""

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))

from discover import Snapshot  # noqa: E402
from generate import check_usage, generate, runtime_config  # noqa: E402
from manifest import Operations  # noqa: E402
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
        content = None if calls else reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)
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


def test_survey_repairs_final_reply_after_reading_budget(snapshot):
    final = "<think>metadata</think>\n```json\n" + json.dumps(ACTIONS) + "\n```"
    client = Script(
        {"app": APP, "routes": ROUTES},
        ("read", {"path": "server.js", "start": 1, "end": 4}),
        "<think>unfinished response",
        final,
    )
    document = survey(client, "m", snapshot, workers=1, max_rounds=2)
    assert len(document["actions"]) == 2
    assert "Исправь ошибки" in client.requests[-1][-1]["content"]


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
    client = Script({"capabilities": [unknown], "coverage_notes": [], "current_user": None},
                    {"capabilities": [SCENARIO], "coverage_notes": ["Удаление не предложено."], "current_user": None})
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
    catalog = propose(Script({"capabilities": [SCENARIO], "coverage_notes": [], "current_user": None}), "m", surveyed)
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
    catalog = propose(Script({"capabilities": [search], "coverage_notes": [], "current_user": None}), "m", surveyed)
    reply = {"operations": [{"capability_id": "find_task", "inputs": {
        "task_id": {"type": "integer", "description": "Задача."},
        "fields": {"type": "string", "description": "Какие поля вернуть.", "required": False}},
        "steps": [{**step("task", "GET", "/api/tasks/:id"), "query": {"fields": {"kind": "input", "name": "fields"}}}]}]}
    published = generate(Script(reply), "m", catalog, workers=1).operations[0]
    assert published.input_schema["required"] == ["task_id"]
    assert set(published.input_schema["properties"]) == {"task_id", "fields"}
    assert "required" not in published.input_schema["properties"]["fields"]
    assert published.steps[0].query["fields"].name == "fields"


def test_survey_accepts_routes_of_a_mounted_router(tmp_path):
    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / "users.ts").write_text(
        'router.get("/search", find);\nrouter.get("/", list);\n\n\n\n\n\n@router.get("/{user_id}")\n', encoding="utf-8")
    git("add", ".")
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "init")
    mounted = Snapshot(tmp_path, "HEAD")
    routes = [{"method": "GET", "path": "/users/search", "file": "users.ts", "line": 1},
              {"method": "GET", "path": "/users", "file": "users.ts", "line": 2},
              {"method": "GET", "path": "/users/{user_id}", "file": "users.ts", "line": 8}]
    one = action("get_user", "GET", "/users/:user_id", "read", (1, 2))
    one["parameters"] = [{**TASK_ID, "name": "user_id"}]
    search = {**action("search_users", "GET", "/users/search", "read", (1, 2)), "parameters": []}
    listing = {**action("list_users", "GET", "/users", "read", (1, 2)), "parameters": []}
    for item in (search, listing, one):
        item["evidence"][0]["path"] = "users.ts"
    client = Script({"app": APP, "routes": routes}, ("read", {"path": "users.ts", "start": 1, "end": 2}),
                    {"actions": [search, listing, one]})
    assert len(survey(client, "m", mounted, workers=1)["actions"]) == 3


def test_generation_rejects_an_update_that_sends_nothing_and_allows_clearing(surveyed):
    patch = {**action("update_task", "PATCH", "/api/tasks/:id", "write")}
    patch["evidence"][0]["excerpt"] = "app.patch('/api/tasks/:id')"
    patch["parameters"] = [TASK_ID, {**TASK_ID, "name": "note", "location": "body", "type": "string", "required": False}]
    surveyed["actions"].append(patch)
    clear = {"id": "clear_task_note", "title": "Очистить заметку", "kind": "atomic", "uses": ["update_task"],
             "inputs": [{"name": "task_id", "type": "integer", "description": "Задача.", "required": True}],
             "behavior": "Отправляет note: null.", "value": "Убрать лишнее.", "uncertainty": []}
    catalog = propose(Script({"capabilities": [clear], "coverage_notes": [], "current_user": None}), "m", surveyed)

    def reply(body):
        return {"operations": [{"capability_id": "clear_task_note",
                                "inputs": {"task_id": {"type": "integer", "description": "Задача."}},
                                "steps": [{**step("update", "PATCH", "/api/tasks/:id"), "body": body}]}]}

    client = Script(reply(None), reply({"note": {"kind": "constant", "value": None}}))
    published = generate(client, "m", catalog, workers=1).operations[0]
    assert "must send a body" in client.requests[1][-1]["content"]
    assert published.steps[0].body["note"].value is None

    # A route without body fields, such as PATCH /tasks/:id/complete, is called with no body.
    bodiless = {"capability_id": "x", "inputs": {"task_id": {"type": "integer", "description": "Задача."}}, "steps": [{**step("go", "PATCH", "/api/tasks/:id/complete")}]}
    check_usage(Operations.model_validate({"operations": [bodiless]}).operations[0],
                {"bindings": [{"method": "PATCH", "path": "/api/tasks/:id/complete", "inputs": "Параметры: id (path, integer)"}]})


def test_proposals_name_the_who_am_i_request_and_the_config_carries_it(surveyed):
    me = {**action("get_me", "GET", "/api/me", "read"), "parameters": []}
    me["evidence"][0]["excerpt"] = "app.get('/api/me')"
    surveyed["actions"].append(me)
    wrong = {"capabilities": [SCENARIO], "coverage_notes": [], "current_user": {"action": "get_task", "field": "id"}}
    right = {**wrong, "current_user": {"action": "get_me", "field": "user.id"}}
    client = Script(wrong, right)
    catalog = propose(client, "m", surveyed)
    assert "GET action without parameters" in client.requests[1][-1]["content"]
    assert catalog["app"]["identity"] == {"request": "GET /api/me", "field": "user.id", "returns": me["returns"]}
    config = runtime_config(catalog, base_url="http://app", package="package.approved.json", model="m")
    assert 'identity:\n    request: "GET /api/me"\n    field: "user.id"' in config


def test_the_users_own_record_is_addressed_by_current_user_not_by_a_made_up_constant():
    """Found on the Real World App: "/users/:userId" for "my profile" was compiled with the constant "current_user.id"."""
    mine = {"capability_id": "x", "inputs": {"name": {"type": "string", "description": "Имя."}},
            "steps": [{**step("go", "PATCH", "/api/users/:id"), "body": {"name": {"kind": "input", "name": "name"}}}]}
    binding = {"bindings": [{"method": "PATCH", "path": "/api/users/:id", "inputs": "Параметры: id (path, string), name (body, string)"}]}

    def compiled(value):
        mine["steps"][0]["path_params"] = {"id": value}
        return Operations.model_validate({"operations": [mine]}).operations[0]

    with pytest.raises(ValueError, match="current_user"):
        check_usage(compiled({"kind": "constant", "value": "current_user.id"}), binding)
    check_usage(compiled({"kind": "current_user"}), binding)


def test_an_input_for_the_users_own_identifier_gives_way_to_current_user(surveyed):
    """Found on the Real World App: the catalog asked for user_id, the operation took it from current_user, and
    the check of inputs sent the model in circles."""
    catalog = propose(Script({"capabilities": [SCENARIO], "coverage_notes": [], "current_user": None}), "m", surveyed)
    own = operation({})
    for item in own["operations"][0]["steps"]:
        item["path_params"] = {"id": {"kind": "current_user"}}
    assert generate(Script(own), "m", catalog, workers=1).operations[0].input_schema["properties"] == {}
    with pytest.raises(ValueError, match="must be exactly"):  # without current_user a dropped input is still an error
        missing = operation({})
        for item in missing["operations"][0]["steps"]:
            item["path_params"] = {"id": {"kind": "constant", "value": 7}}
        generate(Script(*[missing] * 12), "m", catalog, workers=1)


def test_an_input_that_no_request_can_take_is_sent_back(surveyed):
    """Found on a recipe application: "search by title" over GET /recipe without parameters declared two
    inputs, and the generator could neither send nor drop them."""
    listing = {**action("list_tasks", "GET", "/api/tasks", "read"), "parameters": []}
    listing["evidence"][0]["excerpt"] = "app.get('/api/tasks')"
    surveyed["actions"].append(listing)
    search = {"id": "search_tasks", "title": "Найти задачи по названию", "kind": "atomic", "uses": ["list_tasks"],
              "inputs": [{"name": "title_query", "type": "string", "description": "Фрагмент названия.", "required": False}],
              "behavior": "Читает все задачи и отбирает по названию.", "value": "Поиск.", "uncertainty": []}
    client = Script({"capabilities": [search], "coverage_notes": [], "current_user": None},
                    {"capabilities": [{**search, "inputs": []}], "coverage_notes": [], "current_user": None})
    assert propose(client, "m", surveyed)["capabilities"][0]["inputs"] == []
    assert "an input exists only to fill a parameter" in client.requests[1][-1]["content"]


def test_the_answer_is_found_after_whatever_the_model_wrote_before_it():
    """Found on the Real World App: a reply began with a copy of a file fragment as JSON, the answer came after it,
    and the survey of 34 routes was lost on the last allowed request."""
    from llm import strip_fence

    assert strip_fence('{"text":"enum Status {}"}\n{"actions": [{"id": "a"}]}') == '{"actions": [{"id": "a"}]}'
    assert strip_fence('Вот ответ:\n```json\n{"a": {"b": 1}}\n```') == '{"a": {"b": 1}}'
    assert strip_fence('{"a": 1}') == '{"a": 1}' and strip_fence("не JSON") == "не JSON"
