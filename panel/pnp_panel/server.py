"""HTTP API of the developer panel and the page that uses it.

    OPENAI_API_KEY=... OPENAI_MODEL=... pnp-panel [--workspace DIR] [--port 8720]
"""

import argparse
import importlib.util
import os
import socket
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit

import yaml
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel

from .demo_access import DemoAccessError, demo_address, demo_ready, public_url
from .projects import (
    DESCRIPTION_PATH, MAX_DOCUMENT_BYTES, MAX_DOCUMENTS, STAGES, Project, ProjectError, Projects,
    check_git_url, name_from_url, now, unpack_archive, validate_materials,
)
from .stages import INTEGRATION, Runner, save_approval
from .publication import preview as publication_preview, publish as publish_integration

# The quality report is a script of the integration project that needs nothing but its own file.
_spec = importlib.util.spec_from_file_location("pnp_report", INTEGRATION / "report.py")
quality = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(quality)

STATIC = Path(__file__).parent / "static"
MAX_UPLOAD_BYTES = 100 * 1024 * 1024


class Decisions(BaseModel):
    # Capability id -> {"approved": bool, "confirmation": "none" | "required"}.
    capabilities: dict[str, dict]


class PublicationRequest(BaseModel):
    api_url: str


def listens(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(0.3)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def overview(project: Project) -> dict:
    """What the page needs to draw a project: stage statuses and a short summary of every finished stage."""
    state = project.state
    summary = {}
    if project.file("survey.json").exists():
        survey = project.read_json("survey.json")
        summary["survey"] = {"app": survey["app"], "actions": len(survey["actions"])}
    if project.file("catalog.json").exists():
        summary["propose"] = {"capabilities": len(project.read_json("catalog.json")["capabilities"])}
    if project.file("approval.yaml").exists():
        approval = yaml.safe_load(project.file("approval.yaml").read_text(encoding="utf-8"))
        summary["approve"] = {"approved": sum(item["approved"] for item in approval["capabilities"].values())}
    if project.file("package.approved.json").exists():
        summary["generate"] = {"tools": len(project.read_json("package.approved.json")["operations"])}
    if project.file("assistant.patch").exists():
        patch = project.file("assistant.patch").read_text(encoding="utf-8")
        summary["patch"] = {"files": patch.count("diff --git ")}
    if project.file("demo/launch.json").exists():
        launch = project.read_json("demo/launch.json")
        summary["launch"] = {key: launch[key] for key in ("url", "attempts", "notes", "repairs")}
        summary["launch"]["assistant_path"] = urlsplit(launch.get("assistant_url") or "/ai").path
        # The demo may have stopped since: Docker restarted, or the application ran out of memory.
        summary["launch"]["alive"] = listens(urlsplit(launch["url"]).port)
    if project.file("eval-report.json").exists():
        evaluation = project.read_json("eval-report.json")
        review = project.read_json("eval-review.json") if project.file("eval-review.json").exists() else {}
        summary["evaluate"] = {
            **{key: evaluation["summary"][key] for key in ("tasks", "trials_per_task", "pass_rate", "pass_k", "avg_seconds")},
            # A task counts as solved when every attempt solved it; what went wrong comes from the first that did not.
            "results": [{"task": task, "passed": all(run["passed"] for run in runs),
                         "solved_runs": sum(run["passed"] for run in runs),
                         "failures": next((run["failures"] for run in runs if not run["passed"]), []),
                         "tools": runs[0]["tools"], "review": review.get(task)} for task, runs in evaluation["results"].items()],
            "page": evaluation.get("page"),
        }
    try:
        report = quality.report(project.root)
        for step in report["funnel"]:
            del step["requests"]  # the page shows counts and what was lost, not the full lists
    except (OSError, ValueError, KeyError, TypeError):
        report = None  # a stage is writing its file right now; the next poll will read it whole
    docs = project.file("docs")
    summary["materials"] = {
        "documents": sorted(path.name for path in docs.glob("*.md")),
        "has_description": project.file(DESCRIPTION_PATH).is_file(),
    }
    return {**state, "summary": summary, "report": report, "server_time": now()}


def create_app(workspace: Path, runner: Runner | None = None) -> FastAPI:
    projects = Projects(workspace)
    runner = runner or Runner()
    app = FastAPI(title="Plug and Play AI Native panel")
    demo_lock = Lock()

    def demo_overview(project: Project):
        state = overview(project)
        launch = state["summary"].get("launch")
        if launch and state["stages"]["launch"]["status"] == "done":
            launch.update(ready=False, public_url=None)
            try:
                address = demo_address(launch["url"])
                launch["ready"] = demo_ready(address, launch["assistant_path"])
                if launch["ready"]:
                    launch["public_url"] = public_url(project.id, address)
            except DemoAccessError:
                pass
        return state

    def find(project_id: str) -> Project:
        try:
            return projects.get(project_id)
        except KeyError:
            raise HTTPException(404, "Проект не найден.") from None

    def guarded(action):
        try:
            return action()
        except ProjectError as error:
            raise HTTPException(400, str(error)) from None

    @app.get("/")
    def page():
        # The page is one file that changes with the panel: never serve a stale copy.
        return FileResponse(STATIC / "index.html", headers={"cache-control": "no-cache"})

    @app.get("/api/settings")
    def settings():
        return {"model": runner.model, "stages": STAGES}

    @app.get("/api/projects")
    def list_projects():
        return [overview(project) for project in projects.all()]

    @app.post("/api/projects", status_code=201)
    async def create_project(
        git_url: str | None = Form(None),
        archive: UploadFile | None = File(None),
        documents: list[UploadFile | str] | None = File(None),
        description: str | None = Form(None),
    ):
        if len(documents or []) > MAX_DOCUMENTS:
            raise HTTPException(400, f"Можно загрузить не больше {MAX_DOCUMENTS} Markdown-файлов.")
        uploaded = []
        for document in documents or []:
            if isinstance(document, str):
                if document:
                    raise HTTPException(400, "Документацию нужно прикрепить файлом Markdown.")
                continue
            if document.filename:
                content = await document.read(MAX_DOCUMENT_BYTES + 1)
                if len(content) > MAX_DOCUMENT_BYTES:
                    raise HTTPException(413, "Markdown-файл больше 2 МБ.")
                uploaded.append((document.filename, content))
        try:
            materials = validate_materials(uploaded, description)
        except ProjectError as error:
            raise HTTPException(400, str(error)) from None
        if archive is not None and archive.filename:
            data = await archive.read(MAX_UPLOAD_BYTES + 1)
            if len(data) > MAX_UPLOAD_BYTES:
                raise HTTPException(413, "Архив больше 100 МБ.")
            project = projects.create(Path(archive.filename).stem, f"архив {archive.filename}")
            started = now()
            try:
                unpack_archive(data, project.repo)
                project.save_materials(materials, description)
            except ProjectError as error:
                projects.delete(project)
                raise HTTPException(400, str(error)) from None
            project.update("source", status="done", started=started, finished=now())
        elif git_url:
            git_url = guarded(lambda: check_git_url(git_url))
            project = projects.create(name_from_url(git_url), git_url)
            project.save_materials(materials, description)
            runner.start(project, "source", git_url=git_url)
        else:
            raise HTTPException(400, "Укажите ссылку на репозиторий или загрузите архив с кодом.")
        return overview(project)

    @app.get("/api/projects/{project_id}")
    def get_project(project_id: str):
        return demo_overview(find(project_id))

    @app.delete("/api/projects/{project_id}", status_code=204)
    def delete_project(project_id: str):
        project = find(project_id)
        with demo_lock:
            if any(record["status"] == "running" for record in project.state["stages"].values()):
                raise HTTPException(400, "Дождитесь окончания текущего этапа.")
            runner.stop_demo(project)
            projects.delete(project)

    @app.post("/api/projects/{project_id}/demo/stop")
    def stop_demo(project_id: str):
        project = find(project_id)
        with demo_lock:
            if any(project.state["stages"][name]["status"] == "running" for name in ("launch", "evaluate", "publish")):
                raise HTTPException(400, "Дождитесь окончания текущего этапа.")
            runner.stop_demo(project)
            project.update("launch", status="pending", error=None, started=None, finished=None)
        return overview(project)

    @app.post("/api/projects/{project_id}/demo/publish")
    def publish_demo(project_id: str):
        with demo_lock:
            project = find(project_id)
            launch = overview(project)
            demo = launch["summary"].get("launch")
            if launch["stages"]["launch"]["status"] != "done" or not demo:
                raise HTTPException(409, "Дождитесь запуска демо.")
            try:
                address = demo_address(demo["url"])
                if not demo_ready(address, demo["assistant_path"]):
                    raise HTTPException(409, "Приложение сейчас недоступно. Запустите демо снова.")
                url = public_url(project.id, address, publish=True)
            except DemoAccessError as error:
                raise HTTPException(502, str(error)) from None
            if url is None:
                raise HTTPException(502, "ngrok не вернул внешний адрес демо.")
            return {"url": url}

    @app.post("/api/projects/{project_id}/stages/{stage}/run", status_code=202)
    def run_stage(project_id: str, stage: str, trials: int = 1):
        project = find(project_id)
        # What a stage is built on. The patch needs only the code; the demo needs the tools and the patch.
        needs = {"survey": ["source"], "propose": ["survey"], "generate": ["approve"], "patch": ["source"],
                 "launch": ["generate", "patch"], "evaluate": ["launch"]}
        if stage not in needs:
            raise HTTPException(404, "Такого этапа нет.")
        with demo_lock:
            stages = project.state["stages"]
            if any(stages[name]["status"] != "done" for name in needs[stage]):
                raise HTTPException(400, "Сначала завершите предыдущие этапы.")
            if stage == "evaluate" and not project.file("demo/launch.json").exists():
                raise HTTPException(400, "Оценка идёт на запущенном демо: запустите его на предыдущем шаге.")
            if not 1 <= trials <= 5:
                raise HTTPException(400, "Попыток на задачу может быть от одной до пяти.")
            guarded(lambda: runner.start(project, stage, **({"trials": trials} if stage == "evaluate" else {})))
        return overview(project)

    @app.post("/api/projects/{project_id}/cancel")
    def cancel(project_id: str):
        project = find(project_id)
        guarded(lambda: runner.cancel(project))
        return overview(project)

    @app.get("/api/projects/{project_id}/stages/{stage}/log", response_class=PlainTextResponse)
    def stage_log(project_id: str, stage: str, offset: int = 0):
        project = find(project_id)
        if stage not in STAGES:
            raise HTTPException(404, "Такого этапа нет.")
        path = project.log(stage)
        return path.read_text(encoding="utf-8", errors="replace")[max(offset, 0):] if path.exists() else ""

    @app.get("/api/projects/{project_id}/survey")
    def get_survey(project_id: str):
        project = find(project_id)
        if not project.file("survey.json").exists():
            raise HTTPException(404, "Разведка ещё не выполнена.")
        survey = project.read_json("survey.json")
        return {"app": survey["app"], "actions": [
            {key: action[key] for key in ("id", "method", "path", "title", "effect", "behavior")}
            for action in survey["actions"]
        ]}

    @app.get("/api/projects/{project_id}/catalog")
    def get_catalog(project_id: str):
        """Proposed capabilities with the current decisions (nothing is approved until the developer says so)."""
        project = find(project_id)
        if not project.file("catalog.json").exists():
            raise HTTPException(404, "Предложения ещё не готовы.")
        catalog = project.read_json("catalog.json")
        decisions = {}
        if project.file("approval.yaml").exists():
            decisions = yaml.safe_load(project.file("approval.yaml").read_text(encoding="utf-8"))["capabilities"]
        capabilities = []
        for item in catalog["capabilities"]:
            decision = decisions.get(item["id"], {})
            capabilities.append({
                "id": item["id"], "title": item["title"], "kind": item["kind"], "effect": item["effect"],
                "value": item.get("value", ""), "behavior": item["behavior"],
                "requests": [f"{binding['method']} {binding['path']}" for binding in item["bindings"]],
                "uncertainty": item.get("uncertainty", []),
                "approved": bool(decision.get("approved", False)),
                # A change of data asks the user by default; the developer may relax it.
                "confirmation": decision.get("confirmation", "none" if item["effect"] == "read" else "required"),
            })
        return {"capabilities": capabilities, "coverage_notes": catalog.get("coverage_notes", []),
                "identity": catalog.get("app", {}).get("identity")}

    @app.put("/api/projects/{project_id}/approval")
    def put_approval(project_id: str, decisions: Decisions):
        project = find(project_id)
        if project.state["stages"]["propose"]["status"] != "done":
            raise HTTPException(400, "Сначала получите предложения.")
        with demo_lock:
            if any(record["status"] == "running" for record in project.state["stages"].values()):
                raise HTTPException(400, "Дождитесь окончания текущего этапа.")
            started = now()
            document = guarded(lambda: save_approval(project, decisions.capabilities))
            runner.stop_demo(project)
            project.reset_after("approve")
            project.update("approve", status="done", error=None, started=started, finished=now())
        return {"approved": sum(item["approved"] for item in document["capabilities"].values())}

    @app.get("/api/projects/{project_id}/package")
    def get_package(project_id: str):
        project = find(project_id)
        if not project.file("package.approved.json").exists():
            raise HTTPException(404, "Инструменты ещё не сгенерированы.")
        package = project.read_json("package.approved.json")
        return {
            "tools": [{
                "name": operation["capability_id"], "title": operation["title"],
                "confirmation": operation.get("confirmation", "required"),
                "inputs": operation["inputSchema"],
                "requests": [f"{step['method']} {step['path']}" for step in operation["steps"]],
            } for operation in package["operations"]],
            "config": project.file("pnp.yaml").read_text(encoding="utf-8"),
        }

    @app.get("/api/projects/{project_id}/publication")
    def publication(project_id: str):
        return publication_preview(find(project_id))

    @app.post("/api/projects/{project_id}/publication")
    def start_publication(project_id: str, request: PublicationRequest):
        project = find(project_id)
        with demo_lock:
            if any(stage["status"] == "running" for stage in project.state["stages"].values()):
                raise HTTPException(409, "Дождитесь окончания текущего этапа.")
            project.update("publish", status="running", started=now(), finished=None, error=None)
        try:
            pull = publish_integration(project, request.api_url)
        except ProjectError as error:
            project.update("publish", status="failed", finished=now(), error=str(error))
            raise HTTPException(400, str(error)) from None
        except Exception:
            project.update("publish", status="failed", finished=now(), error="Ошибка подготовки публикации.")
            raise
        project.update("publish", status="done", finished=now())
        return {"pull_request": pull, "runtime_registration": project.state["runtime_registration"]}

    @app.get("/api/projects/{project_id}/files/{name}")
    def download(project_id: str, name: str):
        project = find(project_id)
        if name not in {"survey.json", "catalog.json", "approval.yaml", "package.approved.json", "pnp.yaml",
                        "assistant.patch", "assistant.patch.json", "evals.yaml", "eval-report.json"} or not project.file(name).exists():
            raise HTTPException(404, "Файла нет.")
        return FileResponse(project.file(name), filename=name)

    return app


def main() -> int:
    import uvicorn

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--workspace", type=Path, default=Path(os.environ.get("PNP_PANEL_WORKSPACE", "workspace")))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8720)
    args = parser.parse_args()
    uvicorn.run(create_app(args.workspace), host=args.host, port=args.port)
    return 0
