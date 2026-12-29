#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

if command -v uv >/dev/null 2>&1; then
  exec env MAX_FILE_MB=0 MAX_REPO_ZIP_MB=0 MAX_AUDIO_SECONDS=0 RATE_LIMIT_PER_MIN=0 uv run python app.py
fi

if [ ! -d ".venv" ]; then
  python3 -m venv .venv
  .venv/bin/pip install -e .
fi

exec env MAX_FILE_MB=0 MAX_REPO_ZIP_MB=0 MAX_AUDIO_SECONDS=0 RATE_LIMIT_PER_MIN=0 .venv/bin/python app.py
