"""模型辅助起草提案的测试。

**全部使用 mock provider，不调用真实模型、不使用任何真实凭据。**

覆盖三条主线：

1. 草稿本身无副作用——生成草稿不创建提案、授权、作业，也不写事件；
2. 用户提交后才 pending，再人工确认才入队；
3. 用户改过的内容才是授权绑定的对象。
"""

from __future__ import annotations

import dataclasses
import http.server
import io
import json
import sqlite3
import threading
import urllib.error
from typing import Any

import pytest

from app.services import draft_provider, proposal_drafts
from app.services.draft_provider import (
    DraftPrompt,
    DraftProviderNotConfigured,
    DraftProviderTimeout,
    DraftProviderUnavailable,
    build_provider,
)
from app.services.tasks import TERMINAL_PHASES

GOOD_DRAFT: dict[str, Any] = {
    "goal": "把 README 补上安装步骤",
    "scope": "只改 README.md",
    "command_argv": [],
    "capabilities": ["read_project_files", "write_project_files"],
    "done_criteria": "README.md 中出现「安装」小节",
    "risk_notes": "无",
}


class FakeProvider:
    """替身适配器：返回预置文本，或抛出预置异常。"""

    model = "mock-drafter"

    def __init__(
        self,
        *,
        payload: Any = None,
        content: str | None = None,
        error: Exception | None = None,
    ) -> None:
        self._payload = payload
        self._content = content
        self._error = error
        self.calls = 0
        # 记下每次送出去的 prompt：截断与字符预算只能从"模型真正看到什么"来断言。
        self.prompts: list[str] = []

    def complete(self, prompt) -> str:  # noqa: ANN001 - 与 Protocol 一致即可
        self.calls += 1
        self.prompts.append(prompt.user)
        if self._error is not None:
            raise self._error
        if self._content is not None:
            return self._content
        return json.dumps(self._payload if self._payload is not None else GOOD_DRAFT, ensure_ascii=False)


def _use(monkeypatch, provider) -> None:
    """把服务层的适配器工厂换成替身。生产代码里没有这条路径。"""
    monkeypatch.setattr(proposal_drafts, "build_provider", lambda _settings: provider)


def _counts(settings) -> dict[str, int]:
    conn = sqlite3.connect(settings.db_path)
    try:
        return {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("proposals", "authorizations", "jobs", "events")
        }
    finally:
        conn.close()


def _draft(client, task, limit: int = 20):
    return client.post(
        f"/api/tasks/{task['id']}/proposal-drafts", json={"message_limit": limit}
    )


# ─────────────────────── 一、成功路径 ───────────────────────
def test_draft_success_returns_editable_form(client, task, monkeypatch):
    provider = FakeProvider(payload=GOOD_DRAFT)
    _use(monkeypatch, provider)

    response = _draft(client, task)
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["draft"]["goal"] == GOOD_DRAFT["goal"]
    assert body["draft"]["capabilities"] == ["read_project_files", "write_project_files"]
    assert body["model"] == "mock-drafter"
    assert body["input"]["task_id"] == task["id"]
    assert body["notes"], "必须告诉用户这份草稿不是提案"
    assert any("不是提案" in note or "尚未成为提案" in note for note in body["notes"])
    assert provider.calls == 1


def test_fenced_json_is_accepted(client, task, monkeypatch):
    """模型包一层 ```json 代码块是常见格式偏差，应当容忍。"""
    fenced = "```json\n" + json.dumps(GOOD_DRAFT, ensure_ascii=False) + "\n```"
    _use(monkeypatch, FakeProvider(content=fenced))

    response = _draft(client, task)
    assert response.status_code == 200, response.text
    assert response.json()["draft"]["goal"] == GOOD_DRAFT["goal"]


def test_messages_are_limited_by_request(client, task, monkeypatch):
    for index in range(5):
        assert (
            client.post(
                f"/api/tasks/{task['id']}/messages",
                json={"content": f"第 {index} 条讨论"},
            ).status_code
            == 201
        )

    _use(monkeypatch, FakeProvider(payload=GOOD_DRAFT))
    body = _draft(client, task, limit=3).json()
    assert body["input"]["message_count"] == 3
    assert body["input"]["message_limit"] == 3


