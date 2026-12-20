"""手工触发一次月度认知整理（可绕过到期检查用于验收）。

用法：
    /opt/Aevora/backend/.venv/bin/python scripts/monthly_cognition_review.py --force
    ... --persona <persona_id> --force

`--force` 只是允许在开关关闭 / 未到期 / 本月没有新增认知时跑；它不会跳过封批预算、
不会跳过租约与 token 校验——执行路径与 worker 完全同一条。
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

from app.config import get_settings  # noqa: E402
from app.db import init_db  # noqa: E402
from app.services import daily_cognition_planner  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="手工跑一段月度认知整理")
    parser.add_argument("--persona", default=None, help="只跑这个人格；缺省跑全部")
    parser.add_argument("--force", action="store_true",
                        help="开关关闭或未到期时也跑（调试/验收用）")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    settings = get_settings()
    settings.ensure_dirs()
    init_db(settings.db_path)

    if args.force and not settings.cognition_review_enabled:
        settings.cognition_review_enabled = True
        print("注意：--force 临时打开开关（不改配置文件）")

    summary = daily_cognition_planner.run_round(settings, args.persona)
    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
