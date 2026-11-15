#!/usr/bin/env python3
"""Explicit-instance import/status CLI. Never prints or accepts credentials in argv."""
from __future__ import annotations
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app import chatgpt_auth


def main():
    parser = argparse.ArgumentParser(description="管理指定实例的 ChatGPT 连接")
    parser.add_argument("--data-dir", required=True, type=Path, help="数据库所在的绝对数据目录；不接受默认实例")
    parser.add_argument("action", choices=["import", "status"])
    args = parser.parse_args()
    if not args.data_dir.is_absolute() or not args.data_dir.is_dir():
        parser.error("--data-dir 必须是已存在的数据目录的绝对路径")
    root = args.data_dir / "chatgpt"
    try:
        if args.action == "status":
            print(json.dumps({"accounts": chatgpt_auth.list_accounts(root)}, ensure_ascii=False))
        else:
            raw = sys.stdin.buffer.read(chatgpt_auth.MAX_BYTES + 1)
            if len(raw) > chatgpt_auth.MAX_BYTES:
                raise chatgpt_auth.ChatGPTError("连接文件超出上限。")
            record = json.loads(raw)
            if not isinstance(record, dict):
                raise ValueError()
            account_id = chatgpt_auth.import_account(root, record)
            # Rotate immediately: this VM owns subsequent refreshes.
            chatgpt_auth.access_token(root, account_id, force_refresh=True)
            print(json.dumps({"imported": True, "account_id": account_id}))
    except (chatgpt_auth.ChatGPTError, ValueError, OSError) as error:
        print(str(error) if isinstance(error, chatgpt_auth.ChatGPTError) else "连接文件或私有目录无效。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
