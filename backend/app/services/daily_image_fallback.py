"""Only unambiguous, terminal Codex quota failures may cause a paid second request."""
from __future__ import annotations

import hashlib
import json
import time
from contextlib import closing

from ..db import connect, tx
from ..errors import InvalidRequest
from . import daily_image_settings as prefs


class QuotaExhausted(Exception):
    def __init__(self, reset=None):
        self.reset = reset
        super().__init__("Codex 生图额度已用完")


class ImageTurn:
    """Wait for the terminal event; an item failure alone may be followed by a retry."""

    def __init__(self):
        self.started = set()
        self.outputs = 0
        self.failure = None

    def observe(self, method, item):
        if item.get("type") != "imageGeneration":
            return
        self.started.add(item.get("id"))
        if method == "item/completed":
            self.outputs += 1
            failure = item.get("failure")
            if (item.get("status") == "failed" and isinstance(failure, dict)
                    and failure.get("type") == "usageLimitExceeded"
                    and not any(item.get(k) for k in ("result", "fileId", "savedPath"))):
                self.failure = QuotaExhausted(failure.get("resetsAt"))

    def finish(self, turn):
        status = turn.get("status")
        error = (turn.get("error") or {}).get("codexErrorInfo")
        if status not in ("completed", "failed") or error not in (None, "usageLimitExceeded"):
            return
        images = [i for i in turn.get("items") or [] if i.get("type") == "imageGeneration"]
        if not self.started and not images and status == "failed" and error == "usageLimitExceeded":
            raise QuotaExhausted()
        if self.failure and len(self.started) == self.outputs == 1 and len(images) <= 1:
            if images:
                item = images[0]
                if (item.get("id") not in self.started or item.get("status") != "failed"
                        or any(item.get(k) for k in ("result", "fileId", "savedPath"))):
                    return
            raise self.failure


def _scope():
    paths = prefs.cli_paths()
    if not paths:
        return None
    try:
        auth = (paths[1] / "auth.json").resolve()
        # A replacement login file invalidates the previous cooldown. No credential reads.
        st = auth.stat()
        return hashlib.sha256(f"{auth}:{st.st_ino}:{st.st_mtime_ns}".encode()).hexdigest()
    except (OSError, RuntimeError):
        return None


def cooldown(conn):
    row = conn.execute("SELECT value FROM meta WHERE key='image_codex_cooldown'").fetchone()
    if row:
        record = json.loads(row[0])
        if record["until"] > time.time() and record["scope"] == _scope():
            return record["until"]
    return None


def backup_used(conn, pid, day):
    row = conn.execute("SELECT value FROM meta WHERE key=?", ("image_backup:" + pid,)).fetchone()
    usage = json.loads(row[0]) if row else {}
    return usage.get("used", 0) if usage.get("day") == day else 0


def _reserve_backup(conn, pid, cfg, day):
    used = backup_used(conn, pid, day)
    if used >= cfg["backup_limit"]:
        raise InvalidRequest("今日备用生图 API 次数已用完")
    prefs._require_source(dict(cfg, provider="images"))
    prefs.put(conn, "image_backup:" + pid, {"used": used + 1, "day": day})
    if not used:
        prefs.put(conn, f"image_switch:{day}:{pid}", {"persona_id": pid})
    cfg.update(provider="images", _backup=True)


def route_initial(conn, pid, cfg, day):
    if cfg["provider"] != "codex":
        return
    if cooldown(conn):
        if not cfg["backup_enabled"]:
            raise InvalidRequest("Codex 额度尚未恢复，未启用备用 API")
        _reserve_backup(conn, pid, cfg, day)
    else:
        cfg["_reserved_day"] = day
        cfg["_login_scope"] = _scope()


def after_rejection(settings, pid, cfg, reset, turn_id=None):
    """Recheck consent in the quota transaction, before reading a secret or sending a prompt."""
    day = cfg.pop("_reserved_day", None)
    original_scope = cfg.pop("_login_scope", None)
    with closing(connect(settings.db_path)) as conn:
        scope = _scope()
        now = time.time()
        if scope and scope == original_scope and type(reset) is int and now < reset < now + 366 * 86400:
            with tx(conn):
                prefs.put(conn, "image_codex_cooldown", {"scope": scope, "until": max(reset, cooldown(conn) or 0)})
        with tx(conn):
            if not cfg["backup_enabled"]:
                raise InvalidRequest("Codex 额度已用完，未启用备用 API")
            if day != prefs._day() or prefs.read(conn, pid) != cfg or not scope or scope != original_scope:
                raise InvalidRequest("生图设置或日期已变化，未调用备用 API")
            if turn_id:
                key = "image_job:" + turn_id
                job = json.loads(conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()[0])
                if job["state"] != "requested" or job["provider"] != "codex":
                    raise InvalidRequest("已处理本轮请求，禁止重复生图")
                prefs.put(conn, key, dict(job, provider="images", backup=True))
            _reserve_backup(conn, pid, cfg, day)