# ─────────────────── 二、草稿没有副作用 ───────────────────
def test_draft_creates_nothing(client, task, settings, monkeypatch):
    """调用起草接口前后，库里的提案/授权/作业/事件数量必须完全一致。"""
    before = _counts(settings)
    _use(monkeypatch, FakeProvider(payload=GOOD_DRAFT))

    assert _draft(client, task).status_code == 200
    assert _counts(settings) == before

    detail = client.get(f"/api/tasks/{task['id']}").json()
    assert detail["proposals"] == []
    assert detail["latest_job"] is None
    assert detail["phase"] == "discussion"


def test_draft_then_submit_yields_pending_proposal(client, task, settings, monkeypatch):
    _use(monkeypatch, FakeProvider(payload=GOOD_DRAFT))
    draft = _draft(client, task).json()["draft"]

    # 用户真的点了「提交提案」才会建提案
    created = client.post(f"/api/tasks/{task['id']}/proposals", json=draft)
    assert created.status_code == 201, created.text
    proposal = created.json()

    assert proposal["status"] == "pending"
    assert proposal["version"] == 1
    assert proposal["job"] is None, "提交提案不等于执行"

    after = _counts(settings)
    assert after["proposals"] == 1
    assert after["jobs"] == 0, "提交提案不得创建作业"
    assert after["authorizations"] == 0, "提交提案不得创建授权"

    detail = client.get(f"/api/tasks/{task['id']}").json()
    assert detail["phase"] == "proposal"
    assert detail["latest_job"] is None


def test_submit_then_confirm_enqueues_job(client, task, monkeypatch):
    _use(monkeypatch, FakeProvider(payload=GOOD_DRAFT))
    draft = _draft(client, task).json()["draft"]
    proposal = client.post(f"/api/tasks/{task['id']}/proposals", json=draft).json()

    confirmed = client.post(f"/api/proposals/{proposal['id']}/confirm")
    assert confirmed.status_code == 200, confirmed.text
    body = confirmed.json()

    assert body["job"]["status"] == "queued"
    assert body["job"]["executor"] == "null", "开关未开时必须走 null 执行器"
    assert body["authorization"]["kind"] == "proposal_confirm"


# ──────────── 三、授权绑定的是用户改后的内容 ────────────
def test_edited_draft_binds_to_edited_content(client, task, monkeypatch):
    _use(monkeypatch, FakeProvider(payload=GOOD_DRAFT))
    draft = _draft(client, task).json()["draft"]

    # 用户直接提交模型原文 → 记下它的摘要
    original = client.post(f"/api/tasks/{task['id']}/proposals", json=draft).json()

    # 用户改了两处再提交
    edited = {**draft, "goal": "把 README 补上安装与卸载步骤", "risk_notes": "我改过目标"}
    changed = client.post(f"/api/tasks/{task['id']}/proposals", json=edited)
    assert changed.status_code == 201, changed.text
    proposal = changed.json()

    assert proposal["goal"] == "把 README 补上安装与卸载步骤"
    assert proposal["digest"] != original["digest"], "改过内容就必须是新摘要"
    assert proposal["version"] == 2

    # 旧版已失效，不能再被确认
    stale = client.post(f"/api/proposals/{original['id']}/confirm")
    assert stale.status_code == 409, stale.text

    # 授权绑定的是第 2 版（用户改后的那一版）
    confirmed = client.post(f"/api/proposals/{proposal['id']}/confirm").json()
    assert confirmed["authorization"]["proposal_version"] == 2
    assert confirmed["authorization"]["proposal_digest"] == proposal["digest"]


