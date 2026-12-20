"""夜间规划正文核读。真实临时库、真实摘要文件、替身模型。"""
from contextlib import closing
from dataclasses import replace
import json

import pytest
from app.db import connect
from app.errors import Conflict, InvalidRequest
from app.services import daily_digest_store as store
from app.services import daily_nightly_planning as plan
from app.services import memory_prompts
from test_daily_nightly_planning import _persona, _domain, _run, _atomic, _topic


@pytest.fixture
def case(isolated_settings, monkeypatch):
    with closing(connect(isolated_settings.db_path)) as c:
        _persona(c)
        _domain(c)
        _run(c)
        _atomic(c, content="召回优化后错配减少")
    monkeypatch.setattr(plan, "_embed_text", lambda *a: None)
    return isolated_settings


def digest(s, tid="old", body="召回优化此前有误。", *, pid="p1", did="d1"):
    rid = "rev-" + tid
    path = store._digest_path(pid, tid, rid)
    sha = store._write_digest_file(s, path, body)
    with closing(connect(s.db_path)) as c:
        _topic(c, pid, did, tid, "往事" + tid)
        c.execute("INSERT INTO daily_topic_digests(id,persona_id,topic_id,current_revision_id,status,"
                  "created_at,updated_at) VALUES(?,?,?,NULL,'ok','now','now')", ("dg-"+tid, pid, tid))
        c.execute("INSERT INTO daily_topic_digest_revisions(id,digest_id,persona_id,topic_id,"
                  "revision_no,title,relative_path,sha256,body_chars,state,model_role,prompt_version,created_at)"
                  " VALUES(?,?,?,?,1,'往事',?,?,?,'current','topic_digest','v1','now')",
                  (rid, "dg-"+tid, pid, tid, path, sha, len(body)))
        c.execute("UPDATE daily_topic_digests SET current_revision_id=? WHERE topic_id=?", (rid, tid))


def inspect(s, review, **kwargs):
    return plan.inspect_domain(s, "p1", "run1", "work", review=review, **kwargs)


def save(s, review, **kwargs):
    return plan.save_domain_plan(s, "p1", "run1", "work", review=review, **kwargs)


def test_real_loop_finds_old_body_and_reads_once(case, monkeypatch):
    body = "早年的记录。" * 150 + "\n召回优化初期误差很大。\n后来更正，误差已降低。"
    digest(case, body=body)
    with closing(connect(case.db_path)) as c:
        c.execute("UPDATE daily_topics SET updated_at='1999' WHERE id='old'")
        for i in range(41):
            _topic(c, tid=f"new{i}", name=f"新话题{i}")
    calls = []
    def request(profile, messages):
        last = json.loads(messages[-1]["content"])
        calls.append(last)
        tool, args = "inspect_domain", {"domain": "work"}
        if len(calls) == 1:
            assert "topic_candidates" in messages[0]["content"]
        elif len(calls) == 2:
            assert "old" not in {t["topic_id"] for t in last["existing_topics"]}
            candidate, = last["topic_candidates"]
            assert candidate["topic_id"] == "old" and candidate["truncated"]
            assert "后来更正" in candidate["excerpt"] and len(candidate["excerpt"]) <= 600
            args["topic_id"] = "old"
        elif len(calls) == 3:
            assert last["body"] == body
            args["topic_id"] = "old"
        elif len(calls) == 4:
            assert "一次" in last["error"]
            tool = "save_domain_plan"
            args["assign_to_existing"] = [{"topic_id": "old", "atomic_ids": ["m1"]}]
        else:
            assert len(last["saved_plan_items"]) == 1
            tool, args = "finish_nightly_planning", {}
        return json.dumps({"tool": tool, "arguments": args})
    monkeypatch.setattr(plan, "_request", request)
    monkeypatch.setattr(plan, "get_chat_profile", lambda *a: {})
    plan.plan_step1(case, "p1", "run1", "token")
    with closing(connect(case.db_path)) as c:
        row = c.execute("SELECT action,target_topic_id,base_digest_revision_id FROM daily_nightly_plan_items").fetchone()
        assert tuple(row) == ("assign_existing", "old", "rev-old")
        assert json.loads(c.execute("SELECT inspected_snapshot_json FROM daily_nightly_runs").fetchone()[0]) == {"m1": "r1"}


