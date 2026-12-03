#!/usr/bin/env bash
# 本地直接启动（不依赖 Docker）。优先使用仓库 .venv。
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
if [ -x "$ROOT/.venv/bin/python" ]; then
  PY="$ROOT/.venv/bin/python"
else
  PY="$(command -v python3)"
fi
export TEARDOWN_DB="${TEARDOWN_DB:-$ROOT/data/teardown.db}"
export SEED_DEMO="${SEED_DEMO:-true}"
exec "$PY" -m uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}"
