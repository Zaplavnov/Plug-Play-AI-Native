"""A project is one application being connected: its source snapshot, stage results and logs on disk."""

import io
import json
import re
import shutil
import subprocess
import threading
import unicodedata
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

# The workflow in the order the developer goes through it.
STAGES = ("source", "survey", "propose", "approve", "generate", "patch", "launch", "evaluate", "publish")
MAX_ARCHIVE_BYTES = 200 * 1024 * 1024
GIT_URL = re.compile(r"^https://[A-Za-z0-9.-]+(:\d+)?/[A-Za-z0-9._~/-]+$")
DOC_NAME = re.compile(r'[^\\/:*?"<>|\x00-\x1f\x7f]+\.md', re.IGNORECASE)
WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"{port}{digit}" for port in ("COM", "LPT")
                    for digit in "123456789¹²³")}
MAX_DOCUMENTS = 20
MAX_DOCUMENT_BYTES = 2 * 1024 * 1024
DESCRIPTION_PATH = "docs/description/description.md"
MAX_DESCRIPTION_CHARS = 20_000


class ProjectError(ValueError):
    """The request cannot be carried out; the message is shown to the developer."""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def duration_seconds(started: str | None, finished: str | None) -> float | None:
    if not started or not finished:
        return None
    return max(0, round((datetime.fromisoformat(finished) - datetime.fromisoformat(started)).total_seconds(), 3))


class Project:
    """Files of one project under ``root``; ``state.json`` holds what the interface shows."""

    _lock = threading.Lock()

    def __init__(self, root: Path):
        self.root = root
        self.id = root.name

    # Stage results, in the formats the stages themselves read and write.
    @property
    def repo(self) -> Path:
        return self.root / "repo"

    def file(self, name: str) -> Path:
        return self.root / name

    def log(self, stage: str) -> Path:
        return self.root / "logs" / f"{stage}.log"

    def save_materials(self, documents: list[tuple[str, bytes]], description: str | None) -> None:
        docs = self.file("docs")
        if documents or (description and description.strip()):
            docs.mkdir(exist_ok=True)
        for name, content in documents:
            (docs / (Path(name).stem + ".md")).write_bytes(content)
        if description and description.strip():
            path = self.file(DESCRIPTION_PATH)
            path.parent.mkdir(exist_ok=True)
            path.write_text("# Описание приложения\n\n" + description.strip() + "\n", encoding="utf-8")

    def read_json(self, name: str):
        return json.loads(self.file(name).read_text(encoding="utf-8"))

    @property
    def state(self) -> dict:
        state = json.loads(self.file("state.json").read_text(encoding="utf-8"))
        # Existing project directory names are stable identifiers too.
        state.setdefault("app_id", self.id)
        for stage in STAGES:  # a project created before a stage existed
            record = state["stages"].setdefault(
                stage, {"status": "pending", "error": None, "started": None, "finished": None}
            )
            record.setdefault("duration_seconds", duration_seconds(record["started"], record["finished"]))
            if "runs" not in record:
                record["runs"] = (
                    [record.copy()] if record["started"] and record["status"] in {"done", "failed"} else []
                )
        return state

    def update(self, stage: str | None = None, **fields) -> dict:
        """Change the project's state, or one stage's when ``stage`` is given."""
        with self._lock:
            state = self.state
            if stage:
                record = state["stages"][stage]
                record.update(fields)
                record["duration_seconds"] = fields.get(
                    "duration_seconds", duration_seconds(record["started"], record["finished"])
                )
                if fields.get("status") in {"done", "failed"}:
                    record["runs"].append({key: value for key, value in record.items() if key != "runs"})
            else:
                state.update(fields)
            temporary = self.file("state.json.tmp")
            temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary.replace(self.file("state.json"))
            return state

    def reset_after(self, stage: str) -> None:
        """A stage that runs again makes everything built on its result stale."""
        outputs = {
            "survey": ["survey.json", "survey.partial.json"],
            "propose": ["catalog.json"],
            "approve": ["approval.yaml", "catalog.approved.json"],
            "generate": ["package.json", "package.approved.json", "pnp.yaml"],
            "patch": ["assistant.patch"],
            "launch": ["demo/launch.json"],
            "evaluate": ["evals.yaml", "eval-report.json"],
        }
        # The patch is made from the code alone, so new proposals or tools leave it valid.
        chain = [name for name in STAGES if name != "patch"] if stage not in {"source", "patch"} else STAGES
        for later in chain[chain.index(stage) + 1:]:
            for name in outputs.get(later, []):
                self.file(name).unlink(missing_ok=True)
            self.update(later, status="pending", error=None, started=None, finished=None)


