#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "$0")/.."
export PYTHONDONTWRITEBYTECODE=1

# Every suite runs, one process each, in name order; a new tests/test_*.py file
# needs no edit here (parallel branches no longer conflict on this list).
shopt -s nullglob
suites=(tests/test_*.py)
if [ "${#suites[@]}" -eq 0 ]; then
  echo "no test suites found" >&2
  exit 1
fi
for suite in "${suites[@]}"; do
  python3 -m unittest discover -s tests -p "$(basename -- "$suite")"
done

python3 - <<'PY' | node --check
from pathlib import Path
import re
import sys

page = Path("service/farbspiel-page.html").read_bytes()
scripts = re.findall(rb"<script\b[^>]*>(.*?)</script\b[^>]*>", page, re.S | re.I)
if len(scripts) != 1 or re.search(rb"<script\b[^>]*\bsrc\s*=", page, re.I):
    raise SystemExit("expected exactly one inline script")
sys.stdout.buffer.write(scripts[0])
PY
node --input-type=module --check < service/farbspiel-scene.js
echo 'JavaScript syntax checks passed.'
