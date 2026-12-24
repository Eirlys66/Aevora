"""Per-persona album access, generation settings and durable reservation per turn."""
import json
import os
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from ..clock import utcnow_iso
from ..db import connect, tx
from ..errors import InvalidRequest, NotFound
from . import tool_packages
from .daily_web_tools import _assert_fetchable_url

DEFAULT = dict(album=False, generate=False, wake=False, provider="codex",
               base_url="", model="", daily_limit=3, api_key="")


def cli_status():
    raw_bin = os.getenv("AEVORA_IMAGE_CODEX_BIN", "").strip()
    raw_home = os.getenv("AEVORA_IMAGE_CODEX_HOME", "").strip()
    if not raw_bin or not raw_home:
        return None, "服务器尚未配置 AEVORA_IMAGE_CODEX_BIN 与 AEVORA_IMAGE_CODEX_HOME"
    binary = Path(raw_bin)
    home = Path(raw_home)
    if not (binary.is_absolute() and binary.is_file() and os.access(binary, os.X_OK)):
        return None, "未检测到可执行的 Codex CLI 程序"
    if not home.is_absolute() or not (home / "auth.json").is_file():
        return None, "未检测到独立图片目录的登录文件 auth.json"
    return (binary, home), ""


def cli_paths():
    paths, _ = cli_status()
    return paths


def quota_used_today(conn, pid) -> int:
    from datetime import datetime, timezone
    day = datetime.now(timezone.utc).date().isoformat()
    row = conn.execute("SELECT value FROM meta WHERE key=?", ("image_quota:" + pid,)).fetchone()
    if not row:
        return 0
    usage = json.loads(row[0])
    return int(usage.get("used", 0)) if usage.get("day") == day else 0


def read(conn, pid):
    if not conn.execute("SELECT 1 FROM daily_personas WHERE id=?", (pid,)).fetchone():
        raise NotFound("人格不存在")
    row = conn.execute("SELECT value FROM meta WHERE key=?", ("image_settings:" + pid,)).fetchone()
    return {**DEFAULT, **(json.loads(row[0]) if row else {})}


def put(conn, key, value):
    conn.execute("INSERT INTO meta(key,value,updated_at) VALUES(?,?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                 (key, json.dumps(value), utcnow_iso()))


def settings_view(settings, pid, patch=None):
    previous_ref = new_ref = None
    try:
        with closing(connect(settings.db_path)) as conn:
            if patch is None:
                cfg = read(conn, pid)
            else:
                with tx(conn):
                    previous_ref = read(conn, pid)["api_key"]
                    cfg = _update(settings, conn, pid, patch)
                    new_ref = cfg["api_key"]
                    put(conn, "image_settings:" + pid, cfg)
            used_today = quota_used_today(conn, pid)
    except Exception:
        if new_ref and new_ref != previous_ref:
            tool_packages._drop_secret(settings, new_ref)
        raise
    if previous_ref and new_ref != previous_ref:
        tool_packages._drop_secret(settings, previous_ref)
    paths, cli_issue = cli_status()
    return {**{k:v for k,v in cfg.items() if k != "api_key"},
            "has_key": bool(cfg["api_key"]), "cli_ready": bool(paths),
            "cli_issue": cli_issue, "used_today": used_today}


def _update(settings, conn, pid, patch):
    """api_key holds only a private credential reference outside this function."""
    cfg = read(conn, pid)
    if set(patch) - DEFAULT.keys() or any(type(v) is not type(DEFAULT[k]) for k,v in patch.items()):
        raise InvalidRequest("图片设置字段或类型无效")
    previous = cfg["base_url"]
    cfg.update({k: v.strip() if isinstance(v, str) else v for k,v in patch.items()})
    cfg["base_url"] = cfg["base_url"].rstrip("/")
    if cfg["base_url"] != previous and "api_key" not in patch:
        cfg["api_key"] = ""
    if cfg["provider"] not in ("codex", "images") or not 1 <= cfg["daily_limit"] <= 99:
        raise InvalidRequest("来源或每日次数无效")
    if len(cfg["api_key"]) > 4096 or len(cfg["model"]) > 128:
        raise InvalidRequest("密钥或模型名过长")
    if cfg["base_url"]:
        _assert_fetchable_url(cfg["base_url"])
        url = urlsplit(cfg["base_url"])
        if url.scheme != "https" or url.query or url.fragment or "\\" in cfg["base_url"]:
            raise InvalidRequest("请填写无查询参数的 HTTPS 接口根地址")
    if cfg["generate"]:
        if cfg["provider"] == "codex" and not cli_paths():
            raise InvalidRequest("未配置独立的 Codex CLI 与登录目录")
        if cfg["provider"] == "images" and not all(cfg[k] for k in ("api_key","base_url","model")):
            raise InvalidRequest("请填写 Images 接口、模型与密钥")
    if "api_key" in patch:
        cfg["api_key"] = tool_packages._stage_secret(settings, cfg["api_key"])
    return cfg


def allowed(cfg, wake):
    return cfg["generate"] and (not wake or cfg["wake"])


def reserve(conn, pid, tid, wake, fingerprint, attempt):
    from datetime import datetime, timezone
    with tx(conn):
        cfg = read(conn, pid)
        if not allowed(cfg, wake):
            raise InvalidRequest("当前未开启生图")
        key = "image_job:" + tid
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        if row:
            job = json.loads(row[0])
            if job["fingerprint"] != fingerprint or not job.get("asset_id"):
                raise InvalidRequest("本轮已请求生图，请核实结果，勿重复调用")
            return cfg, job
        day = datetime.now(timezone.utc).date().isoformat()
        counter = "image_quota:" + pid
        row = conn.execute("SELECT value FROM meta WHERE key=?", (counter,)).fetchone()
        usage = json.loads(row[0]) if row else {}
        used = usage.get("used", 0) if usage.get("day") == day else 0
        if used >= cfg["daily_limit"]:
            raise InvalidRequest("今日生图次数已用完")
        put(conn, counter, dict(day=day, used=used+1))
        job = dict(fingerprint=fingerprint, attempt=attempt, provider=cfg["provider"], state="requested")
        put(conn, key, job)
        return cfg, job


def publish(conn, pid, tid, asset_id, wake):
    key = "image_job:" + tid
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    job = json.loads(row[0]) if row else {}
    if (not allowed(read(conn, pid), wake) or job.get("asset_id") != asset_id
            or job.get("state") != "ready"):
        raise InvalidRequest("图片不可发布")
    put(conn, key, dict(job, state="published"))
