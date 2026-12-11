# Shared helpers for demos that record a headless Claude Code session.
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="$REPO_ROOT/.venv/bin/python"
OTCHRI="$REPO_ROOT/.venv/bin/otchri"
RECORD_TRANSCRIPT=
RECORD_STDERR=

require_recording_tools() {
  command -v claude >/dev/null || { echo "Claude Code is required." >&2; exit 1; }
  [ -x "$OTCHRI" ] || { echo "Run uv sync from the repository root first." >&2; exit 1; }
}

new_recording() {
  mkdir -p "$1/project"
  OUT="$(mktemp -d "$1/project/run-XXXXXX")"
  WORK="$OUT/agent"
  mkdir -p "$WORK"
}

record_session() {
  local prompt="$1"
  shift
  "$PYTHON" -c 'import json, sys
command, *args = sys.argv[1:]
print(json.dumps({"mcpServers": {"otchri": {"command": command, "args": args}}}))' \
    "$@" > "$OUT/mcp.json"

  prompt="${prompt//"{WORK}"/"$WORK"}"
  prompt="${prompt//"{PYTHON}"/"$PYTHON"}"
  prompt="${prompt//"{SHOP_URL}"/"${SHOP_URL:-}"}"
  prompt="${prompt//"{SERVERS}"/"${SERVERS:-}"}"

  echo "Recording to $OUT"
  (
    cd "$WORK"
    claude -p "$prompt" --mcp-config "$OUT/mcp.json" --strict-mcp-config --setting-sources project \
      --permission-mode acceptEdits --allowedTools mcp__otchri \
      --disallowedTools Bash Glob Grep WebFetch WebSearch Agent Task NotebookEdit \
      --output-format stream-json --verbose \
      > "${RECORD_TRANSCRIPT:-$OUT/transcript.jsonl}" 2> "${RECORD_STDERR:-$OUT/stderr.txt}"
  )
}
