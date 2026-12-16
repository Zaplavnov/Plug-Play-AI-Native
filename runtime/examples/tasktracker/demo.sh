#!/bin/sh
# End-to-end demo: the approved package, the runtime and Task Tracker with the chat widget.
# Usage: OPENAI_API_KEY=... [OPENAI_BASE_URL=...] ./demo.sh /path/to/tasktracker
# The Task Tracker checkout must be on the pnp-ai-patch branch with dependencies installed.
set -eu
app="${1:?Usage: demo.sh /path/to/tasktracker}"
: "${OPENAI_API_KEY:?Set OPENAI_API_KEY (any non-empty string for ChatMock)}"
here="$(cd "$(dirname "$0")" && pwd)"
runtime="$here/../.."
[ -d "$app/node_modules/pnp-ai-react" ] || { echo "Run 'npm install' in $app on the pnp-ai-patch branch first." >&2; exit 1; }

cd "$runtime"
uv run pnp-approve package ../integration/tasktracker-integration.json "$here/approval.yaml" \
  --catalog ../integration/tasktracker-catalog.json -o "$here/package.approved.json"

data="$(mktemp -d)"
cleanup() { kill "$runtime_pid" "$app_pid" 2>/dev/null || true; rm -rf "$data"; }
trap cleanup EXIT INT TERM

uv run pnp-serve "$here/pnp.yaml" &
runtime_pid=$!
(cd "$app" && AI_RUNTIME_URL=http://127.0.0.1:8717 TASKTRACKER_DB="$data/demo.db" exec node server/index.js) &
app_pid=$!

echo "Task Tracker with the assistant: http://localhost:1717  (Ctrl-C to stop; the demo database is temporary)"
wait "$app_pid"
