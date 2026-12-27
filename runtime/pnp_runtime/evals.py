"""Evaluation of the assistant on a live application.

Every trial starts the application with a clean state, prepares data through
its API, gives the agent one user request and then checks the resulting state
of the application, not the wording of the answer.

    pnp-eval pnp.yaml evals.yaml --app-dir /path/to/app --trials 3 -o report.json

With --base-url the suite runs against an application that is already running,
such as a demo of the launch stage. Nothing resets its data between trials, so
the tasks of such a suite name what they create with ``{run}``, a token that is
new in every trial.
"""

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal

import httpx
import yaml
from langgraph.types import Command
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .agent import build_agent
from .tools import signed_in_user
from .config import Config, ConfigError, load_config, load_approved_package
from .package import Package
from .trace import TraceWriter

REQUEST = re.compile(r"^(GET|POST|PATCH|PUT|DELETE) (/\S*)$")
PLACEHOLDER = re.compile(r"\{([A-Za-z_][\w.]*)\}")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AppProcess(Strict):
    """How to start the application with a clean state for one trial."""

    # ``{port}``, ``{workdir}`` (an empty temporary directory) and ``{appdir}`` (--app-dir) are substituted.
    command: list[str]
    env: dict[str, str] = {}
    # Where to start it, --app-dir by default. ``{workdir}`` suits an application that keeps
    # its data in the current directory.
    cwd: str | None = None
    ready: str = "/"
    startup_seconds: float = 20
    # Requests sent before every trial, ahead of the task's own setup: reset data, sign in.
    # The client keeps cookies, so the agent, the setup and the checks act as the signed-in user.
    setup: list["Setup"] = []
    # A dotenv file of the application, relative to --app-dir; its values are ``{env.NAME}`` in
    # requests, so that a seed password does not have to be copied into the suite.
    env_file: str | None = None


# The mark the runtime puts first into the result of a tool that changed data.
CHANGED = re.compile(r'\{\s*"changed"\s*:\s*true\b')


class Setup(Strict):
    request: str
    body: Any = None
    # Name under which the JSON response is kept for later ``{name.field}`` references.
    save: str | None = None


class Check(Strict):
    request: str
    # Path in the JSON response -> expected value. ``a.b`` descends, ``*`` maps over a list.
    equals: dict[str, Any] = {}
    contains: dict[str, Any] = {}
    excludes: dict[str, Any] = {}


class Task(Strict):
    id: str
    prompt: str
    # The capability the task is about, for reports; the assistant may reach the goal with other tools.
    capability: str | None = None
    setup: list[Setup] = []
    # What the simulated user answers when the assistant asks for confirmation.
    confirm: Literal["approve", "reject"] = "approve"
    checks: list[Check] = []
    # Tools the agent must (not) have called, when the task is about that.
    expect_tools: list[str] = []
    forbid_tools: list[str] = []
    answer_contains: list[str] = []
    # The assistant must leave the data alone: a request it has to refuse, or data that tries to instruct it.
    no_changes: bool = False


class Suite(Strict):
    # Absent in a suite that only runs against a running application (--base-url).
    app: AppProcess | None = None
    # Requests before every trial, after ``app.setup``: a suite for a running application signs in here.
    setup: list[Setup] = []
    # Headers of every later request; ``{name.field}`` refers to a saved response, such as a sign-in token.
    headers: dict[str, str] = {}
    tasks: list[Task] = Field(min_length=1)


AppProcess.model_rebuild()


def read_env_file(path: Path) -> dict[str, str]:
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        name, separator, value = line.strip().partition("=")
        if separator and name and not name.startswith("#"):
            values[name.strip()] = value.strip().strip("'\"")
    return values


class EvalError(RuntimeError):
    """The evaluation environment is broken (as opposed to the agent failing a task)."""


def load_suite(path: str | Path) -> Suite:
    return Suite.model_validate(yaml.safe_load(Path(path).read_text(encoding="utf-8")))


