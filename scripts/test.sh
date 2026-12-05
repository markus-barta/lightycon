#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "$0")/.."
export PYTHONDONTWRITEBYTECODE=1

python3 -m unittest discover -s tests -p 'test_farbspiel.py'
python3 -m unittest discover -s tests -p 'test_lights_fake.py'
python3 -m unittest discover -s tests -p 'test_adapter_interface.py'
python3 -m unittest discover -s tests -p 'test_library.py'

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
