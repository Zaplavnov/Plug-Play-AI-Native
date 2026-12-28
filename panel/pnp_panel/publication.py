"""Publish a reviewed integration to a dedicated GitHub branch."""
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import httpx
import yaml
from pnp_runtime.config import load_approved_package, load_config
from pnp_runtime.rag import index_documents

from .projects import STAGES, Project, ProjectError

GITHUB = re.compile(r"https://github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?/?", re.ASCII)
SDK = Path(__file__).resolve().parents[2] / "sdk"


def command(args, cwd, *, env=None, error="Не удалось подготовить интеграцию."):
    try:
        return subprocess.run(args, cwd=cwd, env=env, check=True, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=300).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        raise ProjectError(error) from None


def git(args, cwd, *, env=None, error="Не удалось выполнить операцию Git."):
    return command(["git", "-c", f"core.hooksPath={os.devnull}", *args], cwd, env=env, error=error)


def readiness(project):
    stages = project.state["stages"]
    if any(stages[name]["status"] != "done" for name in STAGES if name != "publish"):
        return "Завершите подготовку, запуск и оценку ассистента."
    try:
        report = project.read_json("eval-report.json")
        results = report["results"]
        if not results or not all(runs and all(run["passed"] is True for run in runs) for runs in results.values()):
            return "Все попытки оценки должны пройти успешно."
        if not (report.get("page") or {}).get("passed"):
            return "Проверка виджета на странице должна пройти успешно."
        if project.read_json("assistant.patch.json").get("app_id") != project.id:
            return "Сгенерируйте патч с app_id и повторите запуск и оценку."
        for name in ("pnp.yaml", "package.approved.json", "assistant.patch"):
            if not project.file(name).is_file():
                return "Отсутствуют обязательные артефакты интеграции."
    except (OSError, ValueError, KeyError, TypeError):
        return "Отсутствуют результаты оценки или данные патча."
    return None


def preview(project):
    state = project.state
    source = state["source"]
    patch = project.file("assistant.patch")
    reason = readiness(project)
    branch = None
    repository = source if GITHUB.fullmatch(source) else None
    if not repository and not source.startswith("архив "):
        reason = reason or "Публикация через Pull Request доступна для репозиториев GitHub."
    if repository and state["stages"]["source"]["status"] == "done":
        try:
            branch = git(["symbolic-ref", "--short", "HEAD"], project.repo)
        except ProjectError:
            reason = reason or "Не удалось определить целевую ветку."
    if project.file("assistant.patch.json").is_file() and patch.is_file():
        metadata = project.read_json("assistant.patch.json")
        diff = patch.read_text(encoding="utf-8")
        files = [line[4:] for line in diff.splitlines() if line.startswith("+++ ")]
        files = [name.removeprefix("b/") for name in files]
        if repository:
            directories = {metadata["frontend"], *(item["directory"] for item in metadata["dependencies"])}
            files.extend((Path(directory) / manifest).as_posix()
                         for directory in sorted(directories) for manifest in ("package.json", "package-lock.json"))
            files.extend([(Path(metadata["frontend"]) / "vendor").as_posix() + "/",
                          f"PNP-ASSISTANT-{project.id}.md"])
    else:
        files = []
    return {"repository": repository, "branch": branch, "files": files, "reason": reason,
            "pull_request": state.get("pull_request"), "runtime_registration": state.get("runtime_registration")}


class GitHub:
    def __init__(self, token, owner, repo):
        self.token = token
        self.owner = owner
        self.repo = repo

    def request(self, method, path="", **kwargs):
        try:
            response = httpx.request(method, f"https://api.github.com/repos/{self.owner}/{self.repo}{path}",
                                     headers={"Authorization": f"Bearer {self.token}",
                                              "Accept": "application/vnd.github+json"},
                                     timeout=30, **kwargs)
        except httpx.HTTPError:
            raise ProjectError("GitHub недоступен. Повторите публикацию.") from None
        if response.status_code in {401, 403, 404}:
            raise ProjectError("Проверьте доступ серверного токена GitHub к репозиторию и права записи.")
        if response.is_error:
            raise ProjectError(f"GitHub отклонил запрос (HTTP {response.status_code}).")
        return response.json()

    def existing(self, branch):
        pulls = self.request("GET", "/pulls", params={"head": f"{self.owner}:{branch}", "state": "all"})
        return pulls[0] if pulls else None

    def git_environment(self):
        env = clean_env()
        auth = base64.b64encode(f"x-access-token:{self.token}".encode()).decode()
        env.update({
            "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_COUNT": "3",
            "GIT_CONFIG_KEY_0": "http.https://github.com/.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: Basic {auth}",
            "GIT_CONFIG_KEY_1": "http.followRedirects", "GIT_CONFIG_VALUE_1": "false",
            "GIT_CONFIG_KEY_2": "credential.helper", "GIT_CONFIG_VALUE_2": "",
        })
        return env