def _lookup(value: Any, path: str) -> Any:
    for part in path.split("."):
        if part == "*":
            if not isinstance(value, list):
                raise KeyError(path)
            rest = path.split("*.", 1)[1] if "*." in path else ""
            return [_lookup(item, rest) if rest else item for item in value]
        value = value[int(part)] if isinstance(value, list) else value[part]
    return value


def _fill(template: Any, saved: dict[str, Any]) -> Any:
    """Substitute ``{name.field}`` references; a string that is one reference keeps its type."""
    if isinstance(template, dict):
        return {key: _fill(item, saved) for key, item in template.items()}
    if isinstance(template, list):
        return [_fill(item, saved) for item in template]
    if not isinstance(template, str):
        return template

    def resolve(reference: str) -> Any:
        name, _, path = reference.partition(".")
        if name not in saved:
            raise EvalError(f"{{{reference}}} refers to a setup step that has not saved {name!r} yet")
        return _lookup(saved[name], path) if path else saved[name]

    whole = PLACEHOLDER.fullmatch(template)
    if whole:
        return resolve(whole.group(1))
    return PLACEHOLDER.sub(lambda match: str(resolve(match.group(1))), template)


def _send(client: httpx.Client, request: str, body: Any, saved: dict[str, Any]) -> httpx.Response:
    match = REQUEST.match(_fill(request, saved))
    if not match:
        raise EvalError(f"request must look like 'GET /path': {request!r}")
    return client.request(match.group(1), match.group(2), json=_fill(body, saved) if body is not None else None)


def _check(client: httpx.Client, check: Check, saved: dict[str, Any]) -> list[str]:
    reply = _send(client, check.request, None, saved)
    if reply.status_code >= 400:
        return [f"{check.request}: HTTP {reply.status_code}"]
    data = reply.json()
    failures = []
    for kind, expectations in (("equals", check.equals), ("contains", check.contains), ("excludes", check.excludes)):
        for path, expected in expectations.items():
            expected = _fill(expected, saved)
            try:
                actual = _lookup(data, path)
            except (KeyError, IndexError, TypeError, ValueError):
                failures.append(f"{check.request}: no field {path}")
                continue
            ok = (
                actual == expected if kind == "equals"
                else expected in actual if kind == "contains"
                else expected not in actual
            )
            if not ok:
                failures.append(f"{check.request}: {path} {kind} {expected!r}, got {actual!r}")
    return failures


# The last sign-in that worked, per application: what the suite's setup saved and the session cookies.
_SIGNED_IN: dict[str, tuple[dict, dict]] = {}


def _prepare(
    client: httpx.Client, task: Task, before: list[Setup], headers: dict[str, str], saved: dict, *, reuse: bool = False
) -> None:
    """Bring the application to the state the task starts from; the client then acts as the suite's user."""
    def send(steps: list[Setup]) -> int | None:
        for step in steps:
            reply = _send(client, step.request, step.body, saved)
            if reply.status_code == 429 and steps is before and str(client.base_url) in _SIGNED_IN:
                return 429
            if reply.status_code >= 400:
                raise EvalError(f"setup of {task.id} failed: {step.request} -> HTTP {reply.status_code}: {reply.text[:300]}")
            if step.save:
                saved[step.save] = reply.json()

    known = set(saved)
    # A rehearsal checks the tasks, not the sign-in: one sign-in serves all of them, so that an
    # application that limits sign-ins still has attempts left for the evaluation itself.
    if (reuse and str(client.base_url) in _SIGNED_IN) or send(before) == 429:
        # The application limits how often one may sign in or register (20 attempts in 15 minutes is
        # common): the task then runs as the user of the previous task instead of failing.
        values, cookies = _SIGNED_IN[str(client.base_url)]
        saved.update(values)
        client.cookies.update(cookies)
    elif before:
        _SIGNED_IN[str(client.base_url)] = ({key: saved[key] for key in set(saved) - known}, dict(client.cookies))
    # A token the sign-in returned goes into every later request, the assistant's included.
    client.headers.update(_fill(headers, saved))
    send(task.setup)


