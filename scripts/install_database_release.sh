#!/usr/bin/env bash
set -eu
venv="$RUNNER_TEMP/release"
python -c 'from pathlib import Path; import platform, sys, unicodedata
expected = Path("scripts/database-release.python-version").read_text().strip()
if (platform.python_implementation(), platform.python_version(), unicodedata.unidata_version) != ("CPython", expected, "16.0.0"):
    sys.exit("Release Python must match the serving employee-ID normalization rules")'
python -m venv "$venv"
"$venv/bin/pip" --isolated install --no-cache-dir --only-binary=:all: --require-hashes \
  -c requirements.txt -r scripts/database-release-linux-py314.lock -r scripts/database-release-build.lock
# Build only the authenticated upstream driver source, with the reviewed tools above.
"$venv/bin/pip" --isolated install --no-cache-dir --no-index --no-deps --no-build-isolation --require-hashes \
  -r scripts/database-release-driver.lock
"$venv/bin/pip" check
"$venv/bin/pip" --isolated install --no-index --dry-run -r requirements.txt
