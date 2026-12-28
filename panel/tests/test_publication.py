import json
import subprocess
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from pnp_panel import publication
from pnp_panel.projects import Projects, STAGES
from pnp_panel.server import create_app


@pytest.fixture
def project(tmp_path):
    project = Projects(tmp_path).create("Example", "https://github.com/example/app")
    project.repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(project.repo)], check=True)
    for stage in STAGES[:-1]:
        project.update(stage, status="done")
    for name, data in {
        "eval-report.json": {"results": {"test": [{"passed": True}]}, "page": {"passed": True}},
        "assistant.patch.json": {"app_id": project.id, "frontend": ".", "dependencies": []},
    }.items():
        project.file(name).write_text(json.dumps(data), encoding="utf-8")
    for name in ("pnp.yaml", "package.approved.json", "assistant.patch"):
        project.file(name).write_text("fixture", encoding="utf-8")
    return project


def test_publication_requires_passing_results(project):
    project.update("evaluate", status="pending")
    response = TestClient(create_app(project.root.parent)).post(
        f"/api/projects/{project.id}/publication", json={"api_url": "https://app.example.test"})
    assert response.status_code == 400
    assert "оценку" in response.json()["detail"]


@pytest.mark.parametrize("failure", [None, "permissions", "conflict"])
def test_publication_github_and_retry(project, monkeypatch, failure):
    monkeypatch.setenv("PNP_GITHUB_TOKEN", "test-only")
    operations = []
    git_commands = []
    pull = {"number": 8, "html_url": "https://github.com/example/app/pull/8", "state": "open"}

    def request(method, url, **kwargs):
        assert kwargs["headers"]["Authorization"] == "Bearer test-only"
        operations.append((method, url, kwargs))
        if url.endswith("/pulls"):
            return httpx.Response(200, json=[] if method == "GET" else pull)
        return httpx.Response(200, json={"permissions": {"push": failure != "permissions"}})

    def git(args, cwd, **kwargs):
        git_commands.append(args)
        if args[0] == "symbolic-ref":
            return "main"
        if args[0] == "clone":
            Path(args[-1]).mkdir()
        if args[:2] == ["apply", "--check"] and failure == "conflict":
            raise publication.ProjectError(kwargs["error"])

    monkeypatch.setattr(publication.httpx, "request", request)
    monkeypatch.setattr(publication, "git", git)
    monkeypatch.setattr(publication, "release", lambda *args: None)
    monkeypatch.setattr(publication, "npm_dependencies", lambda *args: None)
    endpoint = f"/api/projects/{project.id}/publication"
    with TestClient(create_app(project.root.parent)) as client:
        response = client.post(endpoint, json={"api_url": "https://app.example.test"})
    posts = [(url, kwargs) for method, url, kwargs in operations if method == "POST"]
    if failure:
        assert response.status_code == 400
        assert ("права записи" if failure == "permissions" else "конфликтует") in response.json()["detail"]
        assert not posts
        assert not any(args[0] == "push" for args in git_commands)
    else:
        assert response.status_code == 200
        assert len(posts) == 1 and posts[0][1]["json"]["base"] == "main"
        branch = posts[0][1]["json"]["head"]
        assert branch.startswith(f"pnp/integrate-agent-{project.id}-")
        assert ["push", "origin", f"HEAD:refs/heads/{branch}"] in git_commands
        with TestClient(create_app(project.root.parent)) as restarted:
            retry = restarted.post(endpoint, json={"api_url": "https://app.example.test"})
        assert retry.json() == response.json()
        assert sum(method == "POST" for method, *_ in operations) == 1


def test_release_keeps_agent_artifacts_on_platform(project, monkeypatch):
    fixture = Path(__file__).resolve().parents[2] / "integration" / "tasktracker-integration.json"
    package = json.loads(fixture.read_text(encoding="utf-8"))
    for operation in package["operations"]:
        operation["review_required"] = False
    project.file("package.approved.json").write_text(json.dumps(package), encoding="utf-8")
    project.file("pnp.yaml").write_text(
        "application: {name: Demo, base_url: 'http://localhost:8000'}\n"
        "package: package.approved.json\nmodel: {name: demo}\n", encoding="utf-8")
    calls = []

    def index(storage, app_id, docs, model):
        calls.append((storage, app_id, docs, model))
        assert "Demo" in (docs / "application.md").read_text(encoding="utf-8")
        return 1

    monkeypatch.setattr(publication, "index_documents", index)
    revision = "a" * 64
    publication.release(project, revision, "https://app.example.test")
    root = project.file(f"releases/{revision}")
    config = publication.load_config(root / "pnp.yaml", prefer_file_model=True)
    assert config.application.base_url == "https://app.example.test"
    assert config.model.name == "demo"
    assert config.package == root / "package.approved.json"
    assert calls == [(project.root.parent / "runtime.sqlite3", f"{project.id}:{revision}",
                      root / "docs", "text-embedding-3-small")]
    assert not list(project.repo.glob("*.yaml"))