# ──────────────── 四、失败要清楚，且不静默 ────────────────
def test_not_configured_returns_503(client, task, monkeypatch):
    def _raise(_settings):
        raise DraftProviderNotConfigured(
            "提案起草模型尚未配置，缺少：AEVORA_DRAFTER_BASE_URL"
        )

    monkeypatch.setattr(proposal_drafts, "build_provider", _raise)

    response = _draft(client, task)
    assert response.status_code == 503, response.text
    error = response.json()["error"]
    assert error["code"] == "service_unavailable"
    assert "尚未配置" in error["message"]
    assert error["detail"]["configured"] is False


def test_build_provider_requires_all_three_settings(settings):
    """真实工厂：缺任意一项就抛，绝不回退到日常区配置。"""
    complete = dataclasses.replace(
        settings,
        drafter_base_url="https://api.example.com/v1",
        drafter_model="some-model",
        drafter_api_key="test-key-not-real",
    )
    # 三项齐全时可以构造（不发起任何请求）
    assert build_provider(complete).model == "some-model"

    for missing in ("drafter_base_url", "drafter_model", "drafter_api_key"):
        broken = dataclasses.replace(complete, **{missing: ""})
        with pytest.raises(DraftProviderNotConfigured) as excinfo:
            build_provider(broken)
        # 必须点名缺的是哪个环境变量，否则运维只能靠猜
        assert f"AEVORA_{missing.upper()}" in str(excinfo.value)
        assert "尚未配置" in str(excinfo.value)

    # 报错信息里绝不能出现凭证本身：用"配置齐全但地址非法"来触发异常，
    # 此时 api_key 已经传进来了，正好验证它不会跟着异常消息漏出去。
    bad_url = dataclasses.replace(
        complete, drafter_base_url="http://public.example.com/v1"
    )
    with pytest.raises(DraftProviderNotConfigured) as excinfo:
        build_provider(bad_url)
    assert "test-key-not-real" not in str(excinfo.value)


def test_timeout_returns_502(client, task, monkeypatch):
    _use(monkeypatch, FakeProvider(error=DraftProviderTimeout("草案模型在 60 秒内没有返回")))

    response = _draft(client, task)
    assert response.status_code == 502, response.text
    error = response.json()["error"]
    assert error["code"] == "model_provider_failed"
    assert error["detail"]["reason"] == "timeout"
    assert "没有丢失" in error["message"]


def test_unavailable_returns_502(client, task, monkeypatch):
    _use(monkeypatch, FakeProvider(error=DraftProviderUnavailable("无法连接草案模型服务")))
    response = _draft(client, task)
    assert response.status_code == 502
    assert response.json()["error"]["detail"]["reason"] == "unavailable"


@pytest.mark.parametrize(
    "content",
    [
        "这不是 JSON",
        "{",
        "[]",  # 合法 JSON 但不是对象
        json.dumps({"scope": "没有 goal"}, ensure_ascii=False),
    ],
)
def test_bad_output_returns_502(client, task, monkeypatch, content):
    _use(monkeypatch, FakeProvider(content=content))

    response = _draft(client, task)
    assert response.status_code == 502, response.text
    assert response.json()["error"]["detail"]["reason"] == "invalid_output"


def test_unknown_capability_rejected(client, task, monkeypatch):
    _use(
        monkeypatch,
        FakeProvider(payload={**GOOD_DRAFT, "capabilities": ["do_whatever_i_want"]}),
    )

    response = _draft(client, task)
    assert response.status_code == 502, response.text
    assert "do_whatever_i_want" in response.json()["error"]["message"]


@pytest.mark.parametrize(
    "capability",
    ["delete_files", "read_credentials", "network_access", "deploy", "privilege_escalation"],
)
def test_high_risk_capability_rejected(client, task, monkeypatch, capability):
    _use(
        monkeypatch,
        FakeProvider(payload={**GOOD_DRAFT, "capabilities": [capability]}),
    )

    response = _draft(client, task)
    assert response.status_code == 502, response.text
    message = response.json()["error"]["message"]
    assert "高风险" in message
    assert capability in message


def test_argv_without_capability_rejected(client, task, monkeypatch):
    _use(
        monkeypatch,
        FakeProvider(
            payload={
                **GOOD_DRAFT,
                "command_argv": ["/bin/echo", "hi"],
                "capabilities": ["read_project_files"],
            }
        ),
    )

    response = _draft(client, task)
    assert response.status_code == 502, response.text
    assert "run_project_command" in response.json()["error"]["message"]


