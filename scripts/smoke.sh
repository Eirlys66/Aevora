#!/usr/bin/env bash
# 使用合成数据和模拟模型，覆盖 API、Worker 重启恢复及上传边界。
set -euo pipefail
cd "$(dirname "$0")/../backend"
python_bin="${AEVORA_TEST_PYTHON:-.venv/bin/python}"
tmp="$(mktemp -d)"
trap 'rm -rf -- "$tmp"' EXIT
export TMPDIR="$tmp" AEVORA_EXEC_ROOT="$tmp/exec" AEVORA_EXEC_ENABLED=0
exec_args=(
  tests/test_legacy_ticket_cleanup.py
  tests/test_upload_limit.py
  tests/test_daily_home.py
  tests/test_integration_processes.py::test_api_worker_stop_restart_and_atomic_staged_recovery
)
"$python_bin" -m pytest -q -p no:cacheprovider --tb=short "${exec_args[@]}"
