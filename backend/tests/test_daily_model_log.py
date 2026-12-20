"""模型输出留痕：写入、截断、按天清理、开关。"""

from dataclasses import replace
from datetime import datetime, timezone
import json

from app.services import daily_model_log


def _settings(settings, tmp_path, **over):
    return replace(settings, root=tmp_path, **over)


def test_record_writes_one_file_per_call(settings, tmp_path):
    s = _settings(settings, tmp_path)
    path = daily_model_log.record(
        s, kind="distill_atomic", status="received", batch_id="distill_x",
        persona_id="persona_x", conversation_id="conv_x", model="deepseek-v3.2",
        request_chars=120, response_chars=9, duration_ms=42,
        usage={"prompt_tokens": 10}, raw_content='{"items":[]}', trace="abc123",
    )
    assert path is not None and path.exists()
    entry = json.loads(path.read_text(encoding="utf-8"))
    assert entry["batch_id"] == "distill_x"
    assert entry["content"] == '{"items":[]}'
    assert entry["usage"] == {"prompt_tokens": 10}
    assert entry["truncated"] is False
    assert (path.parent.stat().st_mode & 0o777) == 0o700
    assert (path.stat().st_mode & 0o777) == 0o600


def test_record_truncates_oversized_content(settings, tmp_path):
    s = _settings(settings, tmp_path, model_log_max_chars=100)
    path = daily_model_log.record(s, kind="k", status="received", raw_content="字" * 500)
    entry = json.loads(path.read_text(encoding="utf-8"))
    assert entry["truncated"] is True
    assert "<truncated>" in entry["content"]
    assert len(entry["content"]) < 500


def test_record_never_raises_when_root_unusable(settings, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("not a dir", encoding="utf-8")
    s = _settings(settings, blocker)
    assert daily_model_log.record(s, kind="k", status="received", raw_content="x") is None


def test_record_disabled_by_switch(settings, tmp_path):
    s = _settings(settings, tmp_path, model_log_enabled=False)
    assert daily_model_log.record(s, kind="k", status="received", raw_content="x") is None


def test_cleanup_removes_only_expired_date_dirs(settings, tmp_path):
    s = _settings(settings, tmp_path, model_log_retention_days=3)
    root = s.root / "data" / "model_logs"
    expired = root / "2026-01-01"
    expired.mkdir(parents=True)
    (expired / "a.json").write_text("{}", encoding="utf-8")
    fresh = root / "2026-06-01"
    fresh.mkdir(parents=True)
    other = root / "not-a-day"
    other.mkdir(parents=True)

    summary = daily_model_log.cleanup(s, now=datetime(2026, 6, 2, tzinfo=timezone.utc))
    assert "2026-01-01" in summary["removed"]
    assert not expired.exists()
    # 未过期目录与名字不合约的目录都必须保留
    assert fresh.exists() and other.exists()


def test_cleanup_zero_days_means_disabled(settings, tmp_path):
    s = _settings(settings, tmp_path, model_log_retention_days=0)
    keep = s.root / "data" / "model_logs" / "2020-01-01"
    keep.mkdir(parents=True)
    summary = daily_model_log.cleanup(s)
    assert summary["skipped"] == "disabled"
    assert keep.exists()


def test_error_text_keeps_only_whitelisted_parts():
    """AF-R01：异常原文不落盘，只留类型名与固定模板里的状态码。"""
    assert daily_model_log.error_text(RuntimeError("Bearer sk-live-abcd rejected")) == "RuntimeError"
    assert daily_model_log.error_text(RuntimeError("模型服务返回 HTTP 401")) == "RuntimeError HTTP 401"
    assert daily_model_log.error_text(ValueError("模型服务返回 HTTP 500: key=abc")) == "ValueError"


def test_record_never_persists_secret_in_error(settings, tmp_path):
    s = _settings(settings, tmp_path)
    exc = RuntimeError("Bearer sk-live-SECRET123 rejected by upstream")
    path = daily_model_log.record(
        s, kind="distill_atomic", status="transport_error",
        error=daily_model_log.error_text(exc))
    text = path.read_text(encoding="utf-8")
    assert json.loads(text)["error"] == "RuntimeError"
    assert "SECRET123" not in text
