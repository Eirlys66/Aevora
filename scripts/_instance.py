"""脚本共用的实例核验：**必须显式指定实例**，否则不动手。

为什么不给默认实例：这些脚本会推进轮次、改材料归属、发布摘要。默认值一旦指向
正式库，"忘了写参数"就等于"在正式数据上动手"。所以核验分五道：

1. ``--instance <目录>`` 必须显式给；
2. 目录下必须有 ``instance.json`` 清单（缺了不猜、不回落到正式库）；
3. 清单 ``role`` 是 ``production`` 直接拒；只接受 ``trial`` / ``staging``；
4. 从清单的 ``env_file`` 读环境后，解析出的库路径必须与清单 ``db_path`` 一致，
   且真实路径落在实例目录内；
5. 库的 schema 版本必须等于代码版本，否则提示先跑升级脚本。

第 4 道是关键：只信 ``instance.json`` 不够——环境文件里可能还写着别的库，
两边不一致时拒绝比"以谁为准"更安全。
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_DUPLICATE = 3
EXIT_REFUSED = 4


def die(message: str, code: int = EXIT_CONFIG) -> "NoReturn":  # noqa: F821
    print(f"拒绝：{message}", file=sys.stderr)
    raise SystemExit(code)


def load_manifest(instance_dir: Path) -> dict[str, Any]:
    manifest_path = instance_dir / "instance.json"
    if not manifest_path.exists():
        die(
            f"{instance_dir} 下没有 instance.json。这个脚本不接受默认实例，"
            "没有清单就不知道要动哪个库——不猜，也不回落到正式库。"
        )
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        die(f"{manifest_path} 不是合法 JSON：{exc}")
    role = str(manifest.get("role") or "").strip()
    if role == "production":
        die(
            "这个实例的 role 是 production。本入口目前只对试用/预发实例开放；"
            "在正式环境上开这个口子需要单独决定，不是跑个脚本就行。"
        )
    if role not in {"trial", "staging"}:
        die(f"实例 role 是 {role!r}，只接受 trial / staging")
    for field in ("env_file", "db_path"):
        if not str(manifest.get(field) or "").strip():
            die(f"instance.json 缺少 {field}")
    return manifest


def apply_env(manifest: dict[str, Any], instance_dir: Path) -> None:
    env_path = Path(str(manifest["env_file"])).expanduser()
    if not env_path.is_absolute():
        env_path = instance_dir / env_path
    if not env_path.exists():
        die(f"环境文件不存在：{env_path}")
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ[key.strip()] = value.strip().strip("'\"")


def schema_version(db_path: Path) -> str:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    finally:
        conn.close()
    return str(row[0]) if row else "?"


def resolve(
    instance_dir: Path, manifest: dict[str, Any], *, upgrade_hint: str,
):
    """核验并返回 (settings, 库绝对路径, 实例根目录)。不通过直接退出。"""
    apply_env(manifest, instance_dir)
    from app.config import load_settings

    settings = load_settings()
    expected = Path(str(manifest["db_path"])).expanduser().resolve()
    actual = Path(str(settings.db_path)).resolve()
    root = instance_dir.resolve()
    if actual != expected:
        die(f"解析出的库是 {actual}，清单写的是 {expected}；两边不一致，不动手")
    if root not in actual.parents and actual.parent != root:
        die(f"库路径 {actual} 不在实例目录 {root} 内，不动手")
    if not actual.exists():
        die(f"库文件不存在：{actual}")
    version = schema_version(actual)
    from app.db import SCHEMA_VERSION

    if version != SCHEMA_VERSION:
        die(
            f"库 schema 是 v{version}，代码要 v{SCHEMA_VERSION}；"
            f"先跑 {upgrade_hint}（并先备份）"
        )
    return settings, actual, root


def print_header(settings, db_path: Path, instance_dir: Path, role: str) -> None:
    # flush：拒绝信息走 stderr（无缓冲），不把抬头刷出去的话，输出顺序会反过来。
    print(f"实例：{instance_dir}（role={role}）", flush=True)
    print(f"库　：{db_path}", flush=True)
    print(f"产物：{settings.db_path.parent / 'memories'}", flush=True)
