#!/usr/bin/env bash
# 跑后端测试。使用临时数据库，不碰 /opt/Aevora/data 里的数据。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT/backend"

exec .venv/bin/python -m pytest tests -q "$@"
