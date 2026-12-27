"""The launch stage without a model and without Docker: the plan check, the files it becomes, the repair loop."""

import json
from pathlib import Path

import pytest
import yaml

from test_patch import repo  # noqa: F401  (a small repository with web/ and a root package.json)
from test_stages import Script

import launch  # noqa: E402
from discover import Snapshot  # noqa: E402

PLAN = {
    "install": ["npm ci", "cd web && npm ci"], "build": [], "frontend": "web",
    "processes": [{"name": "api", "cwd": ".", "command": "node server.js"},
                  {"name": "web", "cwd": "web", "command": "npx vite --host 0.0.0.0"}],
    "env": {"PORT": "1717"}, "ui_port": 5173, "ui_path": "/", "api_port": 1717, "api_ready_path": "/api/health",
    "browser_ports": [], "notes": ["Вход: demo / demo."],
}


def plan(**changes):
    return json.dumps({**PLAN, **changes})


def test_widget_builder_exports_the_package_from_docker(tmp_path, monkeypatch):
    def build(command, **options):
        assert command[:3] == ["docker", "buildx", "build"]
        context = Path(command[-1])
        assert (context / "package-lock.json").is_file()
        assert (context / "src" / "index.ts").is_file()
        assert not (context / "node_modules").exists()
        assert "RUN npm ci" in options["input"]
        output = Path(command[command.index("--output") + 1].removeprefix("type=local,dest="))
        output.mkdir()
        (output / "pnp-ai-react.tgz").write_bytes(b"widget")

    monkeypatch.setattr(launch.subprocess, "run", build)
    target = tmp_path / "pnp-ai-react.tgz"
    launch.pack_widget(target)
    assert target.read_bytes() == b"widget"
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.parametrize("changes, message", [
    ({"frontend": "client"}, "no directory client"),
    ({"frontend": "/app"}, None),  # the root has a package.json too; a container path is understood
    ({"processes": [{"name": "api", "cwd": "server", "command": "node ."}]}, "no directory server"),
    ({"processes": PLAN["processes"][:1] * 2}, "unique"),
    ({"env": {"AI_RUNTIME_URL": "http://evil.example"}}, "AI_RUNTIME_URL"),
])
def test_plan_is_checked_against_the_repository(repo, changes, message):  # noqa: F811
    snapshot = Snapshot(repo, "HEAD")
    if message is None:
        assert launch.check_plan(snapshot, plan(**changes)).frontend == "/app"
    else:
        with pytest.raises(ValueError, match=message):
            launch.check_plan(snapshot, plan(**changes))


def test_plan_becomes_two_containers_and_the_key_stays_out_of_the_files(repo):  # noqa: F811
    files = launch.render(launch.check_plan(Snapshot(repo, "HEAD"), plan()), project="pnp-demo-x", host_port=8730,
                          model_env={"OPENAI_MODEL": "m", "OPENAI_BASE_URL": "http://host.docker.internal:18000/v1"})
    dockerfile = files["pnp/Dockerfile"].splitlines()
    # Dependencies first, then the widget into the UI's node_modules, so the lock file is not touched.
    assert dockerfile.index("RUN cd web && npm ci") < next(
        index for index, line in enumerate(dockerfile) if "/app/web/node_modules/pnp-ai-react" in line)
    assert 'ENV AI_RUNTIME_URL="http://runtime:8717"' in dockerfile
    assert "(cd /app/web && exec npx vite --host 0.0.0.0)" in files["pnp/start.sh"]
    compose = json.loads(files["compose.json"])
    assert compose["services"]["app"]["ports"] == ["127.0.0.1:8730:5173"]  # only the page, only on this machine
    assert "OPENAI_API_KEY" in compose["services"]["runtime"]["environment"]  # a name: the value comes from the environment
    assert "ports" not in compose["services"]["runtime"]