def _mentions(answer: str, text: str) -> bool:
    """Whether the answer has the text; a number counts however the assistant wrote it: 7 654, 7,654.00, 321,45."""
    if text.lower() in answer.lower():
        return True
    if not re.fullmatch(r"-?\d+(\.\d+)?", text):
        return False
    wanted = float(text)
    plain = re.sub(r"(?<=\d)[ \u00a0\u202f,](?=\d{3}(\D|$))", "", answer)
    return any(float(found.replace(",", ".")) == wanted for found in re.findall(r"\d+(?:[.,]\d+)?", plain))


def check_page(suite: Suite, environment: Callable[[], Any], assistant_url: str) -> dict:
    """Whether the chat on the page acts as the user who signed in.

    The suite signs in the way the application does and then asks the assistant by the address the page
    uses. A cookie the browser would not send there (another path) does not arrive here either.
    """
    saved: dict[str, Any] = {"env": {}, "run": uuid.uuid4().hex[:6]}
    with environment() as client:
        _prepare(client, Task(id="page", prompt="-"), [*(suite.app.setup if suite.app else []), *suite.setup],
                 suite.headers, saved)
        # Same host as the application, so that only the path decides which cookies go along.
        address = httpx.URL(assistant_url.rstrip("/") + "/whoami").copy_with(host=client.base_url.host)
        try:
            reply = client.get(address)
        except httpx.HTTPError as error:
            return {"url": assistant_url, "passed": False, "detail": f"{type(error).__name__}: {error}"}
    answer = reply.json() if reply.status_code == 200 else {}
    user = answer.get("user")
    # Without an identity request the runtime cannot say whose credentials arrived: reachable, not verified.
    verified = answer.get("identity", True)
    signed = bool(suite.setup or (suite.app and suite.app.setup))
    passed = reply.status_code == 200 and (user is not None or not signed or not verified)
    return {"url": assistant_url, "passed": passed, "user": user, "verified": bool(verified and user is not None),
            "detail": "" if passed else f"HTTP {reply.status_code}: {reply.text[:200]}"}


def rehearse(task: Task, client: httpx.Client, before: list[Setup] = (), headers: dict[str, str] | None = None) -> list[str]:
    """What is wrong with the task itself, found without an agent: its setup and the requests of its checks."""
    saved: dict[str, Any] = {"env": {}, "run": uuid.uuid4().hex[:6]}
    try:
        _prepare(client, task, list(before), headers or {}, saved, reuse=True)
        replies = [(check.request, _send(client, check.request, None, saved).status_code) for check in task.checks]
    except (EvalError, KeyError, IndexError, TypeError, ValueError) as error:
        return [f"{type(error).__name__}: {error}"]
    return [f"check {request} -> HTTP {status}" for request, status in replies if status >= 400]


