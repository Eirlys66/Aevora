#!/usr/bin/env python3
"""隔离模拟 220 次工具调用；只运行 fake 模型，不连接线上数据库或模型。"""
from pathlib import Path
import os
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
environment = {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'}
raise SystemExit(subprocess.call([
    str(root / 'backend/.venv/bin/python'), '-m', 'pytest',
    'tests/test_daily_token_budget.py', '-k', '220_tool_calls_mode_simulation',
    '-q', '-s', '-p', 'no:cacheprovider', '--tb=short',
    '--basetemp=' + tempfile.mkdtemp(prefix='aevora-token-simulation-'),
], cwd=root / 'backend', env=environment))
