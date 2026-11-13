#!/usr/bin/env bash
# 前台启动 API（不注册 systemd，不常驻）。Ctrl-C 退出。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT/backend"

HOST="${AEVORA_API_HOST:-127.0.0.1}"
PORT="${AEVORA_API_PORT:-8081}"

echo "Aevora API → http://${HOST}:${PORT}  (跨设备访问需 HTTPS 反向代理与 AEVORA_API_TOKEN)"
exec .venv/bin/python -m uvicorn app.main:app --host "$HOST" --port "$PORT" --log-level info