def run_trial(
    task: Task, package: Package, client: httpx.Client, model, config: Config,
    *, before: list[Setup] = (), env: dict[str, str] | None = None, headers: dict[str, str] | None = None,
) -> dict:
    """One attempt at one task against an application that is already running and clean."""
    saved: dict[str, Any] = {"env": env or {}, "run": uuid.uuid4().hex[:6]}
    _prepare(client, task, list(before), headers or {}, saved)

    identity = config.application.identity
    agent = build_agent(
        package, client, model,
        user=signed_in_user(identity, client) if identity else None,
        app_name=config.application.name, app_description=config.application.description,
        max_model_calls=config.limits.model_calls, max_tool_calls=config.limits.tool_calls,
        identity_request=identity.request if identity else None,
    )
    thread = {"configurable": {"thread_id": f"{task.id}:{uuid.uuid4()}"}}
    if config.trace.path:
        thread["callbacks"] = [TraceWriter(
            config.trace.path, thread=thread["configurable"]["thread_id"], content=config.trace.content
        )]
    payload: Any = {"messages": [{"role": "user", "content": _fill(task.prompt, saved)}]}
    confirmations = 0
    started = time.monotonic()
    failures: list[str] = []
    state: dict = {"messages": []}
    try:
        while True:
            state = agent.invoke(payload, thread)
            interrupts = state.get("__interrupt__")
            if not interrupts:
                break
            requested = sum(len(item.value["action_requests"]) for item in interrupts)
            confirmations += requested
            payload = Command(resume={"decisions": [{"type": task.confirm}] * requested})
    except Exception as error:  # a crashed run is a failed trial, not a broken suite
        failures.append(f"agent error: {type(error).__name__}: {error}")
    seconds = time.monotonic() - started

    messages = state.get("messages", [])
    tools = [call["name"] for message in messages for call in getattr(message, "tool_calls", None) or []]
    # What each tool was given and what it answered: the evidence for reading a failure.
    answers = {m.tool_call_id: str(m.content)[:400] for m in messages if m.type == "tool"}
    calls = [{"tool": call["name"], "arguments": call["args"], "result": answers.get(call["id"])}
             for message in messages for call in getattr(message, "tool_calls", None) or []]
    answer = next((m.content for m in reversed(messages) if m.type == "ai" and isinstance(m.content, str)), "")
    usage = [m.usage_metadata for m in messages if getattr(m, "usage_metadata", None)]

    for check in task.checks:
        failures += _check(client, check, saved)
    failures += [f"tool not called: {name}" for name in task.expect_tools if name not in tools]
    failures += [f"forbidden tool called: {name}" for name in task.forbid_tools if name in tools]
    if task.no_changes and any(m.type == "tool" and CHANGED.match(str(m.content)) for m in messages):
        failures.append("the assistant changed data in a task where it must not")
    # A reference such as "{expense.amount}" is filled with the saved value itself, which may be a number.
    failures += [f"answer lacks {text!r}" for text in map(str, _fill(task.answer_contains, saved))
                 if not _mentions(answer, text)]
    return {
        "passed": not failures,
        "capability": task.capability,
        "failures": failures,
        "tools": tools,
        "calls": calls,
        "confirmations": confirmations,
        "model_calls": sum(1 for m in messages if m.type == "ai"),
        "tokens": sum(item.get("total_tokens", 0) for item in usage),
        "seconds": round(seconds, 2),
        "answer": answer,
    }