def test_argv_too_many_items_rejected(client, task, monkeypatch):
    _use(
        monkeypatch,
        FakeProvider(
            payload={
                **GOOD_DRAFT,
                "command_argv": ["x"] * 65,
                "capabilities": ["run_project_command"],
            }
        ),
    )

    response = _draft(client, task)
    assert response.status_code == 502
    assert "64" in response.json()["error"]["message"]


def test_goal_too_long_rejected(client, task, monkeypatch):
    _use(monkeypatch, FakeProvider(payload={**GOOD_DRAFT, "goal": "长" * 8001}))

    response = _draft(client, task)
    assert response.status_code == 502
    assert "goal" in response.json()["error"]["message"]


def test_rejected_draft_leaves_no_trace(client, task, settings, monkeypatch):
    """被拒绝的草稿同样不能留下任何记录。"""
    before = _counts(settings)
    _use(monkeypatch, FakeProvider(payload={**GOOD_DRAFT, "capabilities": ["delete_files"]}))

    assert _draft(client, task).status_code == 502
    assert _counts(settings) == before


# ──────────── 五、前置检查：不浪费一次模型调用 ────────────
def test_busy_job_blocks_draft_without_calling_model(client, task, monkeypatch):
    _use(monkeypatch, FakeProvider(payload=GOOD_DRAFT))
    draft = _draft(client, task).json()["draft"]
    proposal = client.post(f"/api/tasks/{task['id']}/proposals", json=draft).json()
    assert client.post(f"/api/proposals/{proposal['id']}/confirm").status_code == 200

    provider = FakeProvider(payload=GOOD_DRAFT)
    _use(monkeypatch, provider)

    response = _draft(client, task)
    assert response.status_code == 409, response.text
    assert provider.calls == 0, "有进行中作业时不该白花一次模型调用"


def test_finished_task_blocks_draft_without_calling_model(client, task, settings, monkeypatch):
    conn = sqlite3.connect(settings.db_path)
    conn.execute("UPDATE tasks SET phase = 'accepted' WHERE id = ?", (task["id"],))
    conn.commit()
    conn.close()

    provider = FakeProvider(payload=GOOD_DRAFT)
    _use(monkeypatch, provider)

    response = _draft(client, task)
    assert response.status_code == 409, response.text
    assert provider.calls == 0


# ───── 五之二、终态判定：起草与手动提交必须共用同一套定义 ─────
def _set_phase(settings, task_id: str, phase: str) -> None:
    conn = sqlite3.connect(settings.db_path)
    conn.execute("UPDATE tasks SET phase = ? WHERE id = ?", (phase, task_id))
    conn.commit()
    conn.close()


@pytest.mark.parametrize("phase", sorted(TERMINAL_PHASES))
def test_terminal_phase_blocks_both_entries(
    client, task, settings, monkeypatch, phase
):
    """终态下：起草 409，手动提交同样 409。

    旧实现里起草自带一份终态清单，与 ``create_proposal`` 用的那份不是一个，
    于是同一个任务状态在两个入口给出相反答案。
    """
    _set_phase(settings, task["id"], phase)
    provider = FakeProvider(payload=GOOD_DRAFT)
    _use(monkeypatch, provider)

    draft = _draft(client, task)
    assert draft.status_code == 409, draft.text
    assert provider.calls == 0, "终态下不该白花一次模型调用"

    submitted = client.post(f"/api/tasks/{task['id']}/proposals", json=GOOD_DRAFT)
    assert submitted.status_code == 409, submitted.text


