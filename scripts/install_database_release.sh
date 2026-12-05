#!/usr/bin/env bash
set -eu
venv="$RUNNER_TEMP/release"
python3.12 -m venv "$venv"
"$venv/bin/pip" --isolated install --no-cache-dir --only-binary=:all: --require-hashes \
  -c requirements.txt -r scripts/database-release-linux-py312.lock
"$venv/bin/pip" check
"$venv/bin/pip" --isolated install --no-index --dry-run -r requirements.txt