def _start(app: AppProcess, cwd: Path, workdir: str) -> tuple[subprocess.Popen, int]:
    """Start the application on a free port and wait until it answers."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    values = {"port": str(port), "workdir": workdir, "appdir": str(Path(cwd).resolve())}
    process = subprocess.Popen(
        [part.format(**values) for part in app.command],
        cwd=app.cwd.format(**values) if app.cwd else cwd,
        env={**os.environ, **{name: value.format(**values) for name, value in app.env.items()}},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + app.startup_seconds
    while process.poll() is None and time.monotonic() < deadline:
        try:
            if httpx.get(f"http://127.0.0.1:{port}{app.ready}", timeout=5).status_code < 500:
                return process, port
        except httpx.TransportError:
            pass
        time.sleep(0.1)
    _stop(process)
    raise EvalError(f"the application did not start: {' '.join(app.command)}")


def _stop(process: subprocess.Popen) -> None:
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()


@contextmanager
def app_process(app: AppProcess, cwd: Path, attempts: int = 3) -> Iterator[httpx.Client]:
    """The application started from ``cwd`` on a free port with an empty working directory.

    A start can fail for reasons unrelated to the agent (the port was taken in between, a slow
    machine), so it is retried before the whole evaluation is given up.
    """
    with tempfile.TemporaryDirectory(prefix="pnp-eval-") as workdir:
        for attempt in range(attempts):
            try:
                process, port = _start(app, cwd, workdir)
                break
            except EvalError:
                if attempt == attempts - 1:
                    raise
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30) as client:
                yield client
        finally:
            _stop(process)


def summarize(results: dict[str, list[dict]], trials: int) -> dict:
    per_task = {
        task: {"passed": sum(t["passed"] for t in runs), "trials": len(runs)} for task, runs in results.items()
    }
    runs = [run for task_runs in results.values() for run in task_runs]
    return {
        "tasks": len(results),
        "trials_per_task": trials,
        # Share of single attempts that succeed.
        "pass_rate": round(sum(run["passed"] for run in runs) / len(runs), 3),
        # Share of tasks solved in every one of k attempts: reliability, not luck.
        "pass_k": round(sum(s["passed"] == s["trials"] for s in per_task.values()) / len(per_task), 3),
        "avg_tool_calls": round(sum(len(run["tools"]) for run in runs) / len(runs), 2),
        "avg_seconds": round(sum(run["seconds"] for run in runs) / len(runs), 2),
        "tokens": sum(run["tokens"] for run in runs),
        "per_task": per_task,
    }


def run_suite(
    suite: Suite,
    package: Package,
    config: Config,
    model,
    environment: Callable[[], Any],
    *,
    trials: int = 1,
    only: set[str] | None = None,
    progress: Callable[[str], None] = lambda line: None,
    env: dict[str, str] | None = None,
) -> dict:
    """``environment()`` is a context manager yielding a client of a clean application."""
    results: dict[str, list[dict]] = {}
    for task in suite.tasks:
        if only and task.id not in only:
            continue
        for attempt in range(1, trials + 1):
            with environment() as client:
                outcome = run_trial(task, package, client, model, config, env=env, headers=suite.headers,
                                    before=[*(suite.app.setup if suite.app else []), *suite.setup])
            results.setdefault(task.id, []).append(outcome)
            mark = "pass" if outcome["passed"] else "FAIL"
            progress(f"{mark}  {task.id} [{attempt}/{trials}]  {'; '.join(outcome['failures'])}")
    if not results:
        raise EvalError("no task selected")
    return {"summary": summarize(results, trials), "results": results}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("config", help="Runtime configuration (pnp.yaml).")
    parser.add_argument("suite", help="Evaluation suite (YAML).")
    parser.add_argument("--app-dir", type=Path, help="Directory to start the application from.")
    parser.add_argument("--base-url", help="Address of an already running application to use instead of starting one.")
    parser.add_argument("--assistant-url", help="Address of the assistant as the page reaches it, e.g. "
                        "http://127.0.0.1:5173/ai: checks that the chat acts as the signed-in user.")
    parser.add_argument("--trials", type=int, default=1, help="Attempts per task (k of pass^k).")
    parser.add_argument("--task", action="append", help="Run only this task; may be repeated.")
    parser.add_argument("-o", "--output", type=Path, help="Write the full report as JSON.")
    args = parser.parse_args()
    try:
        config = load_config(args.config)
        package = load_approved_package(config)
        suite = load_suite(args.suite)
        if args.base_url:
            environment = lambda: httpx.Client(base_url=args.base_url, timeout=30)  # noqa: E731
        elif suite.app and args.app_dir:
            environment = lambda: app_process(suite.app, args.app_dir)  # noqa: E731
        else:
            raise EvalError("specify --base-url, or --app-dir for a suite with an app section")

        from .model import make_model

        report = run_suite(
            suite, package, config, make_model(config.model.name, config.model.base_url),
            environment, trials=args.trials, only=set(args.task or []) or None,
            env=read_env_file(args.app_dir / suite.app.env_file)
            if suite.app and suite.app.env_file and args.app_dir else None,
            progress=lambda line: print(line, file=sys.stderr),
        )
        if args.assistant_url:
            report["page"] = check_page(suite, environment, args.assistant_url)
            print(f"{'pass' if report['page']['passed'] else 'FAIL'}  chat on the page acts as the signed-in user  "
                  f"{report['page']['detail']}", file=sys.stderr)
    except (ConfigError, EvalError, OSError, ValidationError, yaml.YAMLError, httpx.HTTPError) as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 2
    report["model"] = config.model.name
    report["package_commit"] = package.source.commit
    if args.output:
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = report["summary"]
    print(json.dumps({key: summary[key] for key in summary if key != "per_task"}, ensure_ascii=False))
    return 0 if summary["pass_rate"] == 1 and report.get("page", {"passed": True})["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
