#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

if command -v uv >/dev/null 2>&1; then
  exec uv run python app.py
fi

if [ ! -d ".venv" ]; then
  python3 -m venv .venv
  .venv/bin/pip install -e .
fi

exec .venv/bin/python app.py
