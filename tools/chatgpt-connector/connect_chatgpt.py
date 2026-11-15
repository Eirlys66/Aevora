#!/usr/bin/env python3
"""One-time local Aevora sign-in; optionally hand the session to your VM via SSH."""
from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

try:
    import chatgpt_auth as auth
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend" / "app"))
    import chatgpt_auth as auth


def connect(store: Path, account_id: str | None = None, new_account: bool = False) -> dict:
    saved = auth.read_store(store)
    existing = saved.get(account_id) if account_id else None
    if account_id and existing is None:
        raise auth.ChatGPTError("未找到指定账号，请检查本地连接目录。")
    if not existing and not new_account:
        try:
            existing = json.loads((store / "registration.json").read_text())
        except FileNotFoundError:
            pass
    callback = {}
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # Authorization codes and URLs must never enter logs.
        def do_GET(self):
            parsed = urlsplit(self.path)
            if parsed.path != "/auth/callback" or len(self.path) > 32768:
                self.send_error(404)
                return
            values = parse_qs(parsed.query)
            if any(len(value) != 1 for value in values.values()):
                self.send_error(400)
                return
            query = {key: value[0] for key, value in values.items()}
            if query.get("state") != attempt["state"]:
                self.send_error(400)
                return
            callback.update(query)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'none'")
            self.end_headers()
            self.wfile.write("<!doctype html><meta charset=utf-8><title>Aevora</title><p>已收到授权结果。请回到 Aevora 连接助手查看是否连接成功。</p>".encode())
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        server.timeout = 1
        attempt = auth.begin_sign_in(store, f"http://127.0.0.1:{server.server_port}/auth/callback", existing)
        print("正在打开 OpenAI 官方登录页。请允许 Aevora 使用你的 ChatGPT 订阅。")
        if not webbrowser.open(attempt["url"]):
            print("浏览器未能自动打开，请在此电脑浏览器打开以下地址：")
            print(attempt["url"])
        deadline = time.monotonic() + 300
        while not callback and time.monotonic() < deadline:
            server.handle_request()
        if not callback:
            raise auth.ChatGPTError("等待授权超时，请重新运行连接助手。")
    return auth.finish_sign_in(attempt, callback, store)


def handoff(record: dict, ssh_target: str, remote_repo: str, remote_data: str) -> None:
    if ssh_target.startswith("-") or not ssh_target or any(c.isspace() for c in ssh_target):
        raise auth.ChatGPTError("SSH 地址应为 user@host，不能包含选项或空格。")
    if not remote_repo.startswith("/") or not remote_data.startswith("/"):
        raise auth.ChatGPTError("服务器项目目录和数据目录必须使用绝对路径。")
    command = " ".join(shlex.quote(value) for value in [remote_repo + "/backend/.venv/bin/python", remote_repo + "/scripts/chatgpt_connection.py", "--data-dir", remote_data, "import"])
    result = subprocess.run(["ssh", "--", ssh_target, command], input=json.dumps(record).encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode:
        # Remote stderr is not forwarded; it could contain sensitive diagnostics.
        raise auth.ChatGPTError("导入服务器失败。请检查 SSH 连接、目录及服务用户权限；本地凭据仍已保存。")
    print("已导入服务器。后续续期由服务器负责，请勿让电脑端同时使用这份会话。")


def main():
    parser = argparse.ArgumentParser(description="Aevora · ChatGPT 订阅连接助手（首次在有浏览器的电脑运行）")
    parser.add_argument("--store", type=Path, default=Path.home() / ".config" / "aevora" / "chatgpt")
    parser.add_argument("--new-account", action="store_true", help="新增另一账号或工作区的独立注册")
    parser.add_argument("--account", help="重新授权指定的本地账号 ID")
    parser.add_argument("--ssh", help="导入你的自托管服务器，例如 user@host")
    parser.add_argument("--remote-repo", default="/opt/aevora", help="服务器项目目录")
    parser.add_argument("--remote-data", help="服务器数据目录（数据库所在目录），SSH 导入时必填")
    parser.add_argument("--retry-handoff", metavar="ACCOUNT_ID", help="重试导入已保存的会话，不重新登录")
    args = parser.parse_args()
    if args.ssh and not args.remote_data:
        parser.error("--ssh 需要显式提供 --remote-data，避免误写其他实例")
    try:
        if args.retry_handoff:
            record = auth.read_store(args.store).get(args.retry_handoff)
            if not record:
                raise auth.ChatGPTError("本地未找到该账号。")
            record = {"account_id": args.retry_handoff, **record}
        else:
            record = connect(args.store, args.account, args.new_account)
        if auth.PLAN_SCOPE not in record["scopes"]:
            raise auth.ChatGPTError("身份登录已完成，但未获得使用订阅的权限。请重新授权并允许使用订阅。")
        if args.ssh:
            handoff(record, args.ssh, args.remote_repo, args.remote_data)
            with auth.locked(args.store):
                stored = auth.read_store(args.store)
                item = stored[record["account_id"]]
                # Retain identity/client for reauthorization, never a second renewable copy.
                stored[record["account_id"]] = {k: v for k, v in item.items() if k not in {"access_token", "refresh_token", "id_token"}}
                auth.write_private(args.store / "accounts.json", stored)
        else:
            print("ChatGPT 已连接。本地凭据保存在：" + str(args.store))
        print("账号 ID：" + record["account_id"])
        print("回到 Aevora 的模型配置，刷新账号、读取模型并保存。")
    except (auth.ChatGPTError, OSError):
        error = sys.exc_info()[1]
        print(str(error) if isinstance(error, auth.ChatGPTError) else "连接助手无法访问所需的本地文件或程序。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