def validate_materials(documents: list[tuple[str, bytes]], description: str | None) -> list[tuple[str, bytes]]:
    if len(documents) > MAX_DOCUMENTS:
        raise ProjectError(f"Можно загрузить не больше {MAX_DOCUMENTS} Markdown-файлов.")
    safe: list[tuple[str, bytes]] = []
    seen: set[str] = set()
    total = 0
    for name, content in documents:
        if not name:
            continue
        name = unicodedata.normalize("NFC", name)
        if len(name.encode("utf-8")) > 240 or not DOC_NAME.fullmatch(name):
            raise ProjectError(f"Недопустимое имя Markdown-файла: {name}")
        if name.split(".", 1)[0].rstrip().upper() in WINDOWS_RESERVED:
            raise ProjectError(f"Недопустимое имя Markdown-файла: {name}")
        if name.casefold() in seen:
            raise ProjectError(f"Повторяется имя Markdown-файла: {name}")
        seen.add(name.casefold())
        if len(content) > MAX_DOCUMENT_BYTES:
            raise ProjectError(f"Файл {name} больше 2 МБ.")
        total += len(content)
        try:
            content = content.decode("utf-8-sig").encode("utf-8")
        except UnicodeDecodeError as error:
            raise ProjectError(f"Файл {name} должен быть в UTF-8.") from error
        safe.append((name, content))
    if total > 10 * 1024 * 1024:
        raise ProjectError("Общий размер Markdown-файлов больше 10 МБ.")
    if description and len(description) > MAX_DESCRIPTION_CHARS:
        raise ProjectError("Описание больше 20 000 символов.")
    return safe


class Projects:
    def __init__(self, workspace: Path):
        self.workspace = workspace.resolve()
        workspace.mkdir(parents=True, exist_ok=True)
        # A stage that was running when the panel stopped did not finish.
        for project in self.all():
            for stage, record in project.state["stages"].items():
                if record["status"] == "running":
                    project.update(stage, status="failed", error="Панель была перезапущена, этап не завершился.")

    def all(self) -> list[Project]:
        roots = [path for path in self.workspace.iterdir() if (path / "state.json").exists()]
        return [Project(path) for path in sorted(roots, key=lambda path: path.stat().st_mtime, reverse=True)]

    def get(self, project_id: str) -> Project:
        root = self.workspace / project_id
        if not re.fullmatch(r"[0-9a-f]{12}", project_id) or not (root / "state.json").exists():
            raise KeyError(project_id)
        return Project(root)

    def create(self, name: str, source: str) -> Project:
        root = self.workspace / uuid.uuid4().hex[:12]
        (root / "logs").mkdir(parents=True)
        stages = {stage: {"status": "pending", "error": None, "started": None, "finished": None} for stage in STAGES}
        (root / "state.json").write_text(
            json.dumps({"id": root.name, "app_id": root.name, "name": name, "source": source, "created": now(), "stages": stages},
                       ensure_ascii=False), encoding="utf-8")
        return Project(root)

    def delete(self, project: Project) -> None:
        shutil.rmtree(project.root)


def name_from_url(url: str) -> str:
    return url.rstrip("/").removesuffix(".git").rsplit("/", 1)[-1]


def check_git_url(url: str) -> str:
    url = url.strip()
    if not GIT_URL.fullmatch(url):
        raise ProjectError("Нужна ссылка на публичный репозиторий вида https://github.com/owner/name.")
    return url


def unpack_archive(data: bytes, target: Path) -> None:
    """Extract an uploaded zip of a code base and make it a Git repository, as the stages expect one."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as error:
        raise ProjectError("Файл не является zip-архивом.") from error
    members = [item for item in archive.infolist() if not item.is_dir()]
    if not members:
        raise ProjectError("Архив пуст.")
    if sum(item.file_size for item in members) > MAX_ARCHIVE_BYTES:
        raise ProjectError("Архив слишком большой: после распаковки больше 200 МБ.")
    target.mkdir(parents=True)
    base = target.resolve()
    for item in members:
        parts = Path(item.filename).parts
        if any(part in {"node_modules", ".git", "__MACOSX"} for part in parts):
            continue
        destination = (base / item.filename).resolve()
        if not destination.is_relative_to(base) or (item.external_attr >> 16) & 0o170000 == 0o120000:
            raise ProjectError(f"В архиве недопустимый путь: {item.filename}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(archive.read(item))
    # An archive of one folder is that folder's content.
    entries = list(base.iterdir())
    root = entries[0] if len(entries) == 1 and entries[0].is_dir() else base
    for command in (["init", "-q"], ["add", "-A"],
                    ["-c", "user.name=panel", "-c", "user.email=panel@localhost", "commit", "-qm", "Uploaded code"]):
        subprocess.run(["git", "-C", str(root), *command], check=True, capture_output=True)
    if root != base:
        temporary = base.with_name(base.name + ".tmp")
        root.rename(temporary)
        base.rmdir()
        temporary.rename(base)