def clean_env():
    # Build and dependency resolution run independently of platform credentials.
    return {name: value for name, value in os.environ.items() if name.upper() in {
        "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "HOME",
        "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "LANG",
    }}


def npm_dependencies(checkout, metadata, temporary):
    npm = shutil.which("npm")
    if not npm:
        raise ProjectError("Для сборки SDK на сервере панели требуется npm.")
    env = clean_env()
    command([npm, "run", "build"], SDK, env=env, error="Не удалось собрать SDK. Установите его зависимости.")
    packed = command([npm, "pack", "--json", "--ignore-scripts", "--pack-destination", str(temporary)], SDK, env=env)
    archive = temporary / json.loads(packed)[0]["filename"]

    def directory(value):
        path = (checkout / value).resolve()
        if not path.is_relative_to(checkout) or not (path / "package.json").is_file():
            raise ProjectError("Патч указывает недопустимый каталог npm.")
        return path

    frontend = directory(metadata["frontend"])
    vendor = frontend / "vendor"
    if not vendor.resolve().is_relative_to(checkout):
        raise ProjectError("Каталог SDK находится за пределами репозитория.")
    vendor.mkdir(exist_ok=True)
    vendored = vendor / archive.name
    if vendored.exists() or vendored.is_symlink():
        raise ProjectError("Архив SDK уже существует в целевой ветке.")
    shutil.copyfile(archive, vendored)
    dependencies = {frontend: [f"./vendor/{archive.name}"]}
    for item in metadata["dependencies"]:
        if not re.fullmatch(r"(?:@[a-z0-9._-]+/)?[a-z0-9._-]+", item["name"]):
            raise ProjectError("Патч содержит недопустимое имя npm пакета.")
        dependencies.setdefault(directory(item["directory"]), []).append(item["name"])
    for path, names in dependencies.items():
        command([npm, "install", "--package-lock-only", "--ignore-scripts", "--no-audit", "--no-fund",
                 "--save-prod", "--", *names], path, env=env, error="Не удалось обновить зависимости приложения.")
    git(["add", "--force", "--", vendored.relative_to(checkout).as_posix()], checkout)


def release(project, revision, api_url):
    path = project.file(f"releases/{revision}")
    path.mkdir(parents=True, exist_ok=True)
    config = yaml.safe_load(project.file("pnp.yaml").read_text(encoding="utf-8"))
    config["application"]["base_url"] = api_url
    config["package"] = "package.approved.json"
    config["audit"] = {"path": "../../audit.jsonl"}
    config["trace"] = {"path": "../../trace.jsonl"}
    config.pop("rag", None)
    config["allow_unapproved"] = False
    shutil.copyfile(project.file("package.approved.json"), path / "package.approved.json")
    config_path = path / "pnp.yaml"
    config_path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
    load_approved_package(load_config(config_path, prefer_file_model=True))
    docs = project.file("demo/config/materials/docs")
    if not docs.is_dir():
        docs = project.file("docs")
    if not docs.is_dir():
        docs = path / "docs"
        docs.mkdir(exist_ok=True)
        application = config["application"]
        (docs / "application.md").write_text(
            f"# Описание приложения\n\n{application['name']}\n\n{application.get('description', '')}\n",
            encoding="utf-8")
    try:
        count = index_documents(project.root.parent / "runtime.sqlite3", f"{project.id}:{revision}",
                                docs, "text-embedding-3-small")
        if not count:
            raise ValueError("Empty documentation index")
    except Exception:
        raise ProjectError("Не удалось создать индекс документации. Проверьте настройки эмбеддингов.") from None