def test_ports_fixed_in_the_code_are_published_under_their_own_numbers(repo):  # noqa: F811
    fixed = launch.check_plan(Snapshot(repo, "HEAD"), plan(browser_ports=[5173, 1717]))
    assert fixed.host_port(8730) == 5173
    files = launch.render(fixed, project="x", host_port=fixed.host_port(8730), model_env={})
    assert json.loads(files["compose.json"])["services"]["app"]["ports"] == ["127.0.0.1:1717:1717", "127.0.0.1:5173:5173"]


def test_runtime_configuration_points_at_the_application_container(repo, tmp_path_factory):  # noqa: F811
    work, source = repo / "workspace" / "demo", tmp_path_factory.mktemp("config")
    (source / "pnp.yaml").write_text(yaml.safe_dump({
        "application": {"name": "Demo", "base_url": "http://127.0.0.1:8000"}, "package": "package.approved.json",
        "model": {"name": "m"}}), encoding="utf-8")
    (source / "package.approved.json").write_text("{}", encoding="utf-8")
    patch = source / "assistant.patch"
    patch.write_text("--- a/web/vite.config.js\n+++ b/web/vite.config.js\n@@ -1,3 +1,4 @@\n export default {\n+  // ai\n"
                     "   server: {\n     proxy: { '/api': 'http://127.0.0.1:1717' },\n", encoding="utf-8")
    widget = source / "widget.tgz"
    widget.write_bytes(b"archive")
    launch.prepare(Snapshot(repo, "HEAD"), patch=patch, config=source / "pnp.yaml", widget=widget, workdir=work, api_port=1717)
    config = yaml.safe_load((work / "config" / "pnp.yaml").read_text(encoding="utf-8"))
    assert config["application"]["base_url"] == "http://app:1717" and config["server"]["host"] == "0.0.0.0"
    assert (work / "config" / config["package"]).exists()
    assert "// ai" in (work / "app" / "web" / "vite.config.js").read_text(encoding="utf-8")  # the patch is applied
    assert (work / "pnp" / "pnp-ai-react.tgz").exists() and not (work / "app" / "pnp").exists()


def test_supervisor_gives_the_logs_to_the_model_and_tries_again(repo, tmp_path, monkeypatch):  # noqa: F811
    outcomes = iter([("build", "npm error Missing script: build"), None])
    monkeypatch.setattr(launch, "prepare", lambda *args, **kwargs: None)
    monkeypatch.setattr(launch, "compose", lambda *args, **kwargs: None)
    monkeypatch.setattr(launch, "start", lambda *args, **kwargs: next(outcomes))
    (tmp_path / "pnp").mkdir()
    client = Script({**PLAN, "build": ["cd web && npm run build"]}, PLAN)
    patch = tmp_path / "assistant.patch"
    patch.write_text("+<AssistantWidget />", encoding="utf-8")
    result = launch.launch(client, "m", Snapshot(repo, "HEAD"), patch=patch, config=None, widget=None, workdir=tmp_path,
                           host_port=8730, model_env={}, log=lambda line: None)
    assert result["attempts"] == 2 and result["url"] == "http://127.0.0.1:8730/"
    assert result["repairs"][0]["stage"] == "build" and result["plan"]["build"] == []
    # The second request to the model carries the failed plan and the end of the logs.
    assert "Missing script: build" in client.requests[-1][-1]["content"]
    assert "<AssistantWidget />" in client.requests[0][1]["content"]  # the model plans for the patched code


def test_supervisor_gives_up_after_the_allowed_attempts(repo, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(launch, "prepare", lambda *args, **kwargs: None)
    monkeypatch.setattr(launch, "compose", lambda *args, **kwargs: None)
    monkeypatch.setattr(launch, "start", lambda *args, **kwargs: ("ready", "no answer from: page"))
    (tmp_path / "pnp").mkdir()
    with pytest.raises(ValueError, match="не запустилось за 2"):
        launch.launch(Script(PLAN, PLAN), "m", Snapshot(repo, "HEAD"), patch=repo / "package.json", config=None, widget=None,
                      workdir=tmp_path, host_port=8730, model_env={}, attempts=2, log=lambda line: None)