def test_new_title_needs_supplement_before_any_write(case):
    digest(case, body="白桦林的冬季散步")
    review = plan.TopicReview()
    assert not inspect(case, review)["topic_candidates"]
    proposal = [{"title": "白桦林近况", "atomic_ids": ["m1"]}]
    result = save(case, review, new_topics=proposal)
    assert result["review_required"] and result["topic_candidates"][0]["topic_id"] == "old"
    with closing(connect(case.db_path)) as c:
        assert not c.execute("SELECT 1 FROM daily_nightly_plan_items").fetchone()
    # 独立经历仍允许新建，不能按词面自动归并。
    assert save(case, review, new_topics=proposal)["saved_plan_items"]


def test_private_foreign_locked_and_bad_hash_never_exposed(case):
    with closing(connect(case.db_path)) as c:
        _domain(c, did="private", skey="private", name="私密")
        _persona(c, "p2")
        _domain(c, "p2", did="foreign")
    digest(case, "secret", did="private")
    digest(case, "other", did="foreign", pid="p2")
    digest(case, "locked")
    digest(case, "broken")
    with closing(connect(case.db_path)) as c:
        c.execute("UPDATE daily_topics SET nightly_locked=1 WHERE id='locked'")
        c.execute("UPDATE daily_topic_digest_revisions SET sha256=? WHERE topic_id='broken'", ("0"*64,))
    review = plan.TopicReview()
    result = inspect(case, review)
    assert result["incomplete"] and not result["topic_candidates"]
    for tid in ("secret", "other", "locked", "broken"):
        with pytest.raises(InvalidRequest):
            inspect(case, review, topic_id=tid)


def test_changed_version_rejects_expand_and_save(case):
    digest(case)
    review = plan.TopicReview()
    inspect(case, review)
    with closing(connect(case.db_path)) as c:
        c.execute("UPDATE daily_topic_digests SET current_revision_id=NULL")
    with pytest.raises(Conflict):
        inspect(case, review, topic_id="old")
    with pytest.raises(Conflict):
        save(case, review, assign_to_existing=[{"topic_id": "old", "atomic_ids": ["m1"]}])
    with closing(connect(case.db_path)) as c:
        assert not c.execute("SELECT 1 FROM daily_nightly_plan_items").fetchone()


def test_preview_and_expansion_budgets(case):
    for i in range(5):
        digest(case, str(i), "召回优化。" * 180)
    review = plan.TopicReview()
    cards = inspect(case, review)["topic_candidates"]
    assert len(cards) == 3 and sum(len(c["excerpt"]) for c in cards) <= 1800
    expanded = inspect(replace(case, topic_digest_body_chars=700), review, topic_id=cards[0]["topic_id"])
    assert len(expanded["body"]) == 700 and expanded["truncated"]


def test_prompt_defaults_and_custom_protocol():
    assert "更正写回原主题" in memory_prompts.builtin("nightly_plan").body
    assert "压缩失去意义" in memory_prompts.builtin("nightly_digest").body
    custom = memory_prompts.Snapshot("nightly_plan", "自定义内容", "v")
    assert custom.render().startswith("自定义内容") and "review_required" in custom.render()


def test_unseen_assignment_requests_review_before_save(case):
    digest(case, body="无关文本")
    review = plan.TopicReview()
    assert not inspect(case, review)["topic_candidates"]
    assign = [{"topic_id": "old", "atomic_ids": ["m1"]}]
    first = save(case, review, assign_to_existing=assign)
    assert first["topic_candidates"][0]["excerpt"] == "无关文本"
    assert first["saved_plan_items"] == []
    assert save(case, review, assign_to_existing=assign)["saved_plan_items"]