def publish(project: Project, api_url: str):
    reason = readiness(project)
    if reason:
        raise ProjectError(reason)
    api_url = api_url.strip().rstrip("/")
    try:
        url = urlsplit(api_url)
        valid = url.scheme in {"https", "http"} and url.hostname and not (
            url.username or url.password or url.query or url.fragment or re.search(r"\s", api_url))
        url.port  # validate the port
    except ValueError:
        valid = False
    if not valid:
        raise ProjectError("Укажите HTTP(S) адрес API приложения без учётных данных.")
    state = project.state
    source = state["source"]
    matched = GITHUB.fullmatch(source)
    if not matched and not source.startswith("архив "):
        raise ProjectError("Создание Pull Request доступно для репозиториев GitHub. Скачайте патч.")
    base = git(["symbolic-ref", "--short", "HEAD"], project.repo) if matched else None
    digest = hashlib.sha256()
    for name in ("assistant.patch", "assistant.patch.json", "pnp.yaml", "package.approved.json"):
        digest.update(hashlib.sha256(project.file(name).read_bytes()).digest())
    digest.update(json.dumps([api_url, source, base]).encode())
    revision = digest.hexdigest()
    branch = f"pnp/integrate-agent-{project.id}-{revision[:16]}"
    if base == branch:
        raise ProjectError("Ветка публикации совпадает с целевой веткой.")
    previous = state.get("runtime_registration") or {}
    if previous.get("revision") == revision:
        return state.get("pull_request")

    client = None
    if matched:
        token = os.environ.get("PNP_GITHUB_TOKEN")
        if not token:
            raise ProjectError("Задайте PNP_GITHUB_TOKEN на сервере панели.")
        client = GitHub(token, *matched.groups())
        permissions = client.request("GET").get("permissions", {})
        if not permissions.get("push"):
            raise ProjectError("Токен GitHub не имеет права записи в репозиторий.")

    found = client.existing(branch) if client else None
    release(project, revision, api_url)
    if client and found is None:
        with TemporaryDirectory(prefix="pnp-publish-") as name:
            temporary = Path(name).resolve()
            checkout = temporary / "repo"
            env = client.git_environment()
            remote = f"https://github.com/{client.owner}/{client.repo}.git"
            git(["clone", "--depth=1", "--no-tags", "--branch", base, "--", remote, str(checkout)], temporary,
                env=env, error="Не удалось получить целевую ветку GitHub.")
            git(["switch", "-c", branch], checkout)
            git(["apply", "--check", "--index", str(project.file("assistant.patch").resolve())], checkout,
                error="Патч конфликтует с целевой веткой. Обновите снимок исходного кода и повторите проверку.")
            git(["apply", "--index", str(project.file("assistant.patch").resolve())], checkout)
            metadata = project.read_json("assistant.patch.json")
            npm_dependencies(checkout, metadata, temporary)
            guide = checkout / f"PNP-ASSISTANT-{project.id}.md"
            if guide.exists() or guide.is_symlink():
                raise ProjectError("Файл инструкции уже существует в целевой ветке.")
            prefix = metadata.get("proxy_prefix", "/ai")
            guide.write_text("# Plug and Play AI Native\n\n"
                             f"Application ID: `{project.id}`.\n\n"
                             "Set `AI_RUNTIME_URL` on the application server to the platform runtime address. "
                             f"Forward `{prefix}/*` to the runtime with `{prefix}` stripped and buffering disabled. "
                             f"Set `X-PNP-App-ID` to `{project.id}` in the production proxy. "
                             "Forward `X-PNP-Session-ID`, `Cookie` and `Authorization`.\n\n"
                             "Install dependencies with the application's npm command and deploy as usual.\n",
                             encoding="utf-8")
            git(["add", "--all", "--", "."], checkout)
            git(["-c", "user.name=PnP Integration", "-c", "user.email=pnp@localhost",
                 "commit", "-m", "Connect PnP assistant"], checkout)
            try:
                git(["push", "origin", f"HEAD:refs/heads/{branch}"], checkout, env=env)
            except ProjectError:
                # A previous request may have pushed before the API replied.
                git(["fetch", "--depth=1", "origin", f"refs/heads/{branch}"], checkout, env=env,
                    error="Не удалось отправить ветку. Проверьте права записи в GitHub.")
                if git(["rev-parse", "HEAD^{tree}"], checkout) != git(["rev-parse", "FETCH_HEAD^{tree}"], checkout):
                    raise ProjectError("Ветка публикации уже существует с другим содержимым.")
        found = client.existing(branch)
        if found is None:
            found = client.request("POST", "/pulls", json={
                "head": branch, "base": base, "title": "Connect the PnP assistant",
                "body": f"Connects the widget and runtime proxy for application {project.id}.",
            })
    pull = None if found is None else {"number": found["number"], "url": found["html_url"],
                                      "status": found["state"], "branch": branch, "base": base}
    project.update(runtime_registration={"revision": revision, "api_url": api_url, "status": "ready"},
                   pull_request=pull)
    return pull
