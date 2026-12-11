#!/usr/bin/env bash
# Record an agent learning a second Otchri instance through the Otchri MCP tools.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../record-common.sh"
require_recording_tools
new_recording "$HERE"
record_session "$(cat "$HERE/task.md")" "$OTCHRI" --project "$OUT"
