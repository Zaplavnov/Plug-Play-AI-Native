"""The quality report over the files of a finished run."""

import json

import yaml

import report


def write(path, document):
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(document) if path.suffix == ".json" else yaml.safe_dump(document)
    path.write_text(text, encoding="utf-8")


def run(tmp_path):
    routes = [{"method": "GET", "path": "/todos"}, {"method": "POST", "path": "/todos"},
              {"method": "DELETE", "path": "/todos/:id"}, {"method": "POST", "path": "/login"}]
    write(tmp_path / "survey.partial.json", {"overview": {"routes": routes}})
    write(tmp_path / "survey.json", {"actions": routes[:3]})
    write(tmp_path / "catalog.json", {"capabilities": [
        {"id": "list", "bindings": routes[:1]}, {"id": "add", "bindings": routes[1:2]},
        {"id": "remove", "bindings": routes[2:3]}]})
    write(tmp_path / "approval.yaml", {"capabilities": {
        "list": {"approved": True, "confirmation": "none"}, "add": {"approved": True, "confirmation": "required"},
        "remove": {"approved": False, "confirmation": "required"}}})
    write(tmp_path / "package.approved.json", {"operations": [
        {"capability_id": "list"}, {"capability_id": "add", "review_required": ["проверить дату"]}]})
    (tmp_path / "assistant.patch").write_text("diff --git a/x b/x\n--- a/x\n+++ b/x\n+one\n+two\n-three\n")
    write(tmp_path / "demo" / "launch-report.json", {"started": True, "attempts": 2, "failed_at": ["build"], "seconds": 90})
    write(tmp_path / "state.json", {"stages": {"survey": {
        "started": "2026-12-22T15:00:00+00:00", "finished": "2026-12-22T15:02:00+00:00"}}})
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "survey.log").write_text(
        'шум\nРасход модели: {"requests": 7, "input_tokens": 1000, "output_tokens": 50}\n', encoding="utf-8")
    return tmp_path


def test_the_funnel_names_what_every_step_lost(tmp_path):
    result = report.report(run(tmp_path))
    steps = {step["step"]: step for step in result["funnel"]}
    assert [steps[name]["count"] for name in ("found", "described", "offered", "approved", "compiled")] == [4, 3, 3, 2, 2]
    assert steps["described"]["lost"] == ["POST /login"] and steps["described"]["kept"] == 0.75
    assert steps["approved"]["lost"] == ["DELETE /todos/:id"] and steps["approved"]["confirmed"] == 1
    assert steps["compiled"]["needs_review"] == 1
    assert result["reached_assistant"] == 0.5
    assert result["patch"] == {"files": 1, "added": 2, "removed": 1}
    assert result["cost"]["total"] == {"seconds": 120, "requests": 7, "input_tokens": 1000, "output_tokens": 50}
    assert "поднялся с попытки 2" in report.render(result)


def test_a_run_that_has_only_started_still_has_a_report(tmp_path):
    write(tmp_path / "survey.json", {"actions": [{"method": "GET", "path": "/todos"}]})
    result = report.report(tmp_path)
    assert [step["step"] for step in result["funnel"]] == ["described"]
    assert result["patch"] is None and result["launch"] is None


def test_the_survey_is_checked_against_the_list_the_application_publishes(tmp_path):
    openapi = {"paths": {"/todos/": {"get": {}, "post": {}}, "/todos/{todo_id}": {"delete": {}, "put": {}},
                         "/login": {"post": {}, "parameters": []}}}
    independent = report.report(run(tmp_path), openapi=openapi)["independent"]
    assert independent["published"] == 5 and independent["described"] == 3 and independent["recall"] == 0.6
    assert independent["missed"] == ["POST /login", "PUT /todos/{}"] and independent["invented"] == []


def test_the_survey_is_checked_against_route_declarations_found_without_a_model(tmp_path):
    """Found on Smart-Expense-AI: the survey left out four admin routes, and nothing said so."""
    routes = tmp_path / "repo" / "server" / "routes"
    routes.mkdir(parents=True)
    (routes / "expenses.js").write_text(
        "router.get('/', list);\nrouter.post('/', create);\nrouter.delete('/:id', remove);\n", encoding="utf-8")
    (routes / "admin.js").write_text("router.get('/overview', overview);\napp.get('/health', ok);\n", encoding="utf-8")
    client = tmp_path / "repo" / "client" / "src"
    client.mkdir(parents=True)
    (client / "api.js").write_text("api.get('/expenses', config);\nrouter.get('/never', page);\n", encoding="utf-8")
    cited = [{"path": "server/routes/expenses.js"}]
    write(tmp_path / "survey.json", {"actions": [
        {"method": "GET", "path": "/api/expenses", "evidence": cited},
        {"method": "DELETE", "path": "/api/expenses/:expenseId", "evidence": cited},
    ]})
    declared = report.report(tmp_path)["declared"]
    assert declared == {"declared": 4, "described": 2, "recall": 0.5,
                        "missed": ["GET /overview (server/routes/admin.js)", "POST / (server/routes/expenses.js)"]}
    assert "описано 2 из 4" in report.render(report.report(tmp_path))
