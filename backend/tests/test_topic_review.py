"""Real digest files, review scheduler, derived indexes and atomic rollback."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import math

import pytest
from app.clock import iso_utc
from app.db import connect
from app.errors import Conflict
from app.services import daily_nightly as nightly, daily_nightly_execution as execution
from app.services import daily_topic_review as review, daily_topic_review_selection as selection
from app.services import daily_topic_review_publish as publication, daily_digest_reads as reads
from app.services import daily_recall_index as index, daily_recall_retrieval as retrieval
from test_daily_nightly_planning import _atomic, _domain, _persona
from test_daily_nightly_candidates import digest

NOW = datetime(2026, 12, 15, 5, 15, tzinfo=timezone.utc)
BODY = "最初我们为记忆召回反复调整了权重，后来检索变得更稳定。"


@pytest.fixture
def env(isolated_settings, monkeypatch):
    settings = replace(isolated_settings, nightly_consolidation_enabled=True)
    with closing(connect(settings.db_path)) as c:
        _persona(c)
        _domain(c)
    monkeypatch.setattr(review, "utcnow", lambda: NOW)
    monkeypatch.setattr(nightly, "_now_local", lambda s: NOW)
    monkeypatch.setattr(review, "get_chat_profile", lambda *a: {})
    monkeypatch.setattr(index, "_embedding_model_id", lambda s: "")
    monkeypatch.setattr(execution, "_request", lambda *a: pytest.fail("unexpected model call"))
    return settings


def add(s, tid, body=BODY, *, age=1, recalled=None, did="d1"):
    digest(s, tid, body, did=did)
    when = iso_utc(NOW-timedelta(days=age))
    with closing(connect(s.db_path)) as c:
        mid, rid, rev = "m-"+tid, "a-"+tid, "rev-"+tid
        _atomic(c, did=did, mid=mid, rev=rid, triage="assigned", content=body[:50])
        c.execute("UPDATE daily_atomic_memories SET topic_id=?,absorbed_in_revision=? WHERE id=?", (tid, rev, mid))
        execution._write_atomic_source(c, rev, "p1", tid, mid, rid, "cited", None, "", when)
        c.execute("UPDATE daily_topics SET updated_at=? WHERE id=?", (when, tid))
        c.execute("UPDATE daily_topic_digests SET updated_at=? WHERE topic_id=?", (when, tid))
        c.execute("UPDATE daily_topic_digest_revisions SET created_at=?,body_chars=?,edit_actor='nightly' "
                  "WHERE id=?", (when, len(body), rev))
        if recalled is not None:
            c.execute("INSERT INTO daily_recall_state(persona_id,source_kind,entity_id,revision_id,"
                      "last_recalled_at,recall_count,updated_at) VALUES('p1','topic_digest',?,?,?,1,?)",
                      ("dg-"+tid, rev, iso_utc(NOW-timedelta(days=recalled)), when))


def groups(s, now=NOW):
    with closing(connect(s.db_path)) as c:
        return selection.select_groups(c, s, "p1", now)


def run(s, now=NOW):
    return review.run_due(s, "p1", now)


def receipts(s):
    with closing(connect(s.db_path)) as c:
        return [json.loads(r[0]) for r in c.execute("SELECT results_json FROM daily_topic_reviews ORDER BY review_date")]


def decision(action="merge", ids=("a", "b"), body="我们逐步改善记忆召回，检索变得稳定了。"):
    return dict(action=action, topic_ids=list(ids), evidence={i: BODY[:9] for i in ids}, body=body)


def test_zero_pending_same_week_and_undo(env, monkeypatch):
    add(env, "a")
    add(env, "b")
    calls = []
    def respond(profile, messages):
        calls.append(json.loads(messages[-1]["content"]))
        return json.dumps(decision())
    monkeypatch.setattr(execution, "_request", respond)
    daily = nightly.run_nightly_round(env)["rounds"][0]
    assert daily["decision"]["reason"] == "zero_pending"
    result = daily["topic_review"]
    entry, = receipts(env)[0]
    assert result["status"] == "completed" and entry["action"] == "merge"
    assert len(calls) == 1 and [t["body"] for t in calls[0]["topics"]] == [BODY, BODY]
    assert run(env, NOW+timedelta(days=6)) is None
    with closing(connect(env.db_path)) as c:
        snapshot = retrieval.load_snapshot(c, env, persona_id="p1")
        assert [s["topic_id"] for s in snapshot["sources"] if s["source_kind"] == "topic_digest"] == ["a"]
        assert c.execute("SELECT topic_id FROM daily_atomic_memories WHERE id='m-b'").fetchone()[0] == "a"
        assert c.execute("SELECT COUNT(*) FROM daily_topic_digest_atomic_sources WHERE digest_revision_id=?",
                         (entry["output"],)).fetchone()[0] == 2
        assert c.execute("SELECT count(*) FROM daily_recall_fts WHERE revision_id=?", (entry["output"],)).fetchone()[0]
    assert reads.read_digest_revision(env, "p1", "b")["body"] == BODY
    assert reads.read_digest_revision(env, "p1", "a", revision_id="rev-a")["body"] == BODY
    restored = publication.undo(env, "p1", result["run_id"], entry["output"])
    assert set(restored) == {"a", "b"}
    with closing(connect(env.db_path)) as c:
        assert c.execute("SELECT count(*) FROM daily_topics WHERE status='active'").fetchone()[0] == 2
        assert c.execute("SELECT topic_id FROM daily_atomic_memories WHERE id='m-b'").fetchone()[0] == "b"
        assert c.execute("SELECT count(*) FROM daily_recall_passages WHERE state='active'").fetchone()[0] == 2
    with pytest.raises(Conflict):
        publication.undo(env, "p1", result["run_id"], entry["output"])


@pytest.mark.parametrize("age,hit,idle", [(60,None,True),(59,None,False),(94,59,False),(94,60,True),(5,90,False)])
def test_activity_uses_later_time(env, age, hit, idle):
    add(env, "a", age=age, recalled=hit)
    assert bool(groups(env)) == idle


@pytest.mark.parametrize("size,expected", [(3200,False),(3201,True)])
def test_long_strict_boundary(env, size, expected):
    add(env, "a", "字"*size)
    assert bool(groups(env)) == expected


def vector(s, tid, cosine, *, model="unit", recipe="r1"):
    with closing(connect(s.db_path)) as c:
        c.execute("INSERT INTO daily_recall_passages(id,persona_id,source_kind,topic_id,digest_id,entity_id,"
                  "revision_id,paragraph_no,char_start,char_end,parser_version,generation,body_sha256,passage_sha256,"
                  "content,created_at) SELECT ?,'p1','topic_digest',topic_id,digest_id,digest_id,id,1,0,10,?,1,"
                  "sha256,sha256,'test','now' FROM daily_topic_digest_revisions WHERE topic_id=?",
                  ("pass-"+tid,index.PARSER_VERSION,tid))
        sha = c.execute("SELECT sha256 FROM daily_topic_digest_revisions WHERE topic_id=?", (tid,)).fetchone()[0]
        index.store_passage_vector(c, passage_id="pass-"+tid, model=model,
            vector=[cosine,math.sqrt(1-cosine**2)], passage_sha=sha, recipe_version=recipe, created_at="now")


@pytest.mark.parametrize("similarity,age,long,expected", [
    (.801,1,False,["a","b"]), (.799,1,False,[]),
    (.781,61,False,["a","b"]), (.779,61,False,["a"]),
    (.851,1,True,["a","b"]), (.849,1,True,["a"])])
def test_similarity_thresholds_for_all_triggers(env, monkeypatch, similarity, age, long, expected):
    monkeypatch.setattr(index, "_embedding_model_id", lambda s: "unit")
    add(env, "a", "字"*3300 if long else BODY, age=age)
    add(env, "b", "荷塘边的榕树和蝉鸣。")
    vector(env, "a", 1)
    vector(env, "b", similarity)
    assert [t["id"] for _, group in groups(env) for t in group] == expected


def test_foreign_model_and_recipe_do_not_match(env, monkeypatch):
    monkeypatch.setattr(index, "_embedding_model_id", lambda s: "unit")
    add(env, "a", age=62)
    add(env, "b", "荷塘边的榕树和蝉鸣。")
    add(env, "c", "山上吹风。")
    vector(env, "a", 1)
    vector(env, "b", 1, model="old")
    vector(env, "c", 1, recipe="r0")
    assert [t["id"] for _, group in groups(env) for t in group] == ["a"]


def test_never_review_private_locked_manual_or_unrelated_domains(env):
    with closing(connect(env.db_path)) as c:
        _domain(c, did="secret", skey="private", name="私密")
        _domain(c, did="other", skey="life", name="生活")
    add(env, "normal")
    add(env, "private", did="secret", age=100)
    add(env, "other", did="other")
    add(env, "locked")
    add(env, "manual")
    with closing(connect(env.db_path)) as c:
        c.execute("UPDATE daily_topics SET nightly_locked=1 WHERE id='locked'")
        c.execute("UPDATE daily_topic_digest_revisions SET edit_actor='owner' WHERE topic_id='manual'")
    assert not groups(env)
    assert run(env)["reviewed"] == 0


def test_group_limits_no_repeat(env, monkeypatch):
    for i in range(13):
        add(env, f"t{i:02}")
    monkeypatch.setattr(review, "_decide", lambda *a: {"action":"keep"})
    assert run(env)["reviewed"] == 3
    done = receipts(env)[0]
    assert all(len(r["versions"]) <= 4 for r in done)
    assert len(set().union(*(r["versions"].keys() for r in done))) == sum(len(r["versions"]) for r in done)
    assert not {tuple(sorted(r["versions"])) for r in done} & {tuple(sorted(t["id"] for t in g)) for _,g in groups(env)}


def test_single_distill_then_no_repeat(env, monkeypatch):
    add(env, "a", age=61)
    monkeypatch.setattr(review, "_decide", lambda *a: decision("distill", ["a"], "我们改善了记忆召回。"))
    assert run(env)["reviewed"] == 1
    assert reads.read_digest_revision(env,"p1","a")["body"] == "我们改善了记忆召回。"
    assert not groups(env, NOW+timedelta(days=100))


@pytest.mark.parametrize("failure", ["changed", "index", "missing_evidence", "bad_id", "source", "invalid_action"])
def test_failed_merge_keeps_both_visible(env, monkeypatch, failure):
    add(env,"a")
    add(env,"b")
    def respond(*args):
        if failure == "changed":
            with closing(connect(env.db_path)) as c:
                c.execute("UPDATE daily_topics SET nightly_locked=1 WHERE id='b'")
        if failure == "source":
            with closing(connect(env.db_path)) as c:
                c.execute("UPDATE daily_atomic_memories SET status='deleted' WHERE id='m-b'")
        if failure == "bad_id":
            return decision(ids=["a","outside"])
        if failure == "missing_evidence":
            return dict(decision(), evidence={"a":"捏造的引文","b":BODY})
        if failure == "invalid_action":
            return decision("distill",["a"])
        return decision()
    monkeypatch.setattr(review,"_decide",respond)
    if failure == "index":
        monkeypatch.setattr(index, "publish_digest_index_tx", lambda *a, **kw: 1/0)
    assert run(env)["status"] == "partial"
    assert receipts(env)[0][0]["action"] == "failed"
    with closing(connect(env.db_path)) as c:
        assert c.execute("SELECT count(*) FROM daily_topics WHERE status='active'").fetchone()[0] == 2
        assert c.execute("SELECT count(*) FROM daily_topic_digest_revisions").fetchone()[0] == 2


def test_skips_when_off_outside_window_or_in_progress(env):
    add(env,"a",age=90)
    assert run(replace(env, nightly_consolidation_enabled=False)) is None
    assert run(env, NOW.replace(hour=6)) is None
    with closing(connect(env.db_path)) as c:
        c.execute("INSERT INTO daily_nightly_runs(id,persona_id,run_date,status,reviewed_domains_json,"
                  "created_at,updated_at) VALUES('run','p1','2026-12-14','planning','[]','now','now')")
    assert run(env) is None and not receipts(env)


def test_thirty_day_cooldown_with_fresh_duplicate_exception(env):
    add(env, "a", BODY*150, age=70)
    with closing(connect(env.db_path)) as c:
        previous = [{"versions":{"a":"previous"}, "primary":"a", "output":"output", "action":"merge"}]
        c.execute("INSERT INTO daily_topic_reviews VALUES('r','p1','2026-12-01','completed',?,?,?)",
                  (json.dumps(previous), iso_utc(NOW-timedelta(days=14)), iso_utc(NOW)))
    assert not groups(env)
    assert groups(env, NOW + timedelta(days=16))[0][0] == ["idle","long"]
    add(env,"b",BODY*150)
    assert groups(env)[0][0][0] == "duplicate"


def test_simultaneous_workers_only_claim_once(env, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    add(env, "a", age=67)
    calls = []
    def keep(*args):
        calls.append(1)
        return {"action":"keep"}
    monkeypatch.setattr(review, "_decide", keep)
    with ThreadPoolExecutor(2) as pool:
        outputs = list(pool.map(run, [env,env]))
    assert outputs.count(None) == 1 and len(calls) == 1
    assert run(env, NOW+timedelta(days=7))["reviewed"] == 0
    assert len(calls) == 1


def test_merge_distill_works_with_live_index_and_unselected_peer(env, monkeypatch):
    for tid in "abc":
        add(env,tid,age=80)
    monkeypatch.setattr(index, "_embedding_model_id", lambda s: "unit")
    monkeypatch.setattr(index, "_compute_vectors", lambda s, ps: {p["paragraph_no"]:[.5, .3] for p in ps})
    monkeypatch.setattr(review, "_decide", lambda *a:decision("merge_distill"))
    assert run(env)["reviewed"] == 1
    with closing(connect(env.db_path)) as c:
        assert [r[0] for r in c.execute("SELECT id FROM daily_topics WHERE status='archived'")] == ["b"]
        assert c.execute("SELECT count(*) FROM daily_recall_passage_embeddings WHERE model='unit'").fetchone()[0]
        assert c.execute("SELECT aliases_json FROM daily_topics WHERE id='a'").fetchone()[0] == '["往事b"]'


def test_undo_rejects_newer_owner_edit(env, monkeypatch):
    add(env,"a")
    add(env,"b")
    monkeypatch.setattr(review, "_decide", lambda *a:decision())
    result = run(env)
    entry, = receipts(env)[0]
    with closing(connect(env.db_path)) as c:
        c.execute("UPDATE daily_topic_digest_revisions SET edit_actor='owner' WHERE id=?", (entry["output"],))
    with pytest.raises(Conflict):
        publication.undo(env, "p1", result["run_id"], entry["output"])
    with closing(connect(env.db_path)) as c:
        assert c.execute("SELECT status FROM daily_topics WHERE id='b'").fetchone()[0] == "archived"


def test_new_duplicate_can_use_kept_group_without_repeating_it(env, monkeypatch):
    for tid in "abcd":
        add(env, tid)
    monkeypatch.setattr(review, "_decide", lambda *args: {"action": "keep"})
    assert run(env)["reviewed"] == 1
    week = NOW + timedelta(days=7)
    assert not groups(env, week)
    add(env, "e")
    (reasons, group), = groups(env, week)
    assert reasons == ["duplicate"]
    assert [t["id"] for t in group] == ["e", "a"]
    assert run(env, week)["reviewed"] == 1
    assert not groups(env, week + timedelta(days=7))


@pytest.mark.parametrize("action,body", [
    ("merge", "..."), ("merge_distill", "— …。"), ("distill", "**待 生成**"),
])
def test_unusable_body_never_published(env, monkeypatch, action, body):
    ids = ["a"] if action == "distill" else ["a", "b"]
    for tid in ids:
        add(env, tid, age=61)
    monkeypatch.setattr(review, "_decide", lambda *args: decision(action, ids, body))
    assert run(env)["status"] == "partial"
    assert receipts(env)[0][0]["action"] == "failed"
    with closing(connect(env.db_path)) as c:
        snapshot = retrieval.load_snapshot(c, env, persona_id="p1")
        assert sorted(s["topic_id"] for s in snapshot["sources"] if s["source_kind"] == "topic_digest") == ids
        assert c.execute("SELECT count(*) FROM daily_topic_digest_revisions").fetchone()[0] == len(ids)
    assert all(reads.read_digest_revision(env, "p1", tid)["body"] == BODY for tid in ids)


def test_duplicate_groups_prioritized_over_long_and_long_only_capped(env, monkeypatch):
    monkeypatch.setattr(index, "_embedding_model_id", lambda s: "unit")
    # 3 篇纯超长主题（彼此不相似）
    add(env, "long1", "甲" * 3300)
    add(env, "long2", "乙" * 3300)
    add(env, "long3", "丙" * 3300)
    # 2 对普通重复主题（0.82 与 0.84，均高于普通重复门槛 0.80）
    add(env, "dup_a1", "普通重复组甲第一篇。")
    add(env, "dup_a2", "普通重复组甲第二篇。")
    add(env, "dup_b1", "普通重复组乙第一篇。")
    add(env, "dup_b2", "普通重复组乙第二篇。")

    # 给两组重复分别配正交方向的向量，使组间余弦为 0、组内分别为 0.82 与 0.84
    def _vec_dim(tid, vec):
        with closing(connect(env.db_path)) as c:
            c.execute("INSERT INTO daily_recall_passages(id,persona_id,source_kind,topic_id,digest_id,entity_id,"
                      "revision_id,paragraph_no,char_start,char_end,parser_version,generation,body_sha256,passage_sha256,"
                      "content,created_at) SELECT ?,'p1','topic_digest',topic_id,digest_id,digest_id,id,1,0,10,?,1,"
                      "sha256,sha256,'test','now' FROM daily_topic_digest_revisions WHERE topic_id=?",
                      ("pass-" + tid, index.PARSER_VERSION, tid))
            sha = c.execute("SELECT sha256 FROM daily_topic_digest_revisions WHERE topic_id=?", (tid,)).fetchone()[0]
            index.store_passage_vector(c, passage_id="pass-" + tid, model="unit",
                vector=vec, passage_sha=sha, recipe_version="r1", created_at="now")

    _vec_dim("dup_a1", [1.0, 0.0, 0.0, 0.0])
    _vec_dim("dup_a2", [0.82, math.sqrt(1 - 0.82**2), 0.0, 0.0])
    _vec_dim("dup_b1", [0.0, 0.0, 1.0, 0.0])
    _vec_dim("dup_b2", [0.0, 0.0, 0.84, math.sqrt(1 - 0.84**2)])

    picked = groups(env)
    assert len(picked) == 3
    # 前两组必须是重复组（且高分 0.84 排在 0.82 之前），第 3 组最多补 1 篇纯超长
    assert picked[0][0] == ["duplicate"] and {t["id"] for t in picked[0][1]} == {"dup_b1", "dup_b2"}
    assert picked[1][0] == ["duplicate"] and {t["id"] for t in picked[1][1]} == {"dup_a1", "dup_a2"}
    assert picked[2][0] == ["long"] and len(picked[2][1]) == 1


def test_long_only_groups_capped_at_one_even_without_duplicates(env):
    for i in range(4):
        add(env, f"long_only_{i}", chr(ord("甲") + i) * 3300)
    picked = groups(env)
    assert len(picked) == 1
    assert picked[0][0] == ["long"]


def test_topic_review_threshold_config_defaults_and_bounds(monkeypatch):
    from app.config import load_settings
    for k in (
        "AEVORA_TOPIC_REVIEW_DUPLICATE_MIN_COSINE",
        "AEVORA_TOPIC_REVIEW_IDLE_RELATED_MIN_COSINE",
        "AEVORA_TOPIC_REVIEW_LONG_MIN_COSINE",
    ):
        monkeypatch.delenv(k, raising=False)
    cfg = load_settings()
    assert cfg.topic_review_duplicate_min_cosine == pytest.approx(0.80)
    assert cfg.topic_review_idle_related_min_cosine == pytest.approx(0.78)
    assert cfg.topic_review_long_min_cosine == pytest.approx(0.85)

    monkeypatch.setenv("AEVORA_TOPIC_REVIEW_DUPLICATE_MIN_COSINE", "1.2")
    with pytest.raises(ValueError):
        load_settings()


def test_topic_review_http_list_and_undo(env, monkeypatch):
    from fastapi.testclient import TestClient
    from app.api.deps import settings_dep
    from app.main import create_app

    add(env, "a", BODY)
    add(env, "b", BODY)
    monkeypatch.setattr(review, "_decide", lambda *a: decision("merge", ["a", "b"], "合并后的自然叙事结论。"))
    assert run(env)["reviewed"] == 1

    app = create_app()
    app.dependency_overrides[settings_dep] = lambda: env
    with TestClient(app) as client:
        headers = {"Authorization": f"Bearer {env.api_token}"} if env.api_token else {}
        r1 = client.get("/api/daily/personas/p1/memory-center/topic-reviews", headers=headers)
        assert r1.status_code == 200, r1.text
        payload = r1.json()
        assert payload["thresholds"]["duplicate_min_cosine"] == pytest.approx(0.80)
        assert payload["thresholds"]["long_min_cosine"] == pytest.approx(0.85)
        assert len(payload["reviews"]) == 1
        grp = payload["reviews"][0]["groups"][0]
        assert grp["action"] == "merge" and grp["can_undo"] is True
        run_id, output = payload["reviews"][0]["id"], grp["output"]

        r2 = client.post(
            f"/api/daily/personas/p1/memory-center/topic-reviews/{run_id}/undo",
            json={"output": output}, headers=headers,
        )
        assert r2.status_code == 200, r2.text
        assert r2.json()["ok"] is True

        # 再次撤销必须 409 拒绝
        r3 = client.post(
            f"/api/daily/personas/p1/memory-center/topic-reviews/{run_id}/undo",
            json={"output": output}, headers=headers,
        )
        assert r3.status_code == 409

        r4 = client.get("/api/daily/personas/p1/memory-center/topic-reviews", headers=headers)
        assert r4.json()["reviews"][0]["groups"][0]["can_undo"] is False
        assert r4.json()["reviews"][0]["groups"][0]["undone_at"] is not None
