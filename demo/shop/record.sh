#!/usr/bin/env bash
# Start a local shop and record an agent learning it through Otchri.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../record-common.sh"
require_recording_tools
new_recording "$HERE"

cd "$REPO_ROOT"
"$PYTHON" -m uvicorn demo.shop.app:app --host 127.0.0.1 --port 0 --no-access-log \
  > "$OUT/shop.log" 2>&1 &
SHOP=$!
trap 'kill "$SHOP" 2>/dev/null || true; wait "$SHOP" 2>/dev/null || true' EXIT

SHOP_URL="$("$PYTHON" - "$OUT/shop.log" "$WORK/openapi.json" <<'PY'
import re
import sys
import time
import urllib.request
from pathlib import Path

log, spec = map(Path, sys.argv[1:])
for _ in range(100):
    match = re.search(r"Uvicorn running on (http://127\.0\.0\.1:[0-9]+)", log.read_text())
    if match:
        url = match.group(1)
        with urllib.request.urlopen(f"{url}/openapi.json", timeout=5) as response:
            spec.write_bytes(response.read())
        print(url)
        break
    time.sleep(0.1)
else:
    sys.exit(f"The shop did not start. See {log}")
PY
)"
record_session "$(cat "$HERE/task.md")" "$OTCHRI" --project "$OUT"
