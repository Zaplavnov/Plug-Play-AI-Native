"""Consume an integration package against a disposable local Task Tracker."""

import argparse
import hashlib
import http.client
import json
import os
import re
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

from manifest import AppendUnique, Constant, InputValue, Package, ResponseField


def request(port, method, path, body=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        headers = {"Content-Type": "application/json"} if body is not None else {}
        connection.request(method, path, None if body is None else json.dumps(body), headers)
        reply = connection.getresponse()
        data = reply.read()
        if not 200 <= reply.status < 300:
            raise RuntimeError(f"{method} {path}: HTTP {reply.status}: {data[:300]!r}")
        return json.loads(data) if data else None
    finally:
        connection.close()


def value_of(value, inputs, responses):
    if isinstance(value, InputValue):
        return inputs[value.name]
    if isinstance(value, Constant):
        return value.value
    if isinstance(value, ResponseField):
        return responses[value.step][value.field]
    if isinstance(value, AppendUnique):
        existing = value_of(value.source, inputs, responses)
        item = value_of(value.item, inputs, responses)
        if not isinstance(existing, list) or not all(isinstance(part, str) for part in [*existing, item]):
            raise ValueError("append_unique requires a list of strings and a string")
        return existing if item.casefold() in {part.casefold() for part in existing} else [*existing, item]
    raise TypeError(f"Unknown value expression: {type(value)}")


def run_operation(operation, inputs, port):
    # The caller selects reviewed operations and supplies a local fixture port.
    types = {"integer": int, "string": str, "boolean": bool}
    if set(inputs) != set(operation.inputs):
        raise ValueError(f"{operation.capability_id}: required inputs are {list(operation.inputs)}")
    if any(type(inputs[name]) is not types[field.type] for name, field in operation.inputs.items()):
        raise ValueError(f"{operation.capability_id}: invalid input type")
    responses, trace = {}, []
    for step in operation.steps:
        guard = step.only_if_all_true
        if guard:
            items = value_of(guard.source, inputs, responses)
            if not isinstance(items, list):
                raise ValueError("guard requires a list")
            if not all(isinstance(item, dict) and item.get(guard.field) is True for item in items):
                return {"status": "blocked_by_condition", "trace": trace}
        params = {name: str(value_of(value, inputs, responses)) for name, value in step.path_params.items()}
        if any(not re.fullmatch(r"[A-Za-z0-9_-]+", value) for value in params.values()):
            raise ValueError("route argument must be a single path segment")
        path = re.sub(r":([A-Za-z][A-Za-z0-9_]*)", lambda match: quote(params[match[1]], safe=""), step.path)
        body = None if step.body is None else {
            key: value_of(value, inputs, responses) for key, value in step.body.items()
        }
        responses[step.id] = request(port, step.method, path, body)
        trace.append({"step": step.id, "method": step.method, "path": path})
    return {"status": "completed", "result": responses[step.id], "trace": trace}


def assert_result(condition, description):
    if not condition:
        raise AssertionError(description)


def test_operations(package, port):
    operations = {op.capability_id: op for op in package.operations}
    project = request(port, "GET", "/api/projects")[0]["id"]
    task = request(port, "POST", "/api/tasks", {"title": "Integration fixture", "tags": ["old"], "subtasks": ["Checklist"]})
    task_id = task["id"]
    board = run_operation(operations["show_project_board"], {"project_id": project}, port)
    assert_result(any(row["id"] == task_id for row in board["result"]["tasks"]), "fixture task appears on board")

    update_args = {"task_id": task_id, "estimate_minutes": 95, "tag": "smoke-ai"}
    updated = run_operation(operations["set_two_hour_estimate_and_add_ai_tag"], update_args, port)
    state = request(port, "GET", f"/api/tasks/{task_id}")
    assert_result(state["estimateMinutes"] == 95, "PATCH persisted the caller-provided minutes")
    assert_result(set(state["tags"]) == {"old", "smoke-ai"}, "the existing tag survived")
    run_operation(operations["set_two_hour_estimate_and_add_ai_tag"], update_args, port)
    assert_result(len(request(port, "GET", f"/api/tasks/{task_id}")["tags"]) == 2, "repeat did not duplicate the tag")

    complete = operations["complete_task_if_subtasks_done"]
    blocked = run_operation(complete, {"task_id": task_id}, port)
    assert_result(blocked["status"] == "blocked_by_condition", "open subtask blocked completion")
    assert_result([step["method"] for step in blocked["trace"]] == ["GET"], "blocked completion sent no write")
    assert_result(request(port, "GET", f"/api/tasks/{task_id}")["completedAt"] is None, "task remained open")
    request(port, "PATCH", f'/api/subtasks/{task["subtasks"][0]["id"]}', {"done": True})
    completed = run_operation(complete, {"task_id": task_id}, port)
    assert_result(request(port, "GET", f"/api/tasks/{task_id}")["completedAt"] is not None, "task moved to Done")
    return {
        "show_project_board": board["trace"],
        "set_estimate_and_add_tag": updated["trace"],
        "repeat_preserves_existing_tags": True,
        "completion_blocked_with_open_subtask": blocked["trace"],
        "completion_succeeded_after_closing_subtask": completed["trace"],
    }


def smoke(repo, package):
    commit = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    if commit != package.source.commit:
        raise ValueError("package commit and fixture checkout HEAD differ")
    changed = subprocess.check_output(["git", "-C", str(repo), "status", "--porcelain", "--untracked-files=no"])
    if changed:
        raise ValueError("fixture has tracked changes")

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with tempfile.TemporaryDirectory(prefix="tasktracker-package-") as directory, tempfile.TemporaryFile() as logs:
        env = {**os.environ, "HOST": "127.0.0.1", "PORT": str(port), "TASKTRACKER_DB": str(Path(directory) / "smoke.db")}
        with subprocess.Popen(["node", "server/index.js"], cwd=repo, env=env, stdout=logs, stderr=logs) as server:
            try:
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline:
                    if server.poll() is not None:
                        logs.seek(0)
                        raise RuntimeError(logs.read().decode(errors="replace"))
                    try:
                        request(port, "GET", "/api/health")
                    except OSError:
                        time.sleep(0.1)
                    else:
                        break
                else:
                    logs.seek(0)
                    raise RuntimeError(f"local fixture did not start: {logs.read().decode(errors='replace')}")
                return test_operations(package, port)
            finally:
                server.terminate()
                try:
                    server.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    server.kill()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("package", type=Path)
    args = parser.parse_args()
    payload = args.package.read_bytes()
    package = Package.model_validate_json(payload)
    report = {
        "result": "passed",
        "commit": package.source.commit,
        "package_sha256": hashlib.sha256(payload).hexdigest(),
        "checks": smoke(args.repo.resolve(), package),
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
