"""Quality report of one workflow run: how much of the application reached the assistant and at what cost.

    report.py WORKDIR [--eval eval-report.json] [--openapi openapi.json] [-o report.json]

WORKDIR holds the files of the stages under their usual names (the layout of a
panel project): survey.json, catalog.json, approval.yaml, package.approved.json,
assistant.patch, demo/launch-report.json, eval-report.json, state.json, logs/. A stage that has
not run yet is simply absent from the report.

The funnel counts HTTP requests of the application, written as "METHOD /path":
found in the code, described, offered to the developer, approved, compiled into
tools. A request lost between two steps is listed by name, so a low number can
be traced to its cause. The first step is the model's own list of routes, so the
survey is also compared with two lists no model wrote: the route declarations
found in the code by a plain search (repo/ in WORKDIR), and the OpenAPI document
of the application when it publishes one (--openapi, or demo/openapi.json that
the launch stage saves).
"""

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

import yaml

USAGE = re.compile(r"^Расход модели: (\{.*\})$", re.MULTILINE)
STAGES = ("survey", "propose", "generate", "patch", "launch", "evaluate")


def read(path):
    if not path.exists():
        return None
    text = path.read_text(encoding="utf-8")
    return json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)


def request(item):
    return f"{item['method']} {item['path']}"


def share(part, whole):
    return round(part / whole, 3) if whole else None


def funnel(workdir):
    """The requests that survive every stage, and the ones each stage dropped."""
    steps = []

    def step(name, requests, **extra):
        previous = steps[-1]["requests"] if steps else None
        entry = {"step": name, "count": len(requests), "requests": sorted(requests), **extra}
        if previous is not None:
            entry["kept"] = share(len(set(requests) & set(previous)), len(previous))
            entry["lost"] = sorted(set(previous) - set(requests))
        steps.append(entry)

    partial, survey = read(workdir / "survey.partial.json"), read(workdir / "survey.json")
    if partial and partial.get("overview"):
        step("found", {request(route) for route in partial["overview"]["routes"]})
    if survey:
        step("described", {request(action) for action in survey["actions"]})
    catalog = read(workdir / "catalog.json")
    if catalog:
        bindings = {item["id"]: {request(binding) for binding in item["bindings"]} for item in catalog["capabilities"]}
        step("offered", set().union(*bindings.values()), capabilities=len(bindings))
        approval = read(workdir / "approval.yaml")
        if approval:
            approved = [name for name, item in approval["capabilities"].items() if item["approved"]]
            step("approved", set().union(*(bindings.get(name, set()) for name in approved)), capabilities=len(approved),
                 confirmed=sum(approval["capabilities"][name].get("confirmation", "none") != "none" for name in approved))
            package = read(workdir / "package.approved.json")
            if package:
                compiled = {item["capability_id"] for item in package["operations"]}
                step("compiled", set().union(*(bindings.get(name, set()) for name in compiled)), tools=len(compiled),
                     needs_review=sum(bool(item.get("review_required")) for item in package["operations"]))
    return steps


def patch_size(workdir):
    path = workdir / "assistant.patch"
    if not path.exists():
        return None
    lines = path.read_text(encoding="utf-8").splitlines()
    return {
        "files": sum(line.startswith("diff --git ") for line in lines),
        "added": sum(line.startswith("+") and not line.startswith("+++") for line in lines),
        "removed": sum(line.startswith("-") and not line.startswith("---") for line in lines),
    }


def cost(workdir):
    """Time and model usage of every stage, from the panel's state and the stage logs."""
    state = read(workdir / "state.json") or {"stages": {}}
    stages = {}
    for name in STAGES:
        entry = {}
        times = state["stages"].get(name, {})
        if times.get("started") and times.get("finished"):
            entry["seconds"] = round((datetime.fromisoformat(times["finished"])
                                      - datetime.fromisoformat(times["started"])).total_seconds())
        log = workdir / "logs" / f"{name}.log"
        usage = USAGE.findall(log.read_text(encoding="utf-8", errors="replace")) if log.exists() else []
        if usage:
            entry.update(json.loads(usage[-1]))
        if entry:
            stages[name] = entry
    total = {key: sum(entry.get(key, 0) for entry in stages.values())
             for key in ("seconds", "requests", "input_tokens", "output_tokens")}
    return {"stages": stages, "total": total}


def report(workdir, evaluation=None, openapi=None):
    steps = funnel(workdir)
    result = {"funnel": steps, "patch": patch_size(workdir), "launch": read(workdir / "demo" / "launch-report.json"),
              "cost": cost(workdir)}
    if len(steps) > 1:
        result["reached_assistant"] = share(steps[-1]["count"], steps[0]["count"])
    evaluation = evaluation or read(workdir / "eval-report.json")
    if evaluation:
        result["assistant"] = {key: evaluation["summary"][key]
                               for key in ("tasks", "trials_per_task", "pass_rate", "pass_k")}
    openapi = openapi or read(workdir / "demo" / "openapi.json")
    if openapi:
        result["independent"] = against_openapi(openapi, steps)
    survey = read(workdir / "survey.json")
    if survey and (workdir / "repo").is_dir():
        result["declared"] = against_code(workdir / "repo", survey)
    return result


def shape(text):
    """ "GET /todos/:id" and "GET /todos/{todo_id}/" are the same request."""
    method, path = text.split(" ", 1)
    return f"{method} {re.sub(r':[A-Za-z_]+|[{][^}]*[}]', '{}', path).rstrip('/') or '/'}"


