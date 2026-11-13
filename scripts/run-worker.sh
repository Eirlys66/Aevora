#!/usr/bin/env bash
# 前台启动 Worker（独立进程）。首版执行器为 null，作业会停在 not_implemented。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT/backend"

exec .venv/bin/python -m worker.main --poll-seconds "${AEVORA_WORKER_POLL:-2}"