def test_failed_task_stays_retryable_in_both_entries(client, task, settings, monkeypatch):
    """``failed`` = 某次执行失败，不是任务关闭：起草与提交都必须放行。

    这条盯的是产品决定本身。若哪天把 ``failed`` 判为终态，这里会先红，
    提醒改的人同步两个入口的语义，而不是只改一处。
    """
    assert "failed" not in TERMINAL_PHASES, (
        "failed 已被判为终态：请同时确认提交侧也拒绝，并更新本测试与 docs/03"
    )
    _set_phase(settings, task["id"], "failed")

    _use(monkeypatch, FakeProvider(payload=GOOD_DRAFT))
    draft = _draft(client, task)
    assert draft.status_code == 200, draft.text

    created = client.post(f"/api/tasks/{task['id']}/proposals", json=draft.json()["draft"])
    assert created.status_code == 201, created.text
    assert created.json()["status"] == "pending"


# ─────────── 六、真实 HTTP 适配层（本地桩服务，不连外网） ───────────
# 上面所有用例都把 provider 换成了替身，等于**绕过了整个 HTTP 层**：
# 端点拼接、请求头、响应解析、超时归一都没被测到。这一组用一个跑在
# 127.0.0.1 随机端口的假 OpenAI 服务补上，仍然不碰任何真实模型。


class _StubHandler(http.server.BaseHTTPRequestHandler):
    """最小 OpenAI 兼容服务：记录收到的请求，返回固定内容。"""

    received: list[dict[str, Any]] = []
    status = 200
    body_text = ""

    def do_POST(self) -> None:  # noqa: N802 - 基类要求这个名字
        length = int(self.headers.get("content-length", "0") or "0")
        raw = self.rfile.read(length)
        type(self).received.append(
            {
                "path": self.path,
                "authorization": self.headers.get("authorization"),
                "body": json.loads(raw.decode("utf-8")),
            }
        )
        payload = type(self).body_text.encode("utf-8")
        self.send_response(type(self).status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args) -> None:  # 静音，别把测试输出弄脏
        return


