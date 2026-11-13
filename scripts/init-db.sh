#!/usr/bin/env bash
# 初始化数据库（幂等）。不启动任何服务。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT/backend"

if [[ ! -x .venv/bin/python ]]; then
  echo "缺少虚拟环境：先执行 scripts/setup.sh" >&2
  exit 1
fi

.venv/bin/python - <<'PY'
from app.config import get_settings
from app.db import init_db

settings = get_settings()
settings.ensure_dirs()
init_db(settings.db_path)
print(f"数据库已初始化：{settings.db_path}")
PY