def against_openapi(document, steps):
    """The described requests against the list the application itself publishes, which no model wrote."""
    published = {shape(f"{method.upper()} {path}") for path, item in document["paths"].items()
                 for method in item if method in {"get", "post", "put", "patch", "delete"}
                 and not NOT_FOR_ASSISTANT.search(path)}  # the survey leaves health checks and the like out
    described = {shape(text) for entry in steps if entry["step"] == "described" for text in entry["requests"]}
    return {"published": len(published), "described": len(published & described),
            "recall": share(len(published & described), len(published)),
            "missed": sorted(published - described), "invented": sorted(described - published)}


# router.get('/path', ...) of Express, Fastify and Koa; @router.get("/path") of FastAPI and Flask.
# The receiver's name tells a declaration from a client call such as api.get('/path').
DECLARATIONS = (
    re.compile(r"""\b(?:app|server|fastify|\w*[Rr]outer|\w*[Rr]outes?)\.(get|post|put|patch|delete)\(\s*['"`](/[^'"`]*)['"`]\s*,"""),
    re.compile(r"""^\s*@\w+\.(get|post|put|patch|delete)\(\s*['"](/?[^'"]*)['"]""", re.MULTILINE),
)
SOURCES = {".js", ".ts", ".mjs", ".cjs", ".py"}
SKIPPED = re.compile(r"(^|/)(node_modules|\.venv|venv|dist|build|tests?|__tests__|e2e|cypress|migrations|src/(components|pages|hooks))(/|$)"
                     r"|\.(test|spec|d)\.|(^|/)(frontend|client|web|ui)/")
NOT_FOR_ASSISTANT = re.compile(r"health|metrics|docs|openapi|swagger|events|stream|favicon|static|[*$]")


def declarations(repo):
    """Route declarations found by a plain search: (method, path as written, file)."""
    found = []
    for path in sorted(repo.rglob("*")):
        name = path.relative_to(repo).as_posix()
        if path.suffix not in SOURCES or SKIPPED.search(name) or not path.is_file() or path.stat().st_size > 400_000:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for pattern in DECLARATIONS:
            found += [(match[1].upper(), match[2] or "/", name) for match in pattern.finditer(text)]
    return found


def against_code(repo, survey):
    """The described requests against the declarations in the code. A router is mounted under a prefix the
    search does not know, so a declaration counts as described when a described request with the same
    method ends with its path; for a bare "/" the described request must cite the same file or carry the
    file's name in its path (expense.routes.ts and /api/expenses)."""
    described = [(action["method"], shape(request(action)).split(" ", 1)[1],
                  {item["path"] for item in action.get("evidence", [])}) for action in survey["actions"]]
    declared, missed = set(), set()
    for method, path, file in declarations(repo):
        tail = shape(f"{method} {path}").split(" ", 1)[1]
        # expense.routes.ts -> "expense": a bare "/" there is the list or the creation of expenses.
        word = re.split(r"[._-]|(?<=[a-z])(?=[A-Z])", Path(file).name)[0].lower().rstrip("s")
        if NOT_FOR_ASSISTANT.search(path) or (tail == "/" and word in {"app", "main", "server", "index"}):
            continue
        declared.add((method, path, file))
        if not any(method == other and (
                (file in files or word[:max(4, len(word) - 2)] in route.replace("-", "").replace("_", "").lower()) if tail == "/"
                else (route.endswith(tail) or file in files and tail in route))
                   for other, route, files in described):
            missed.add(f"{method} {path} ({file})")
    return {"declared": len(declared), "described": len(declared) - len(missed),
            "recall": share(len(declared) - len(missed), len(declared)), "missed": sorted(missed)}


NAMES = {"found": "найдено в коде", "described": "описано в обзоре", "offered": "предложено",
         "approved": "одобрено", "compiled": "собрано в инструменты"}


def render(result):
    lines = ["Запросы приложения по шагам:"]
    for entry in result["funnel"]:
        kept = "" if entry.get("kept") is None else f" ({entry['kept']:.0%} от предыдущего шага)"
        lines.append(f"  {NAMES[entry['step']]:<24}{entry['count']:>4}{kept}")
    if result["patch"]:
        lines.append("Патч: файлов {files}, строк +{added} −{removed}".format(**result["patch"]))
    launch = result["launch"]
    if launch:
        lines.append(f"Запуск: поднялся с попытки {launch['attempts']} за {launch['seconds']} с" if launch["started"]
                     else f"Запуск: не удался за {launch['seconds']} с: {launch['error']}")
    total = result["cost"]["total"]
    if total["seconds"] or total["requests"]:
        lines.append(f"Затраты: {total['seconds']} с, запросов к модели {total['requests']}, "
                     f"токенов {total['input_tokens']} на входе и {total['output_tokens']} на выходе")
    if "independent" in result:
        lines.append("Сверка с OpenAPI приложения: описано {described} из {published} запросов, "
                     "пропущено {0}, лишних {1}".format(len(result["independent"]["missed"]),
                                                       len(result["independent"]["invented"]), **result["independent"]))
    if result.get("declared", {}).get("declared"):
        lines.append("Сверка с объявлениями маршрутов в коде: описано {described} из {declared}, "
                     "не описано {0}".format(len(result["declared"]["missed"]), **result["declared"]))
    if "assistant" in result:
        lines.append("Ассистент: задач {tasks}, прогонов каждой {trials_per_task}, решено {pass_rate:.0%}, "
                     "стабильно решено {pass_k:.0%}".format(**result["assistant"]))
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("workdir", type=Path)
    parser.add_argument("--eval", type=Path, help="The report of pnp-eval for this application.")
    parser.add_argument("--openapi", type=Path, help="openapi.json of the application, for an independent check.")
    parser.add_argument("-o", "--output", type=Path)
    args = parser.parse_args()
    try:
        result = report(args.workdir, read(args.eval) if args.eval else None,
                        read(args.openapi) if args.openapi else None)
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 1
    if args.output:
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(render(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
