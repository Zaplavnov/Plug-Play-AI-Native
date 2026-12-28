"""Runs the workflow stages for a project: one background job at a time per project, output kept as a log."""

import json
import os
import signal
import subprocess
import sys
import threading
from time import monotonic
from collections.abc import Callable
from pathlib import Path

import yaml
from pnp_runtime.approve import Approval, ApprovalError, approved_catalog, approved_package, draft_approval
from pnp_runtime.package import Package

from .demo_access import DemoAccessError, close_public_demo
from .projects import Project, ProjectError, now

REPOSITORY = Path(__file__).resolve().parents[2]
INTEGRATION = REPOSITORY / "integration"
# The stages run in the integration project's own environment, not in the panel's.
# Git must fail on a private repository instead of waiting for a password nobody can type.
STAGE_ENVIRONMENT = {
    name: value for name, value in os.environ.items()
    if name.upper() not in {"VIRTUAL_ENV", "PNP_GITHUB_TOKEN"}
} | {"GIT_TERMINAL_PROMPT": "0", "PYTHONUTF8": "1"}


def stage_script(name: str, *arguments: str) -> list[str]:
    """Command line of a workflow stage; the stages are scripts of the integration project."""
    return ["uv", "run", "--project", str(INTEGRATION), "python", str(INTEGRATION / f"{name}.py"), *arguments]


def commands(project: Project, stage: str, *, git_url: str | None = None, model: str, trials: int = 1) -> list[list[str]]:
    repo, out = str(project.repo), lambda name: str(project.file(name))  # noqa: E731
    if stage == "source":
        # No submodules, no local protocols: the URL comes from a web form.
        return [["git", "-c", "protocol.file.allow=never", "clone", "--depth", "1", "--no-recurse-submodules",
                 "--", git_url, repo]]
    if stage == "survey":
        return [stage_script("survey", repo, "--model", model, "--output", out("survey.json"))]
    if stage == "propose":
        return [stage_script("propose", out("survey.json"), "--model", model, "--output", out("catalog.json"))]
    if stage == "generate":
        return [stage_script("generate", out("catalog.approved.json"), "--model", model, "--output", out("package.json"),
                             "--config-output", out("pnp.yaml"), "--base-url", "http://127.0.0.1:8000")]
    if stage == "patch":
        return [stage_script("patch", repo, "--model", model, "--output", out("assistant.patch"), "--app-id", project.id)]
    demo = ["--workdir", out("demo")]
    if stage == "launch":
        docs = ["--docs", str(project.file("docs"))] if project.file("docs").is_dir() else []
        return [stage_script("launch", repo, "--patch", out("assistant.patch"), "--config", out("pnp.yaml"),
                             "--model", model, "--app-id", project.id, *demo, *docs)]
    if stage == "stop":
        return [stage_script("launch", "--down", "--app-id", project.id, *demo)]
    if stage == "evaluate":
        # Against the running demo: the tasks are rehearsed on it, then given to the assistant.
        launched = project.read_json("demo/launch.json")
        api = ["--base-url", launched["api_url"]]
        page = ["--assistant-url", launched["assistant_url"]] if launched.get("assistant_url") else []
        return [stage_script("tasks", out("survey.json"), out("catalog.approved.json"), "--model", model, *api,
                             "--output", out("evals.yaml")),
                ["uv", "run", "--project", str(REPOSITORY / "runtime"), "pnp-eval", out("pnp.yaml"), out("evals.yaml"),
                 *api, *page, "--trials", str(trials), "--output", out("eval-report.json")],
                # A task is written by a model too: each failure is attributed to the task, the assistant or the application.
                stage_script("review", out("evals.yaml"), out("eval-report.json"), out("catalog.approved.json"),
                             out("survey.json"), "--model", model, "--output", out("eval-review.json"))]
    raise ProjectError(f"Этап {stage} не запускается командой.")


