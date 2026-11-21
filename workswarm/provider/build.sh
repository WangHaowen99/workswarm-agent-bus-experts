#!/usr/bin/env bash
# Build dist/agentbus_harness-<version>-py3-none-any.whl (pure Python, no vendored deps).
#   PYTHON=/path/to/python ./build.sh
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
py="${PYTHON:-python3}"
rm -rf "$here/dist" "$here/build" "$here"/*.egg-info
flags=(--no-deps -q -w "$here/dist")
# Offline when setuptools is already importable; otherwise pip fetches it.
if "$py" -c "import setuptools" 2>/dev/null; then flags+=(--no-build-isolation); fi
"$py" -m pip wheel "${flags[@]}" "$here"
rm -rf "$here/build" "$here"/*.egg-info
ls "$here"/dist/*.whl
