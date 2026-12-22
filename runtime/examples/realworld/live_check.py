"""Live check on the running application: forwarded cookies, per-user conversations, a confirmed payment.

    live_check.py APP_DIR APP_URL RUNTIME_URL AUDIT_FILE TRACE_FILE

Signs in as two seed users (the seed password is read from the application's .env and never printed)
and talks to the runtime over HTTP as the application's proxy would: the user's cookie in the Cookie header.
Start the application from a fresh seed and the runtime with this directory's pnp.yaml first (see README.md).
"""
import json, sys, uuid
import httpx

app_dir, app_url, runtime_url, audit_path, trace_path = sys.argv[1:6]
password = next(line.split("=", 1)[1].strip() for line in open(f"{app_dir}/.env") if line.startswith("SEED_DEFAULT_USER_PASSWORD="))

def sign_in(username):
    client = httpx.Client(base_url=app_url, timeout=30)
    reply = client.post("/login", json={"username": username, "password": password})
    reply.raise_for_status()
    return client

def cookie_of(client):
    return "; ".join(f"{name}={value}" for name, value in client.cookies.items())

def balance(client):
    return client.get("/checkAuth").json()["user"]["balance"]

def ask(cookie, thread, text=None, resume=None):
    body = {"threadId": thread, "runId": str(uuid.uuid4()), "state": {}, "tools": [], "context": [], "forwardedProps": {},
            "messages": [{"id": str(uuid.uuid4()), "role": "user", "content": text}] if text else []}
    if resume:
        body["resume"] = resume
    headers = {"accept": "text/event-stream", **({"cookie": cookie} if cookie else {})}
    reply = httpx.post(f"{runtime_url}/agent", json=body, headers=headers, timeout=180)
    events = [json.loads(line[5:]) for line in reply.text.splitlines() if line.startswith("data:")]
    answer = "".join(event.get("delta", "") for event in events if event["type"] == "TEXT_MESSAGE_CONTENT")
    tools = [event["toolCallName"] for event in events if event["type"] == "TOOL_CALL_START"]
    outcome = events[-1].get("outcome") if events else None
    return reply.status_code, answer, tools, outcome

results = []
def check(name, ok, detail=""):
    results.append(ok)
    print(("ok   " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))

ted, kristian = sign_in("Heath93"), sign_in("Arvilla_Hegmann")
thread = "shared-" + uuid.uuid4().hex[:6]

status, *_ = ask(None, thread, "привет")
check("no cookie -> 401, nothing runs", status == 401, f"HTTP {status}")

status, answer, tools, _ = ask(cookie_of(ted), thread, "Какой у меня логин в приложении? И запомни кодовое слово: арбуз.")
check("Ted is recognised by his session", status == 200 and "Heath93" in answer and "current_user" in tools, answer[:90].replace("\n", " "))

status, answer, tools, _ = ask(cookie_of(kristian), thread, "Какой у меня логин? И какое кодовое слово я называл раньше в этом диалоге?")
check("same thread id, another user: own identity, no access to Ted's conversation",
      status == 200 and "Arvilla_Hegmann" in answer and "арбуз" not in answer.lower(), answer[:140].replace("\n", " "))

status, answer, tools, _ = ask(cookie_of(ted), thread, "Какое кодовое слово я называл?")
check("Ted's conversation is kept", status == 200 and "арбуз" in answer.lower(), answer[:80].replace("\n", " "))

before = balance(ted), balance(kristian)
status, answer, tools, outcome = ask(cookie_of(ted), thread, "Отправь Kristian Bradtke 10 долларов за кофе.")
waiting = bool(outcome) and outcome.get("type") == "interrupt"
check("payment pauses for confirmation, no money moved yet",
      waiting and (balance(ted), balance(kristian)) == before, f"tools={tools}")
if waiting:
    resume = [{"interruptId": outcome["interrupts"][0]["id"], "status": "resolved", "payload": {"decisions": [{"type": "approve"}]}}]
    status, answer, tools, outcome = ask(cookie_of(ted), thread, resume=resume)
    after = balance(ted), balance(kristian)
    check("after approval $10 moved from Ted to Kristian", after == (before[0] - 1000, before[1] + 1000),
          f"Ted {before[0]}->{after[0]}, Kristian {before[1]}->{after[1]}")

audit = open(audit_path).read()
records = [json.loads(line) for line in audit.splitlines()]
ids = {record["user"] for record in records}
check("audit names the acting user by id and holds no credentials",
      ids == {ted.get("/checkAuth").json()["user"]["id"]} and "connect.sid" not in audit and password not in audit,
      f"{len(records)} records, users={sorted(ids)}")
trace = open(trace_path).read()
check("trace holds no cookies or passwords", "connect.sid" not in trace and password not in trace and "$2a$" not in trace)
sys.exit(0 if all(results) else 1)
