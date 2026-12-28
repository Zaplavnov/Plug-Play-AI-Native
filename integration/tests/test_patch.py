"""The patch stage with a scripted model: the plan is checked against the files, no network."""

import json
import subprocess

import pytest

from test_stages import Script  # puts the stage modules on the path

from discover import Snapshot  # noqa: E402
from patch import Plan, apply_plan, plan_patch, proxy_prefix, unified  # noqa: E402

APP = """import { Toaster } from 'sonner';

export default function App() {
  return (
    <main>
      <Toaster />
    </main>
  );
}
"""
VITE = """export default {
  server: {
    proxy: { '/api': 'http://127.0.0.1:1717' },
  },
};
"""


@pytest.fixture
def repo(tmp_path):
    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / "web" / "src").mkdir(parents=True)
    (tmp_path / "web" / "src" / "App.jsx").write_text(APP, encoding="utf-8")
    (tmp_path / "web" / "vite.config.js").write_text(VITE, encoding="utf-8")
    (tmp_path / "web" / "package.json").write_text(json.dumps({"dependencies": {"react": "^19"}}), encoding="utf-8")
    (tmp_path / "package.json").write_text(json.dumps({"dependencies": {"express": "^5"}}), encoding="utf-8")
    git("add", ".")
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "init")
    return tmp_path


IMPORT = {"path": "web/src/App.jsx", "find": "import { Toaster } from 'sonner';\n",
          "replace": "import { Toaster } from 'sonner';\nimport { AssistantWidget } from 'pnp-ai-react';\n",
          "why": "Импорт виджета."}
WIDGET = {"path": "web/src/App.jsx", "find": "      <Toaster />\n",
          "replace": "      <Toaster />\n      <AssistantWidget endpoint=\"/ai/agent\" />\n", "why": "Виджет."}
PROXY = {"path": "web/vite.config.js", "find": "    proxy: { '/api': 'http://127.0.0.1:1717' },\n",
         "replace": "    proxy: {\n      '/api': 'http://127.0.0.1:1717',\n"
                    "      '/ai': { target: process.env.AI_RUNTIME_URL || 'http://127.0.0.1:8717',"
                    " rewrite: (path) => path.replace(/^\\/ai/, '') },\n    },\n",
         "why": "Прокси."}


def plan(*edits, frontend="web"):
    return {"frontend": frontend, "edits": list(edits), "dependencies": [], "notes": []}


def test_checked_plan_becomes_a_patch_that_git_applies(repo):
    wrong_place = {**WIDGET, "find": "<Toaster>"}  # not in the file
    client = Script(("read", {"path": "web/src/App.jsx", "start": 1, "end": 9}),
                    plan(IMPORT, wrong_place, PROXY), plan(IMPORT, WIDGET, PROXY))
    result, changed = plan_patch(client, "m", Snapshot(repo, "HEAD"))
    assert "`find` occurs 0 times in web/src/App.jsx" in client.requests[2][-1]["content"]
    assert sorted(changed) == ["web/src/App.jsx", "web/vite.config.js"]

    patch = repo.parent / "assistant.patch"
    patch.write_text(unified(changed), encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "apply", str(patch)], check=True)
    app = (repo / "web" / "src" / "App.jsx").read_text(encoding="utf-8")
    assert "import { AssistantWidget } from 'pnp-ai-react';" in app and '<AssistantWidget endpoint="/ai/agent" />' in app
    assert "AI_RUNTIME_URL" in (repo / "web" / "vite.config.js").read_text(encoding="utf-8")


def test_generated_widget_gets_project_id_without_changing_proxy_route(repo):
    proxy = {**PROXY, "replace": PROXY["replace"].replace(
        " rewrite:", " headers: {'X-PNP-App-ID': 'abcd1234abcd'}, rewrite:")}
    client = Script(plan(IMPORT, WIDGET, proxy))
    _, changed = plan_patch(client, "m", Snapshot(repo, "HEAD"), app_id="abcd1234abcd")
    assert '<AssistantWidget appId="abcd1234abcd" endpoint="/ai/agent"' in changed["web/src/App.jsx"][1]
    assert "headers: {'X-PNP-App-ID': 'abcd1234abcd'}, rewrite: (path)" in changed["web/vite.config.js"][1]


@pytest.mark.parametrize("broken, message", [
    (plan(IMPORT, WIDGET), "the proxy is not added"),
    (plan(IMPORT, PROXY), "the widget is not added"),
    (plan(IMPORT, WIDGET, PROXY, frontend="."), "does not depend on react"),
    (plan(IMPORT, WIDGET, PROXY, {"path": "web/package.json", "find": "react", "replace": "react2", "why": "x"}),
     "do not edit web/package.json"),
    (plan(IMPORT, WIDGET, {**PROXY, "replace": PROXY["replace"] + "// hand-written proxy\n" * 40}), "adds more than 40 lines"),
    (plan(PROXY, {"path": "web/src/App.jsx", "find": APP, "why": "x", "replace":
          "import { AssistantWidget } from 'pnp-ai-react';\nexport default () => <AssistantWidget endpoint=\"/ai/agent\" />;\n"}),
     "removes or rewrites"),
])
def test_plans_that_do_more_or_less_than_connecting_are_rejected(repo, broken, message):
    with pytest.raises(ValueError, match=message):
        apply_plan(Snapshot(repo, "HEAD"), Plan.model_validate(broken))


def test_the_assistant_moves_under_the_path_of_a_scoped_session_cookie():
    """A cookie set with path "/api" does not reach /ai: the endpoint and the proxy go under /api."""
    assert proxy_prefix('<AssistantWidget endpoint="/ai/agent" />') == "/ai"
    assert proxy_prefix("<AssistantWidget endpoint='/api/pnp-ai/agent' onDataChanged={reload} />") == "/api/pnp-ai"
    assert proxy_prefix('<AssistantWidget endpoint="/elsewhere" />') is None


def test_a_file_the_framework_reads_by_convention_can_be_created(repo):
    """Found on a Create React App frontend: its dev-server proxy lives in src/setupProxy.js, which the app did not have."""
    proxy = {"path": "web/src/setupProxy.js", "why": "прокси dev-сервера", "content":
             "const { createProxyMiddleware } = require('http-proxy-middleware');\n"
             "module.exports = (app) => app.use('/ai', createProxyMiddleware({\n"
             "  target: process.env.AI_RUNTIME_URL || 'http://127.0.0.1:8717', pathRewrite: { '^/ai': '' } }));"}
    client = Script({**plan(IMPORT, WIDGET), "files": [{**proxy, "path": "web/vite.config.js"}]},
                    {**plan(IMPORT, WIDGET), "files": [proxy]})
    result, changed = plan_patch(client, "m", Snapshot(repo, "HEAD"))
    assert "exists: change it with an edit" in client.requests[1][-1]["content"]
    patch = repo.parent / "assistant.patch"
    patch.write_text(unified(changed), encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "apply", str(patch)], check=True)
    assert "AI_RUNTIME_URL" in (repo / "web" / "src" / "setupProxy.js").read_text(encoding="utf-8")