@pytest.fixture()
def stub_server():
    _StubHandler.received = []
    _StubHandler.status = 200
    _StubHandler.body_text = json.dumps(
        {"choices": [{"message": {"content": json.dumps(GOOD_DRAFT, ensure_ascii=False)}}]},
        ensure_ascii=False,
    )
    server = http.server.HTTPServer(("127.0.0.1", 0), _StubHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, _StubHandler
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _local_provider(settings, server, *, api_key="test-key-not-real"):
    port = server.server_address[1]
    return build_provider(
        dataclasses.replace(
            settings,
            drafter_base_url=f"http://127.0.0.1:{port}/v1",
            drafter_model="stub-model",
            drafter_api_key=api_key,
        )
    )


def test_http_provider_sends_expected_request_and_parses_response(settings, stub_server):
    server, handler = stub_server
    provider = _local_provider(settings, server)

    content = provider.complete(DraftPrompt(system="SYS", user="USR"))
    assert json.loads(content)["goal"] == GOOD_DRAFT["goal"]

    assert len(handler.received) == 1
    sent = handler.received[0]
    assert sent["path"] == "/v1/chat/completions", "端点必须由 base_url 正确派生"
    assert sent["authorization"] == "Bearer test-key-not-real"
    assert sent["body"]["model"] == "stub-model"
    assert [m["role"] for m in sent["body"]["messages"]] == ["system", "user"]
    assert sent["body"]["messages"][1]["content"] == "USR"


def test_http_provider_maps_500_to_unavailable_without_echoing_body(settings, stub_server):
    server, handler = stub_server
    handler.status = 500
    handler.body_text = "SECRET_UPSTREAM_ECHO"
    provider = _local_provider(settings, server)

    with pytest.raises(DraftProviderUnavailable) as excinfo:
        provider.complete(DraftPrompt(system="S", user="U"))
    assert "500" in str(excinfo.value)
    # 上游报错体可能回显请求内容，绝不能原样带出来
    assert "SECRET_UPSTREAM_ECHO" not in str(excinfo.value)


def test_http_provider_rejects_non_json_body(settings, stub_server):
    server, handler = stub_server
    handler.body_text = "<html>not json</html>"
    provider = _local_provider(settings, server)

    with pytest.raises(DraftProviderUnavailable):
        provider.complete(DraftPrompt(system="S", user="U"))


def test_http_provider_connection_failure_is_classified(settings):
    """连不上时必须是 502 语义，不能变成 500 或静默成功。

    9/tcp 通常无监听，连接会被立即拒绝，所以这个用例不依赖外网、
    也不会真的连到任何服务。
    """
    provider = build_provider(
        dataclasses.replace(
            settings,
            drafter_base_url="http://127.0.0.1:9/v1",
            drafter_model="stub-model",
            drafter_api_key="test-key-not-real",
        )
    )

    with pytest.raises((DraftProviderUnavailable, DraftProviderTimeout)):
        provider.complete(DraftPrompt(system="S", user="U"))


# ─────── 七、上下文预算：截断 / 总预算 / 请求参数边界 ───────
# 这三个数字（单条上限 / 总预算 / message_limit 上限）直接决定模型看到多少
# 输入、每次调用花多少钱。之前只有代码没有断言：改坏了测试照样全绿，而这类
# 改动不会报错，只会让 prompt 悄悄变长或变短。


def test_single_long_message_is_truncated_with_marker(client, task, monkeypatch):
    """单条超长消息只保留前 2000 字符，并带可辨认的截断标记。"""
    long_text = "A" * 2500
    created = client.post(f"/api/tasks/{task['id']}/messages", json={"content": long_text})
    assert created.status_code == 201, created.text

    provider = FakeProvider(payload=GOOD_DRAFT)
    _use(monkeypatch, provider)
    assert _draft(client, task).status_code == 200

    prompt = provider.prompts[0]
    clipped = "A" * proposal_drafts.MAX_CHARS_PER_MESSAGE
    assert clipped + proposal_drafts.TRUNCATION_MARKER in prompt, (
        "截断处必须有标记，否则看 prompt 的人不知道内容被切过"
    )
    assert clipped + "A" not in prompt, "第 2001 个字符不该出现在 prompt 里"


def test_total_budget_drops_earliest_messages(client, task, monkeypatch):
    """超预算时保最近的、丢最早的。

    裁剪方向错了不会报错，只会让模型对着过期的讨论起草——所以用"哪条在、
    哪条不在"来断言，而不是只断言条数。
    """
    count, size = 30, 1500
    for index in range(count):
        # 定长消息，便于直接算出能留下几条；前缀用于在 prompt 里定位。
        content = f"M{index:02d}" + "x" * (size - 4)
        created = client.post(f"/api/tasks/{task['id']}/messages", json={"content": content})
        assert created.status_code == 201, created.text

    provider = FakeProvider(payload=GOOD_DRAFT)
    _use(monkeypatch, provider)
    body = _draft(client, task, limit=50).json()

    keep = proposal_drafts.MAX_TOTAL_MESSAGE_CHARS // size  # 20000 // 1500 = 13
    assert body["input"]["message_count"] == keep

    prompt = provider.prompts[0]
    assert f"M{count - 1:02d}" in prompt, "最新一条必须在"
    assert f"M{count - keep:02d}" in prompt, "保留窗口里最早的一条也必须在"
    assert f"M{count - keep - 1:02d}" not in prompt, "刚好装不下的那条必须被丢掉"


def test_budget_counts_truncation_marker(client, task, monkeypatch):
    """总预算按**截断后**的长度累计（含标记），不是按原文 2000 算。

    漏算标记时，12 条各 2500 字符会被判成 2000×10 = 20000「刚好够」，
    实际拼进 prompt 的是 20060，超预算 60 字符。预算的意义就在于它是上限，
    「差不多」等于失效。

    注意消息必须**超过** 2000 字符才会被截断：正好 2000 字符原样保留、不带标记。
    """
    for _ in range(12):
        created = client.post(
            f"/api/tasks/{task['id']}/messages", json={"content": "B" * 2500}
        )
        assert created.status_code == 201, created.text

    provider = FakeProvider(payload=GOOD_DRAFT)
    _use(monkeypatch, provider)
    body = _draft(client, task, limit=50).json()

    marker = proposal_drafts.TRUNCATION_MARKER
    per_message = proposal_drafts.MAX_CHARS_PER_MESSAGE + len(marker)  # 2006
    keep = proposal_drafts.MAX_TOTAL_MESSAGE_CHARS // per_message  # 9（不是 10）
    assert body["input"]["message_count"] == keep

    prompt = provider.prompts[0]
    assert prompt.count("B") == proposal_drafts.MAX_CHARS_PER_MESSAGE * keep
    assert prompt.count(marker) == keep
    assert per_message * keep <= proposal_drafts.MAX_TOTAL_MESSAGE_CHARS


@pytest.mark.parametrize("limit", [0, -1, 51, 1000])
def test_message_limit_out_of_range_is_rejected(client, task, monkeypatch, limit):
    """越界直接 422，不静默夹到边界值——夹了用户就不知道自己设的值没生效。"""
    provider = FakeProvider(payload=GOOD_DRAFT)
    _use(monkeypatch, provider)

    response = client.post(
        f"/api/tasks/{task['id']}/proposal-drafts", json={"message_limit": limit}
    )
    assert response.status_code == 422, response.text
    assert provider.calls == 0, "参数不合规时不得白花一次模型调用"


# ─────── 八、请求面：未知字段必须拒 ───────
def test_unknown_request_fields_are_rejected(client, task, monkeypatch):
    """未知字段 422，不静默忽略。

    ``{"limit": 5}`` 以前会被当成「没传 message_limit」，按默认 20 跑，用户
    看不到任何报错；``{"goal": "..."}`` 以前会被悄悄忽略，于是「本接口不接收
    预填字段」只靠「多传也没人读」成立。现在由服务端真的拒。
    """
    provider = FakeProvider(payload=GOOD_DRAFT)
    _use(monkeypatch, provider)

    for payload in (
        {"message_limit": 5, "limit": 5},
        {"message_limit": 5, "goal": "让模型照着这段写"},
        {"message_limit": 5, "capabilities": ["write_project_files"]},
    ):
        response = client.post(f"/api/tasks/{task['id']}/proposal-drafts", json=payload)
        assert response.status_code == 422, (payload, response.text)
    assert provider.calls == 0


# ─────── 九、资源与凭据：关响应体、抹掉 repr 里的密钥 ───────
def test_http_error_response_body_is_closed():
    """``HTTPError`` 自带未读响应体；翻成对外异常时必须 close。

    不 close 时 socket 要等 GC 才回收，上游持续报错（key 错、5xx、限流）
    就会攒连接、吃满本机 fd。这里直接断言传进去的 fp 已关闭，不依赖回收时机。
    """
    raw = io.BytesIO(b"SECRET_UPSTREAM_ECHO")
    exc = urllib.error.HTTPError(
        "http://127.0.0.1/v1/chat/completions", 502, "Bad Gateway", {}, raw
    )
    assert raw.closed is False

    converted = draft_provider._convert_http_error(exc)

    assert raw.closed is True, "响应体必须被显式关闭"
    assert "502" in str(converted)
    assert "SECRET_UPSTREAM_ECHO" not in str(converted), "报错体可能回显请求内容，不得带出"


def test_settings_repr_never_contains_secrets(settings):
    """``repr(settings)`` 不得包含 API key 与 API token。

    这两项以前在 repr 里是明文。全仓目前没人打印 settings，但这条防线不能靠
    「没人这么写」维持：一次 ``log.debug("%r", settings)`` 就进了 journal，
    而 journal 长期留存、还能被整段导出。
    """
    sensitive = dataclasses.replace(
        settings,
        api_token="token-SECRET-must-not-leak",
        drafter_api_key="sk-SECRET-must-not-leak",
    )

    for text in (repr(sensitive), str(sensitive), f"{sensitive}"):
        assert "SECRET" not in text, f"凭据泄露到表示形式里：{text}"

    # 非敏感字段仍要能看到，否则排查配置时什么都看不见
    assert "db_path=" in repr(sensitive)
    assert "drafter_model=" in repr(sensitive)
