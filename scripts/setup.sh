#!/usr/bin/env bash
# 创建 Python 虚拟环境并安装依赖。不会碰系统 Python，也不会改系统权限。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT/backend"

PY="${AEVORA_PYTHON:-/usr/bin/python3.12}"
if [[ ! -x "$PY" ]]; then
  PY="$(command -v python3)"
fi

echo "使用 Python：$PY ($("$PY" --version 2>&1))"

if [[ ! -d .venv ]]; then
  "$PY" -m venv .venv
fi

.venv/bin/python -m pip install --upgrade pip >/dev/null
.venv/bin/python -m pip install -r requirements-dev.txt

echo "完成。接下来：scripts/init-db.sh → scripts/run-api.sh / scripts/run-worker.sh"