def save_approval(project: Project, decisions: dict[str, dict]) -> dict:
    """The developer's decisions over the catalog, kept as approval.yaml: the file the generator trusts."""
    catalog = project.read_json("catalog.json")
    document = draft_approval(catalog)
    unknown = set(decisions) - set(document["capabilities"])
    if unknown:
        raise ProjectError(f"В каталоге нет возможностей: {', '.join(sorted(unknown))}")
    for capability, decision in decisions.items():
        entry = document["capabilities"][capability]
        entry["approved"] = bool(decision.get("approved"))
        confirmation = decision.get("confirmation", entry["confirmation"])
        if confirmation not in {"none", "required"}:
            raise ProjectError(f"{capability}: подтверждение должно быть none или required.")
        entry["confirmation"] = confirmation
    try:
        approval = Approval.model_validate(document)
        approved = approved_catalog(catalog, approval)
    except (ApprovalError, ValueError) as error:
        raise ProjectError(str(error)) from error
    project.file("approval.yaml").write_text(
        yaml.safe_dump(document, allow_unicode=True, sort_keys=False, width=100), encoding="utf-8")
    project.file("catalog.approved.json").write_text(
        json.dumps(approved, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return document


def apply_approval_to_package(project: Project) -> None:
    """After generation: the approved policy goes into the package the runtime loads."""
    approval = Approval.model_validate(yaml.safe_load(project.file("approval.yaml").read_text(encoding="utf-8")))
    package = approved_package(
        Package.model_validate_json(project.file("package.json").read_bytes()),
        project.read_json("catalog.json"), approval,
    )
    project.file("package.approved.json").write_text(
        package.model_dump_json(by_alias=True, indent=2) + "\n", encoding="utf-8")


class Runner:
    """Starts stage jobs in threads. ``build`` maps a stage to command lines, so tests can replace them."""

    def __init__(self, build: Callable[..., list[list[str]]] = commands, model: str | None = None):
        self.build = build
        self.model = model or os.environ.get("OPENAI_MODEL")
        self.threads: dict[str, threading.Thread] = {}
        self.processes: dict[str, subprocess.Popen] = {}
        self.cancelled: set[str] = set()

    def start(self, project: Project, stage: str, **options) -> None:
        state = project.state["stages"]
        if any(record["status"] == "running" for record in state.values()):
            raise ProjectError("Дождитесь окончания текущего этапа.")
        if stage != "source" and not self.model:
            raise ProjectError("Не задана модель: запустите панель с переменной OPENAI_MODEL.")
        lines = self.build(project, stage, model=self.model, **options)
        if stage not in {"launch", "evaluate"}:
            self.stop_demo(project)  # the demo was built from results that are about to change
        elif stage == "launch":
            self.unpublish_demo(project)
        project.reset_after(stage)
        if stage == "evaluate":
            project.file("eval-report.json").unlink(missing_ok=True)
            project.file("eval-review.json").unlink(missing_ok=True)
        started = monotonic()
        project.update(stage, status="running", error=None, started=now(), finished=None)
        thread = threading.Thread(target=self._run, args=(project, stage, lines, started), daemon=True)
        self.threads[project.id] = thread
        thread.start()

    def _run(self, project: Project, stage: str, lines: list[list[str]], started: float) -> None:
        error = None
        try:
            with project.log(stage).open("w", encoding="utf-8") as log:
                for line in lines:
                    # Its own process group, so that stopping a stage also stops what the stage started.
                    process = subprocess.Popen(line, stdout=log, stderr=subprocess.STDOUT, cwd=project.root,
                                               env=STAGE_ENVIRONMENT, start_new_session=True)
                    self.processes[project.id] = process
                    code = process.wait()
                    if project.id in self.cancelled:
                        error = "Этап остановлен."
                        break
                    # pnp-eval exits with 1 when the assistant failed a task: that is a result, not a broken stage.
                    if code and not (stage == "evaluate" and project.file("eval-report.json").exists()):
                        error = explain(stage, last_line(project.log(stage)) or f"Команда завершилась с кодом {code}.")
                        break
            if not error and stage == "generate":
                apply_approval_to_package(project)
        except Exception as failure:  # the job must always leave a final status behind
            error = f"{type(failure).__name__}: {failure}"
            print(f"stage {stage} of {project.id} failed: {error}", file=sys.stderr)
        self.processes.pop(project.id, None)
        self.cancelled.discard(project.id)
        project.update(stage, status="failed" if error else "done", error=error, finished=now(),
                       duration_seconds=round(monotonic() - started, 3))

    def cancel(self, project: Project) -> None:
        """Stop the stage that is running for the project."""
        process = self.processes.get(project.id)
        if process is None or process.poll() is not None:
            raise ProjectError("Сейчас ничего не выполняется.")
        self.cancelled.add(project.id)
        if os.name == "nt":
            process.terminate()
        else:
            os.killpg(process.pid, signal.SIGTERM)

    def stop_demo(self, project: Project) -> None:
        """Stop the containers of the project's demo, if it has one."""
        self.unpublish_demo(project)
        if not project.file("demo/compose.json").exists():
            return
        with project.log("stop").open("w", encoding="utf-8") as log:
            for line in self.build(project, "stop", model=self.model):
                subprocess.run(line, stdout=log, stderr=subprocess.STDOUT, cwd=project.root, env=STAGE_ENVIRONMENT)
        project.file("demo/launch.json").unlink(missing_ok=True)

    def unpublish_demo(self, project: Project) -> None:
        if project.file("demo/launch.json").exists():
            try:
                close_public_demo(project.id)
            except DemoAccessError as error:
                print(f"Не удалось закрыть внешний адрес демо {project.id}: {error}", file=sys.stderr)

    def wait(self, project: Project, timeout: float = 30) -> None:
        thread = self.threads.get(project.id)
        if thread:
            thread.join(timeout)


def explain(stage: str, error: str) -> str:
    """Say what the developer can do about a failure, where the cause is a known one."""
    if stage == "source":
        return ("Не удалось получить код: проверьте ссылку и что репозиторий открыт для чтения без входа. "
                "Удалите это приложение и подключите его заново.")
    if stage == "evaluate" and ("HTTP 401" in error or "HTTP 403" in error):
        return ("Приложение требует входа, а оценка из панели пока работает только без него: "
                f"добавьте вход в evals.yaml и запустите pnp-eval вручную. ({error})")
    if any(sign in error for sign in ("Connection error", "APIConnectionError", "401", "invalid_api_key")):
        return f"Модель недоступна: проверьте OPENAI_BASE_URL и OPENAI_API_KEY, с которыми запущена панель. ({error})"
    return error


def last_line(path: Path) -> str:
    # A stage ends its log with what it spent on the model; the reason of a failure is the line before.
    lines = [line.strip() for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
             if line.strip() and not line.startswith("Расход модели:")]
    for line in reversed(lines):
        if line.startswith("Ошибка:"):
            return line[:500]
    return lines[-1][:500] if lines else ""
