"""The panel's API with the model stages replaced by small scripts: no network, no model."""

import io
import json
import sys
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pnp_panel.server import create_app
from pnp_panel.stages import Runner, explain

CATALOG = {
    "schema_version": 1, "commit": "0" * 40, "model": "m", "app": {"name": "Demo", "description": "Демо."},
    "coverage_notes": ["Удаление не предложено."],
    "capabilities": [
        {"id": "list_items", "title": "Показать товары", "kind": "atomic", "effect": "read", "value": "Видеть склад.",
         "bindings": [{"method": "GET", "path": "/items", "inputs": "нет"}], "inputs": [], "behavior": "Читает список.",
         "uncertainty": [], "evidence": []},
        {"id": "add_item", "title": "Добавить товар", "kind": "atomic", "effect": "write", "value": "Завести товар.",
         "bindings": [{"method": "POST", "path": "/items", "inputs": "name"}],
         "inputs": [{"name": "name", "type": "string", "description": "Название.", "required": True}],
         "behavior": "Создаёт товар.", "uncertainty": [], "evidence": []},
    ],
}
SURVEY = {"app": {"name": "Demo", "description": "Демо.", "authentication": "нет"}, "actions": [
    {"id": "list_items", "method": "GET", "path": "/items", "title": "Список", "effect": "read", "behavior": "Читает."}]}


FAIL_PATCH = {"fail": True}


def writer(path: Path, document) -> list[str]:
    """A command that stands in for a model stage: writes the stage's result and a log line."""
    text = document if isinstance(document, str) else json.dumps(document, ensure_ascii=False)
    return [sys.executable, "-c", f"import sys; open({str(path)!r}, 'w').write({text!r}); print('готово')"]


def fake_commands(project, stage, *, model, git_url=None, trials=1):
    if stage == "survey":
        return [writer(project.file("survey.json"), SURVEY)]
    if stage == "propose":
        return [writer(project.file("catalog.json"), CATALOG)]
    if stage == "patch":
        if FAIL_PATCH["fail"]:
            return [[sys.executable, "-c", "import sys; print('Ошибка: модель недоступна'); sys.exit(1)"]]
        return [writer(project.file("assistant.patch"), "diff --git a/x b/x\n")]
    if stage == "generate":
        package = {"operations": [{"capability_id": "list_items", "title": "Показать товары", "inputSchema": {},
                                   "steps": [{"method": "GET", "path": "/items"}]}]}
        config = "application: {name: Demo, base_url: http://127.0.0.1:8000}\npackage: package.approved.json\n"
        return [writer(project.file("package.approved.json"), package), writer(project.file("pnp.yaml"), config)]
    if stage == "launch":
        project.file("demo").mkdir(exist_ok=True)
        launched = {"url": "http://127.0.0.1:8730/", "assistant_url": "http://127.0.0.1:8730/api/pnp-ai",
                    "attempts": 2, "notes": [], "repairs": [{"attempt": 1, "stage": "build", "logs": "x"}]}
        return [writer(project.file("demo/compose.json"), {}), writer(project.file("demo/launch.json"), launched)]
    if stage == "stop":
        return [writer(project.file("stopped"), "yes")]
    if stage == "evaluate":
        run = lambda passed: {"passed": passed, "failures": [] if passed else ["GET /items: нет товара"], "tools": ["add_item"]}  # noqa: E731
        measured = {"summary": {"tasks": 2, "trials_per_task": trials, "pass_rate": 0.5, "pass_k": 0.5, "avg_seconds": 3.0},
                    "results": {"list": [run(True)] * trials, "add": [run(False)] * trials},
                    "page": {"url": "http://127.0.0.1:1/ai", "passed": True, "user": "7", "detail": ""}}
        # Like pnp-eval: the report is written, and the exit code says that a task was not solved.
        return [writer(project.file("eval-report.json"), measured), [sys.executable, "-c", "import sys; sys.exit(1)"]]
    raise AssertionError(stage)


@pytest.fixture
def panel(tmp_path):
    runner = Runner(build=fake_commands, model="m")
    client = TestClient(create_app(tmp_path / "workspace", runner))
    client.workspace = tmp_path / "workspace"
    return client, runner


