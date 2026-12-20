#!/usr/bin/env bash
# 前台启动后台维护与调度 Worker，按配置运行各项循环。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT/backend"

exec .venv/bin/python -m worker.main --poll-seconds "${AEVORA_WORKER_POLL:-2}"
