#!/usr/bin/env bash
# STOCKSENSE launcher for Linux / macOS: creates a virtualenv, installs requirements, starts the API on port 8000.
#
#   ./run.sh              install, run the test suite, start the server
#   ./run.sh --reload     start with auto-reload (development)
#   PORT=9000 ./run.sh    use another port
#   SKIP_TESTS=1 ./run.sh skip the test run (faster start)
#   SKIP_INSTALL=1 ./run.sh   skip pip (already installed / offline)
#
# Everything runs as "python -m ...", so nothing depends on a Scripts/bin directory being on PATH.
#
# On first start the database (stocksense.db) is created and seeded with sample products and warehouses.
# Delete stocksense.db* (or run: python -m app.seed --reset) to start from a fresh seed.
set -euo pipefail
cd "$(dirname "$0")"

PORT="${PORT:-8000}"
HOST="${HOST:-0.0.0.0}"

# --- find a suitable Python (3.11+)
PYTHON_BIN=""
for candidate in "${PYTHON:-}" python3.13 python3.12 python3.11 python3 python; do
  [ -n "$candidate" ] || continue
  if command -v "$candidate" >/dev/null 2>&1 && \
     "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
    PYTHON_BIN="$candidate"
    break
  fi
done
if [ -z "$PYTHON_BIN" ]; then
  echo "ERROR: Python 3.11 or newer is required but was not found. Install it from https://www.python.org/downloads/" >&2
  exit 1
fi

# --- virtualenv
if [ ! -x ".venv/bin/python" ]; then
  echo ">> Creating virtual environment in .venv using $($PYTHON_BIN --version)"
  "$PYTHON_BIN" -m venv .venv
fi
# shellcheck disable=SC1091
source .venv/bin/activate

# --- dependencies (set SKIP_INSTALL=1 to skip, e.g. when offline and already installed)
if [ "${SKIP_INSTALL:-0}" != "1" ]; then
  echo ">> Installing requirements"
  python -m pip install --quiet --disable-pip-version-check -r requirements.txt
fi

if ! python -c "import uvicorn, fastapi" >/dev/null 2>&1; then
  echo "ERROR: uvicorn/fastapi are not installed in .venv. Run without SKIP_INSTALL, or: .venv/bin/pip install -r requirements.txt" >&2
  exit 1
fi

# --- test suite (about 2 seconds). A failure is reported but does not stop the server from starting.
if [ "${SKIP_TESTS:-0}" != "1" ]; then
  echo ">> Running tests: python -m pytest -q"
  if python -m pytest -q; then
    echo ">> Tests passed"
  else
    echo ">> WARNING: some tests failed (see above). Starting the server anyway." >&2
  fi
fi

echo ">> Starting STOCKSENSE on http://localhost:${PORT}"
echo ">> Command Center:  http://127.0.0.1:${PORT}/"
echo ">> Swagger UI:      http://127.0.0.1:${PORT}/docs"
echo ">> Press Ctrl+C to stop"
exec python -m uvicorn main:app --host "$HOST" --port "$PORT" "$@"