def archive(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        for name, text in files.items():
            bundle.writestr(name, text)
    return buffer.getvalue()


def upload(client, files):
    return client.post("/api/projects", files={"archive": ("shop.zip", archive(files), "application/zip")})


def finish(client, runner, project_id):
    runner.threads[project_id].join(30)
    return client.get(f"/api/projects/{project_id}").json()


def test_stage_timings_survive_retries_and_panel_restart(panel):
    client, runner = panel
    pid = upload(client, {"server.js": "app.get('/items')"}).json()["id"]
    path = f"/api/projects/{pid}"
    for _ in range(2):
        assert client.post(f"{path}/stages/survey/run").status_code == 202
        record = finish(client, runner, pid)["stages"]["survey"]
        assert record["status"] == "done"
        assert record["duration_seconds"] > 0

    state_file = client.workspace / pid / "state.json"
    state = json.loads(state_file.read_text())
    assert len(state["stages"]["survey"]["runs"]) == 2
    state["stages"]["propose"].update(status="running", started=record["finished"])
    state["stages"]["source"].pop("runs")
    state["stages"]["source"].pop("duration_seconds")
    state_file.write_text(json.dumps(state))

    restarted = TestClient(create_app(client.workspace, runner)).get(path).json()
    assert restarted["server_time"]
    assert restarted["stages"]["survey"] == record
    assert len(restarted["stages"]["source"]["runs"]) == 1
    interrupted = restarted["stages"]["propose"]["runs"][0]
    assert interrupted["status"] == "failed"
    assert interrupted["duration_seconds"] is None


def test_uploaded_code_goes_through_survey_proposals_and_approval(panel):
    client, runner = panel
    project = upload(client, {"shop/server.js": "app.get('/items')", "shop/node_modules/x/index.js": "junk"}).json()
    assert project["name"] == "shop" and project["stages"]["source"]["status"] == "done"
    pid = project["id"]

    # Stages run in order: proposals need a survey.
    assert client.post(f"/api/projects/{pid}/stages/propose/run").status_code == 400
    assert client.post(f"/api/projects/{pid}/stages/survey/run").status_code == 202
    assert finish(client, runner, pid)["summary"]["survey"]["actions"] == 1
    assert "готово" in client.get(f"/api/projects/{pid}/stages/survey/log").text
    client.post(f"/api/projects/{pid}/stages/propose/run")
    finish(client, runner, pid)

    catalog = client.get(f"/api/projects/{pid}/catalog").json()
    # Nothing is approved until the developer decides; a change of data asks the user by default.
    assert [(c["id"], c["approved"], c["confirmation"]) for c in catalog["capabilities"]] == [
        ("list_items", False, "none"), ("add_item", False, "required")]
    decision = {"capabilities": {"list_items": {"approved": True, "confirmation": "none"},
                                 "add_item": {"approved": False, "confirmation": "required"}}}
    assert client.put(f"/api/projects/{pid}/approval", json=decision).json() == {"approved": 1}
    state = client.get(f"/api/projects/{pid}").json()
    assert state["stages"]["approve"]["status"] == "done" and state["summary"]["approve"]["approved"] == 1
    approved = json.loads((client.workspace / pid / "catalog.approved.json").read_text(encoding="utf-8"))
    assert [item["id"] for item in approved["capabilities"]] == ["list_items"]

    unknown = {"capabilities": {"drop_database": {"approved": True}}}
    assert client.put(f"/api/projects/{pid}/approval", json=unknown).status_code == 400

    # Running the survey again makes the later results stale.
    client.post(f"/api/projects/{pid}/stages/survey/run")
    state = finish(client, runner, pid)
    assert state["stages"]["propose"]["status"] == "pending" and "approve" not in state["summary"]


def test_failed_stage_shows_its_last_log_line_and_can_be_retried(panel):
    client, runner = panel
    pid = upload(client, {"server.js": "x"}).json()["id"]
    client.post(f"/api/projects/{pid}/stages/patch/run")
    stage = finish(client, runner, pid)["stages"]["patch"]
    assert stage["status"] == "failed" and stage["error"] == "Ошибка: модель недоступна"
    assert "OPENAI_BASE_URL" in explain("survey", "Ошибка: Connection error.")
    assert "открыт для чтения" in explain("source", "and the repository exists.")
    assert client.post(f"/api/projects/{pid}/stages/patch/run").status_code == 202
    finish(client, runner, pid)


def test_bad_sources_are_refused_with_a_message(panel):
    client, _ = panel
    assert client.post("/api/projects").status_code == 400
    for url in ("file:///etc", "git@github.com:a/b.git", "https://github.com/a/b --upload-pack=x", "http://github.com/a/b"):
        reply = client.post("/api/projects", data={"git_url": url})
        assert reply.status_code == 400 and "https://" in reply.json()["detail"]
    reply = client.post("/api/projects", files={"archive": ("x.zip", b"not a zip", "application/zip")})
    assert reply.status_code == 400 and "zip" in reply.json()["detail"]
    reply = upload(client, {"../escape.txt": "x"})
    assert reply.status_code == 400 and "недопустимый путь" in reply.json()["detail"]
    assert client.get("/api/projects").json() == []
    assert client.get("/api/projects/../../etc").status_code == 404


def test_git_project_accepts_markdown_materials_and_detail_only_lists_names(panel):
    client, runner = panel
    runner.start = lambda project, stage, **kwargs: None
    response = client.post("/api/projects", data={
        "git_url": "https://github.com/example/shop",
        "description": "Каталог товаров и правила оформления заказов.",
    }, files=[
        ("documents", ("catalog.md", "# Каталог\nОписание товаров".encode(), "text/markdown")),
        ("documents", ("Условия доставки.md", "# Заказы\nБесплатная доставка от пяти товаров".encode(), "text/markdown")),
    ])
    assert response.status_code == 201
    project = response.json()
    detail = client.get(f"/api/projects/{project['id']}").json()
    assert detail["summary"]["materials"] == {
        "documents": ["catalog.md", "Условия доставки.md"], "has_description": True,
    }
    root = client.workspace / project["id"]
    assert (root / "docs/catalog.md").read_text(encoding="utf-8").startswith("# Каталог")
    assert (root / "docs/Условия доставки.md").exists()
    assert "Каталог товаров" in (root / "docs/description/description.md").read_text(encoding="utf-8")
    assert "Бесплатная доставка" not in response.text and "Каталог товаров" not in response.text


@pytest.mark.parametrize("name,content", [
    ("../escape.md", b"x"), ("CON.md", b"x"), ("notes.txt", b"x"), ("bad.md", b"\xff"),
])
def test_invalid_materials_are_rejected_before_project_creation(panel, name, content):
    client, _ = panel
    response = client.post("/api/projects", data={"git_url": "https://github.com/example/shop"},
                           files=[("documents", (name, content, "text/markdown"))])
    assert response.status_code == 400
    assert client.get("/api/projects").json() == []


def test_duplicate_material_names_and_oversized_description_are_rejected(panel):
    client, _ = panel
    duplicate = client.post("/api/projects", data={"git_url": "https://github.com/example/shop"}, files=[
        ("documents", ("Guide.md", b"one", "text/markdown")),
        ("documents", ("guide.md", b"two", "text/markdown")),
    ])
    assert duplicate.status_code == 400
    too_long = client.post("/api/projects", data={"git_url": "https://github.com/example/shop", "description": "x" * 20001})
    assert too_long.status_code == 400
    assert client.get("/api/projects").json() == []


def test_description_only_with_empty_browser_file_placeholder(panel):
    client, runner = panel
    runner.start = lambda project, stage, **kwargs: None
    response = client.post("/api/projects", data={
        "git_url": "https://github.com/example/shop", "description": "Описание приложения",
    }, files=[("documents", ("", b"", "application/octet-stream"))])
    assert response.status_code == 201
    details = response.json()["summary"]["materials"]
    assert details == {"documents": [], "has_description": True}
    assert (client.workspace / response.json()["id"] / "docs/description/description.md").exists()


def test_page_is_served(panel):
    client, _ = panel
    assert "Панель разработчика" in client.get("/").text
    assert client.get("/api/settings").json()["model"] == "m"


def test_demo_starts_after_tools_and_patch_and_stops_when_its_inputs_change(panel, monkeypatch):
    client, runner = panel
    monkeypatch.setattr("pnp_panel.stages.apply_approval_to_package", lambda project: None)

    def demo_is_ready(address, assistant_path):
        assert address.port == 8730
        assert assistant_path == "/api/pnp-ai"
        return True

    monkeypatch.setattr("pnp_panel.server.demo_ready", demo_is_ready)
    monkeypatch.setitem(FAIL_PATCH, "fail", False)
    pid = upload(client, {"server.js": "x"}).json()["id"]
    endpoint = {}
    creates = []

    def agent_request(method, path, payload=None):
        if method == "POST":
            assert path == "/api/endpoints"
            assert payload["name"] == f"pnp-public-demo-{pid}"
            assert payload["traffic_policy"]["on_http_request"][0]["actions"][0]["config"]["headers"] == {
                "host": "127.0.0.1:8730",
            }
            creates.append(payload)
            endpoint.update(url="https://demo.example", upstream=payload["upstream"])
        else:
            assert path == f"/api/endpoints/pnp-public-demo-{pid}"
            if method == "DELETE":
                endpoint.clear()
            return endpoint or None

    monkeypatch.setattr("pnp_panel.demo_access.agent_request", agent_request)
    run = lambda stage: (client.post(f"/api/projects/{pid}/stages/{stage}/run"), finish(client, runner, pid))[1]  # noqa: E731
    run("survey"), run("propose")
    client.put(f"/api/projects/{pid}/approval", json={"capabilities": {"list_items": {"approved": True}}})
    # The demo needs both the tools and the patch.
    assert client.post(f"/api/projects/{pid}/stages/launch/run").status_code == 400
    run("generate"), run("patch")
    state = run("launch")
    assert state["stages"]["launch"]["status"] == "done"
    assert state["summary"]["launch"]["url"] == "http://127.0.0.1:8730/" and state["summary"]["launch"]["attempts"] == 2
    assert state["summary"]["launch"]["public_url"] is None
    for _ in range(2):
        assert client.post(f"/api/projects/{pid}/demo/publish").json() == {"url": "https://demo.example/"}
    assert len(creates) == 1
    assert client.get(f"/api/projects/{pid}").json()["summary"]["launch"]["public_url"] == "https://demo.example/"

    # New tools: the running demo is stopped and the step is open again; the patch stays valid.
    state = run("generate")
    assert not endpoint
    assert (client.workspace / pid / "stopped").exists()
    assert state["stages"]["launch"]["status"] == "pending" and "launch" not in state["summary"]
    assert state["stages"]["patch"]["status"] == "done"

    run("launch")
    assert client.post(f"/api/projects/{pid}/demo/publish").status_code == 200
    # A task the assistant did not solve is a result of the evaluation, not a failure of the step.
    state = run("evaluate")
    assert state["stages"]["evaluate"]["status"] == "done" and state["summary"]["evaluate"]["pass_rate"] == 0.5
    assert [result["passed"] for result in state["summary"]["evaluate"]["results"]] == [True, False]
    assert state["summary"]["launch"]["url"], "the evaluation leaves the demo running"
    assert state["summary"]["launch"]["public_url"] == "https://demo.example/"
    assert state["summary"]["evaluate"]["page"]["passed"]
    # Three attempts per task: a task is solved only when every attempt solved it.
    client.post(f"/api/projects/{pid}/stages/evaluate/run?trials=3")
    results = finish(client, runner, pid)["summary"]["evaluate"]["results"]
    assert [(result["passed"], result["solved_runs"]) for result in results] == [(True, 3), (False, 0)]
    assert client.post(f"/api/projects/{pid}/stages/evaluate/run?trials=9").status_code == 400
    assert state["report"]["assistant"]["tasks"] == 2
    monkeypatch.setattr("pnp_panel.server.demo_ready", lambda address, assistant_path: False)
    assert client.post(f"/api/projects/{pid}/demo/publish").status_code == 409
    state = client.post(f"/api/projects/{pid}/demo/stop").json()
    assert state["stages"]["launch"]["status"] == "pending" and "launch" not in state["summary"]
    # Without a running demo there is nothing to evaluate against.
    assert client.post(f"/api/projects/{pid}/stages/evaluate/run").status_code == 400


def test_running_stage_can_be_stopped(panel, monkeypatch):
    client, runner = panel
    slow = lambda project, stage, **_: [[sys.executable, "-c", "import time; print('долго', flush=True); time.sleep(60)"]]  # noqa: E731
    monkeypatch.setattr(runner, "build", slow)
    pid = upload(client, {"server.js": "x"}).json()["id"]
    assert client.post(f"/api/projects/{pid}/cancel").status_code == 400  # nothing runs yet
    client.post(f"/api/projects/{pid}/stages/survey/run")
    while pid not in runner.processes:
        pass
    assert client.post(f"/api/projects/{pid}/cancel").status_code == 200
    stage = finish(client, runner, pid)["stages"]["survey"]
    assert stage["status"] == "failed" and stage["error"] == "Этап остановлен."
