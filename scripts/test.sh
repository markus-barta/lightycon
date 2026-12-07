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

python3 service/farbspiel-bundle-check.py --page service/farbspiel-page.html | node --check
node --input-type=module --check < service/farbspiel-scene.js
echo 'JavaScript syntax checks passed.'