def test_alias_scope_and_title_match_without_vectors(case):
    for tid in ("alias", "scope", "title"):
        digest(case, tid, body="之前的约定")
    with closing(connect(case.db_path)) as c:
        c.execute("UPDATE daily_topics SET aliases_json=? WHERE id='alias'", (json.dumps(["召回"]),))
        c.execute("UPDATE daily_topics SET scope_desc='错配' WHERE id='scope'")
        c.execute("UPDATE daily_topics SET name='优化' WHERE id='title'")
    review = plan.TopicReview()
    assert {r["topic_id"] for r in inspect(case, review)["topic_candidates"]} == {"alias", "scope", "title"}


def test_ordinary_continuation_needs_no_extra_call(case, monkeypatch):
    digest(case)
    intents = iter([
        ("inspect_domain", {"domain": "work"}),
        ("save_domain_plan", {"domain": "work", "assign_to_existing": [{"topic_id": "old", "atomic_ids": ["m1"]}]}),
        ("finish_nightly_planning", {"note": "完成"}),
    ])
    def request(profile, messages):
        tool, args = next(intents)
        if tool == "finish_nightly_planning":
            assert json.loads(messages[-1]["content"])["saved_plan_items"]
        return json.dumps({"tool": tool, "arguments": args})
    monkeypatch.setattr(plan, "_request", request)
    monkeypatch.setattr(plan, "get_chat_profile", lambda *a: {})
    assert plan.plan_step1(case, "p1", "run1", "token")["steps"] == 3


def test_vector_only_match_includes_body_and_preserves_receipt(case, monkeypatch):
    digest(case, body="门前有两棵树")
    with closing(connect(case.db_path)) as c:
        c.execute("UPDATE daily_topics SET topic_embedding='[1,0]' WHERE id='old'")
    monkeypatch.setattr(plan, "_embed_text", lambda *a: [[1, 0]])
    review = plan.TopicReview()
    assert not inspect(case, review)["topic_candidates"]
    result = save(case, review, new_topics=[{"title": "寻找前情", "atomic_ids": ["m1"]}])
    assert result["topic_candidates"][0]["excerpt"] == "门前有两棵树"
    assert result["dup_candidates"][0]["proposal_sha256"]
    assert result["saved_plan_items"] == []
    assert inspect(case, review, topic_id="old")["body"] == "门前有两棵树"


def test_bad_assignment_cannot_be_saved_or_unlock_expansion(case):
    digest(case)
    with closing(connect(case.db_path)) as c:
        c.execute("UPDATE daily_topic_digest_revisions SET sha256=?", ("0"*64,))
    review = plan.TopicReview()
    inspect(case, review)
    with pytest.raises(Conflict, match="不可核验"):
        save(case, review, assign_to_existing=[{"topic_id": "old", "atomic_ids": ["m1"]}])
    with pytest.raises(InvalidRequest):
        inspect(case, review, topic_id="old")


def test_each_proposal_rechecks_its_own_materials(case):
    for i in range(3):
        digest(case, str(i), "召回优化后错配减少")
    digest(case, "far", "荷塘月色")
    with closing(connect(case.db_path)) as c:
        _atomic(c, mid="m2", rev="r2", content="荷塘")
    review = plan.TopicReview()
    assert "far" not in {t["topic_id"] for t in inspect(case, review)["topic_candidates"]}
    result = save(case, review, new_topics=[{"title": "检索", "atomic_ids": ["m1"]},
                                            {"title": "那一夜", "atomic_ids": ["m2"]}])
    assert result["review_required"] and result["topic_candidates"][0]["topic_id"] == "far"
    with closing(connect(case.db_path)) as c:
        assert c.execute("SELECT count(*) FROM daily_nightly_plan_items").fetchone()[0] == 0
