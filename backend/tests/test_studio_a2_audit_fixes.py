"""A2 Audit Hardening Tests (P0 + 3x P1):
1. P0: Permissions under umask=0077 (0o2770 dirs, 0o660 merged files, runner group, zero world perms)
   + dual-identity readability/writability check.
2. P1: Atomic write-lock race (dual-thread barrier probe), expired lock rejection, wrong-owner release rejection.
3. P1: Snapshot consistency & mid-copy source drift rejection (no stale digest reuse, partial snapshot cleaned up).
4. P1: Project-level recoverable writeback:
   - Persona adds new file before merge -> conflict preserves new file & saves staged copy;
   - Coordinated flock write channel with aevora-fs-exec.py -> concurrent write serialized & triggers conflict;
   - Mid-copy I/O fault -> original workspace 100% intact;
   - Atomic swap I/O fault -> automatic rollback restores original workspace from backup;
   - Crash leaving backup dir -> recover_on_restart restores workspace automatically.
"""
from __future__ import annotations

import grp
import importlib.util
import os
from pathlib import Path
import shutil
import stat
import threading
import time
import pytest

from app.db import connect, tx
from app.errors import Conflict
from app.services import daily_executor, studio_creations


@pytest.fixture(autouse=True)
def _isolated_exec_root(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(daily_executor, "ENV_ROOT", tmp_path / "aevora-env")


def _make_persona(client, label: str) -> str:
    resp = client.post("/api/daily/personas", json={"label": label})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def test_p0_creation_dir_and_merged_files_permissions_under_umask_0077(client, settings, tmp_path: Path):
    old_umask = os.umask(0o077)
    try:
        p1 = _make_persona(client, "权限双身份")
        created = studio_creations.create_creation(settings, p1, title="权限验证")
        cid = created["id"]
        ws_root = daily_executor.workspace_path(p1)
        creations_root = ws_root / "creations"
        creation_dir = studio_creations.creation_workspace_dir(p1, cid)

        # Parent dirs & creation dir must be 0o2770 (group rwx + setgid, zero world bits)
        for d in (ws_root, creations_root, creations_root / ".locks", creation_dir):
            mode = stat.S_IMODE(os.lstat(d).st_mode)
            assert mode == 0o2770, (d, oct(mode))
            assert (mode & 0o007) == 0, "must never grant world permissions"

        # If aevora-runner group exists on host and current user is a member, group must be aevora-runner
        expected_gid = studio_creations._runner_gid()
        if expected_gid is not None:
            assert os.lstat(creation_dir).st_gid == expected_gid

        # Merge staged files with nested subdir under umask=0077
        base_sha, _, _, _ = studio_creations.compute_directory_digest(creation_dir)
        staged = tmp_path / "staged-perms"
        (staged / "assets").mkdir(parents=True)
        (staged / "index.html").write_text("<h1>ok</h1>", encoding="utf-8")
        (staged / "assets" / "app.js").write_text("console.log(1);", encoding="utf-8")

        studio_creations.acquire_write_lock(settings, cid, "perm-lock", persona_id=p1)
        res = studio_creations.merge_staged_changes(
            settings, cid, persona_id=p1, staged_dir=staged, base_sha256=base_sha, owner_token="perm-lock"
        )
        assert res["status"] == "merged"

        # Merged subdir must be 0o2770 and merged files must be 0o660 (group rw, zero world bits)
        assert stat.S_IMODE(os.lstat(creation_dir).st_mode) == 0o2770
        assert stat.S_IMODE(os.lstat(creation_dir / "assets").st_mode) == 0o2770
        for f in (creation_dir / "index.html", creation_dir / "assets" / "app.js"):
            fmode = stat.S_IMODE(os.lstat(f).st_mode)
            assert fmode == 0o660, (f, oct(fmode))
            assert (fmode & 0o007) == 0
            if expected_gid is not None:
                assert os.lstat(f).st_gid == expected_gid
    finally:
        os.umask(old_umask)


def test_p1_write_lock_dual_thread_atomic_race_and_expiry_checks(client, settings, tmp_path: Path):
    p1 = _make_persona(client, "并发锁")
    cid = studio_creations.create_creation(settings, p1, title="双线程锁竞争")["id"]

    barrier = threading.Barrier(2)
    winners: list[str] = []
    conflicts: list[str] = []
    lock = threading.Lock()

    def worker(owner: str):
        barrier.wait(timeout=5)
        try:
            studio_creations.acquire_write_lock(settings, cid, owner, persona_id=p1, ttl_seconds=600)
            with lock:
                winners.append(owner)
        except Conflict:
            with lock:
                conflicts.append(owner)

    t1 = threading.Thread(target=worker, args=("owner-A",))
    t2 = threading.Thread(target=worker, args=("owner-B",))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert len(winners) == 1 and len(conflicts) == 1, (winners, conflicts)
    winner = winners[0]
    loser = conflicts[0]

    # Wrong owner cannot release winner's lock
    assert studio_creations.release_write_lock(settings, cid, loser, persona_id=p1) is False
    assert studio_creations.get_creation(settings, cid, persona_id=p1)["write_lock_owner"] == winner

    # Expired lock is rejected during merge_staged_changes
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "UPDATE studio_creations SET write_lock_expires_at='2020-01-01T00:00:00Z' WHERE id=?",
                (cid,),
            )
    finally:
        conn.close()
    ws_dir = studio_creations.creation_workspace_dir(p1, cid)
    base_sha, _, _, _ = studio_creations.compute_directory_digest(ws_dir)
    staged = tmp_path / "staged-exp"
    staged.mkdir()
    with pytest.raises(Conflict, match="过期"):
        studio_creations.merge_staged_changes(
            settings, cid, persona_id=p1, staged_dir=staged, base_sha256=base_sha, owner_token=winner
        )


def test_p1_snapshot_detects_mid_copy_source_drift_and_verifies_actual_snapshot(client, settings, monkeypatch):
    p1 = _make_persona(client, "快照漂移")
    cid = studio_creations.create_creation(settings, p1, title="快照一致性")["id"]
    ws_dir = studio_creations.creation_workspace_dir(p1, cid)
    (ws_dir / "index.html").write_text("v1-original", encoding="utf-8")

    # 1. Inject source drift DURING copy2
    real_copy2 = shutil.copy2
    drifted = False

    def drifting_copy2(src, dst, *args, **kwargs):
        nonlocal drifted
        res = real_copy2(src, dst, *args, **kwargs)
        if not drifted and Path(src).name == "index.html":
            drifted = True
            (ws_dir / "index.html").write_text("v1-drifted-mid-copy", encoding="utf-8")
        return res

    with monkeypatch.context() as m:
        m.setattr(shutil, "copy2", drifting_copy2)
        with pytest.raises(Conflict, match="源目录发生变更"):
            studio_creations.create_snapshot(settings, cid, persona_id=p1)

    # No partial version recorded and no leftover snapshot directory
    detail = studio_creations.get_creation(settings, cid, persona_id=p1)
    assert detail["versions"] == []
    snap_parent = studio_creations.snapshots_root(settings) / cid
    assert not snap_parent.exists() or list(snap_parent.iterdir()) == []

    # 2. Clean snapshot matches actual copied directory digest, count, bytes
    ver = studio_creations.create_snapshot(settings, cid, persona_id=p1)
    snap_dir = studio_creations.snapshots_root(settings) / ver["snapshot_rel_path"]
    actual_sha, actual_cnt, actual_bytes, _ = studio_creations.compute_directory_digest(snap_dir)
    assert ver["content_sha256"] == actual_sha
    assert ver["file_count"] == actual_cnt == 1
    assert ver["total_bytes"] == actual_bytes == len("v1-drifted-mid-copy".encode("utf-8"))


def test_p1_merge_new_file_conflict_flock_coordination_and_io_fault_rollback(client, settings, tmp_path: Path, monkeypatch):
    p1 = _make_persona(client, "回写保护")
    cid = studio_creations.create_creation(settings, p1, title="回写与恢复")["id"]
    ws_dir = studio_creations.creation_workspace_dir(p1, cid)
    (ws_dir / "index.html").write_text("original-v1", encoding="utf-8")

    base_sha, _, _, _ = studio_creations.compute_directory_digest(ws_dir)
    staged = tmp_path / "staged-merge"
    staged.mkdir()
    (staged / "index.html").write_text("codex-v2", encoding="utf-8")

    # 1. Persona adds a brand-new file (coordinated via aevora-fs-exec.py) -> conflict preserves new file!
    spec = importlib.util.spec_from_file_location("fs_exec_mod", Path(__file__).parents[2] / "scripts/aevora-fs-exec.py")
    fs_exec = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fs_exec)
    monkeypatch.setattr(fs_exec, "WORKSPACE", str(daily_executor.workspace_path(p1).resolve()))

    studio_creations.acquire_write_lock(settings, cid, "tok-1", persona_id=p1)
    write_res = fs_exec.op_write_file({"path": f"creations/{cid}/persona_new.md", "content": "人格新加的笔记"})
    assert write_res["ok"] is True

    conflict = studio_creations.merge_staged_changes(
        settings, cid, persona_id=p1, staged_dir=staged, base_sha256=base_sha, owner_token="tok-1"
    )
    assert conflict["status"] == "conflict"
    assert (ws_dir / "persona_new.md").read_text(encoding="utf-8") == "人格新加的笔记"
    assert (ws_dir / "index.html").read_text(encoding="utf-8") == "original-v1"

    # 2. Mid-copy I/O error leaves original workspace 100% untouched
    fresh_base, _, _, _ = studio_creations.compute_directory_digest(ws_dir)
    studio_creations.acquire_write_lock(settings, cid, "tok-2", persona_id=p1)
    with monkeypatch.context() as m:
        m.setattr(shutil, "copy2", lambda *a, **kw: (_ for _ in ()).throw(OSError("simulated_copy_io_error")))
        with pytest.raises(OSError, match="simulated_copy_io_error"):
            studio_creations.merge_staged_changes(
                settings, cid, persona_id=p1, staged_dir=staged, base_sha256=fresh_base, owner_token="tok-2"
            )
    assert (ws_dir / "index.html").read_text(encoding="utf-8") == "original-v1"
    assert (ws_dir / "persona_new.md").read_text(encoding="utf-8") == "人格新加的笔记"

    # 3. Swap-stage I/O error on second os.rename automatically rolls back from backup_dir!
    real_rename = os.rename
    rename_calls = 0

    def fail_second_rename(src, dst):
        nonlocal rename_calls
        rename_calls += 1
        if rename_calls == 2:
            raise OSError("simulated_swap_rename_error")
        return real_rename(src, dst)

    with monkeypatch.context() as m:
        m.setattr(os, "rename", fail_second_rename)
        with pytest.raises(OSError, match="simulated_swap_rename_error"):
            studio_creations.merge_staged_changes(
                settings, cid, persona_id=p1, staged_dir=staged, base_sha256=fresh_base, owner_token="tok-2"
            )
    assert (ws_dir / "index.html").read_text(encoding="utf-8") == "original-v1"
    assert (ws_dir / "persona_new.md").read_text(encoding="utf-8") == "人格新加的笔记"

    # 4. Restart recovery restores leftover .merge_bak_<cid>_* if crash happened right after rename #1
    bak_path = ws_dir.parent / f".merge_bak_{cid}_crash1"
    os.rename(ws_dir, bak_path)
    assert not ws_dir.exists()
    rec = studio_creations.recover_on_restart(settings)
    assert rec["restored_backups"] == 1
    assert ws_dir.is_dir() and (ws_dir / "index.html").read_text(encoding="utf-8") == "original-v1"



def test_r2_p1_uncoordinated_write_right_before_rename_preserves_both_sides(client, settings, tmp_path: Path, monkeypatch):
    """Independent writer modifying ws_dir after initial digest check, right before os.rename,
    MUST NOT return merged or drop persona's new file; MUST preserve both sides as conflict.
    """
    p1 = _make_persona(client, "独立通道竞态")
    cid = studio_creations.create_creation(settings, p1, title="切换前写入竞态")["id"]
    ws_dir = studio_creations.creation_workspace_dir(p1, cid)
    (ws_dir / "index.html").write_text("v1-orig", encoding="utf-8")
    base_sha, _, _, _ = studio_creations.compute_directory_digest(ws_dir)

    staged = tmp_path / "staged-race"
    staged.mkdir()
    (staged / "index.html").write_text("codex-staged-v2", encoding="utf-8")

    studio_creations.acquire_write_lock(settings, cid, "race-tok", persona_id=p1)

    real_rename = os.rename
    injected = False

    def race_before_first_rename(src, dst):
        nonlocal injected
        if not injected and Path(src) == ws_dir:
            injected = True
            # Simulate uncoordinated external process writing right before os.rename(ws_dir, backup_dir)!
            (ws_dir / "persona_last_moment.txt").write_text("不可丢失的人格文件", encoding="utf-8")
        return real_rename(src, dst)

    with monkeypatch.context() as m:
        m.setattr(os, "rename", race_before_first_rename)
        outcome = studio_creations.merge_staged_changes(
            settings, cid, persona_id=p1, staged_dir=staged, base_sha256=base_sha, owner_token="race-tok"
        )

    assert outcome["status"] == "conflict"
    # Persona's new file AND original file are 100% preserved!
    assert (ws_dir / "persona_last_moment.txt").read_text(encoding="utf-8") == "不可丢失的人格文件"
    assert (ws_dir / "index.html").read_text(encoding="utf-8") == "v1-orig"
    # Codex's staged copy is ALSO preserved in conflict snapshot!
    c_file = studio_creations.snapshots_root(settings) / outcome["conflict_snapshot_rel_path"] / "index.html"
    assert c_file.read_text(encoding="utf-8") == "codex-staged-v2"
    detail = studio_creations.get_creation(settings, cid, persona_id=p1)
    assert detail["delegation_status"] == "conflict"
    assert detail["versions"] == []


def test_r2_p1_run_shell_lock_serializes_with_merge_and_triggers_conflict(client, settings, tmp_path: Path):
    p1 = _make_persona(client, "Shell协调")
    cid = studio_creations.create_creation(settings, p1, title="Shell并发")["id"]
    ws_dir = studio_creations.creation_workspace_dir(p1, cid)
    (ws_dir / "index.html").write_text("v1-shell", encoding="utf-8")
    base_sha, _, _, _ = studio_creations.compute_directory_digest(ws_dir)

    staged = tmp_path / "staged-shell"
    staged.mkdir()
    (staged / "index.html").write_text("codex-shell-v2", encoding="utf-8")
    studio_creations.acquire_write_lock(settings, cid, "sh-tok", persona_id=p1)

    shell_entered = threading.Event()
    merge_result: dict = {}

    def run_shell_sim():
        with studio_creations.workspace_shell_lock(p1):
            shell_entered.set()
            time.sleep(0.15)
            (ws_dir / "from_shell.txt").write_text("shell-output", encoding="utf-8")

    def run_merge():
        assert shell_entered.wait(timeout=3)
        merge_result.update(
            studio_creations.merge_staged_changes(
                settings, cid, persona_id=p1, staged_dir=staged, base_sha256=base_sha, owner_token="sh-tok"
            )
        )

    t_shell = threading.Thread(target=run_shell_sim)
    t_merge = threading.Thread(target=run_merge)
    t_shell.start()
    t_merge.start()
    t_shell.join(timeout=10)
    t_merge.join(timeout=10)

    assert merge_result.get("status") == "conflict"
    assert (ws_dir / "from_shell.txt").read_text(encoding="utf-8") == "shell-output"
    c_file = studio_creations.snapshots_root(settings) / merge_result["conflict_snapshot_rel_path"] / "index.html"
    assert c_file.read_text(encoding="utf-8") == "codex-shell-v2"


def test_r2_p1_lock_expiry_and_db_failure_keep_files_and_latest_version_id_consistent(client, settings, tmp_path: Path, monkeypatch):
    p1 = _make_persona(client, "单事务回滚")
    cid = studio_creations.create_creation(settings, p1, title="库文件一致性")["id"]
    ws_dir = studio_creations.creation_workspace_dir(p1, cid)
    (ws_dir / "index.html").write_text("v1-committed", encoding="utf-8")
    v1 = studio_creations.create_snapshot(settings, cid, persona_id=p1)
    base_sha, _, _, _ = studio_creations.compute_directory_digest(ws_dir)

    staged = tmp_path / "staged-tx"
    staged.mkdir()
    (staged / "index.html").write_text("v2-should-rollback", encoding="utf-8")

    # Case A: Lock expires right before final atomic DB commit!
    studio_creations.acquire_write_lock(settings, cid, "exp-tok", persona_id=p1)
    real_write_snap = studio_creations._write_verified_snapshot_files

    def expire_lock_after_snap(*args, **kwargs):
        res = real_write_snap(*args, **kwargs)
        c = connect(settings.db_path)
        try:
            with tx(c):
                c.execute("UPDATE studio_creations SET write_lock_expires_at='2020-01-01T00:00:00Z' WHERE id=?", (cid,))
        finally:
            c.close()
        return res

    with monkeypatch.context() as m:
        m.setattr(studio_creations, "_write_verified_snapshot_files", expire_lock_after_snap)
        with pytest.raises(Conflict, match="过期"):
            studio_creations.merge_staged_changes(
                settings, cid, persona_id=p1, staged_dir=staged, base_sha256=base_sha, owner_token="exp-tok"
            )

    # Both filesystem AND DB latest_version_id rolled back cleanly to v1!
    assert (ws_dir / "index.html").read_text(encoding="utf-8") == "v1-committed"
    detail = studio_creations.get_creation(settings, cid, persona_id=p1)
    assert detail["latest_version_id"] == v1["id"]
    assert len(detail["versions"]) == 1

    # Case B: DB commit failure inside _insert_version_in_tx rolls back BOTH files & DB!
    studio_creations.acquire_write_lock(settings, cid, "db-err-tok", persona_id=p1)
    with monkeypatch.context() as m:
        m.setattr(
            studio_creations,
            "_insert_version_in_tx",
            lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("simulated_db_commit_fail")),
        )
        with pytest.raises(RuntimeError, match="simulated_db_commit_fail"):
            studio_creations.merge_staged_changes(
                settings, cid, persona_id=p1, staged_dir=staged, base_sha256=base_sha, owner_token="db-err-tok"
            )

    assert (ws_dir / "index.html").read_text(encoding="utf-8") == "v1-committed"
    detail2 = studio_creations.get_creation(settings, cid, persona_id=p1)
    assert detail2["latest_version_id"] == v1["id"]
    assert len(detail2["versions"]) == 1


def test_r2_p1_journal_recovery_handles_crash_after_swap_before_db_commit_and_post_commit(client, settings):
    p1 = _make_persona(client, "崩溃日志恢复")
    cid = studio_creations.create_creation(settings, p1, title="崩溃恢复")["id"]
    ws_dir = studio_creations.creation_workspace_dir(p1, cid)
    (ws_dir / "index.html").write_text("v1-safe-original", encoding="utf-8")
    v1 = studio_creations.create_snapshot(settings, cid, persona_id=p1)

    # Case 1: Crash AFTER ws_dir was ALREADY swapped to new files, BEFORE DB committed new version!
    # Notice ws_dir EXISTS (with uncommitted v2 files) AND backup_dir exists (with v1 files).
    backup_dir = ws_dir.parent / f".merge_bak_{cid}_swapped_crash"
    os.rename(ws_dir, backup_dir)
    ws_dir.mkdir()
    (ws_dir / "index.html").write_text("v2-uncommitted-crash", encoding="utf-8")
    uncommitted_vid = "cver_uncommitted_crash_01"
    snap_dir = studio_creations.snapshots_root(settings) / f"{cid}/{uncommitted_vid}"
    snap_dir.mkdir(parents=True)
    (snap_dir / "index.html").write_text("v2-uncommitted-crash", encoding="utf-8")

    studio_creations._write_journal(
        settings,
        cid,
        {
            "creation_id": cid,
            "persona_id": p1,
            "swap_id": "swapped_crash",
            "version_id": uncommitted_vid,
            "ws_dir": str(ws_dir),
            "new_dir": str(ws_dir.parent / f".merge_new_{cid}_swapped_crash"),
            "backup_dir": str(backup_dir),
            "snap_dir": str(snap_dir),
            "stage": "swapped",
        },
    )

    rec1 = studio_creations.recover_on_restart(settings)
    assert rec1["journals_rolled_back"] == 1
    assert (ws_dir / "index.html").read_text(encoding="utf-8") == "v1-safe-original"
    assert not backup_dir.exists()
    assert not snap_dir.exists()
    assert not studio_creations._journal_path(settings, cid).exists()

    # Case 2: Crash AFTER DB committed v1, BEFORE backup_dir & journal cleanup -> forward cleanup!
    post_bak = ws_dir.parent / f".merge_bak_{cid}_post_commit"
    post_bak.mkdir()
    (post_bak / "index.html").write_text("old-v0", encoding="utf-8")
    studio_creations._write_journal(
        settings,
        cid,
        {
            "creation_id": cid,
            "persona_id": p1,
            "swap_id": "post_commit",
            "version_id": v1["id"],  # Already committed in DB!
            "ws_dir": str(ws_dir),
            "new_dir": str(ws_dir.parent / f".merge_new_{cid}_post_commit"),
            "backup_dir": str(post_bak),
            "snap_dir": str(studio_creations.snapshots_root(settings) / v1["snapshot_rel_path"]),
            "stage": "swapped",
        },
    )
    rec2 = studio_creations.recover_on_restart(settings)
    assert rec2["journals_completed"] == 1
    assert (ws_dir / "index.html").read_text(encoding="utf-8") == "v1-safe-original"
    assert not post_bak.exists()
    assert not studio_creations._journal_path(settings, cid).exists()



def test_r3_p0_corrupted_incomplete_or_mismatched_journal_never_touches_files(client, settings, tmp_path: Path, monkeypatch):
    """Malformed, incomplete (missing path fields -> Path('')), or mismatched journals MUST stop
    auto-recovery, preserve the scene, and NEVER invoke rmtree/rename (especially never on '.').
    """
    p1 = _make_persona(client, "异常日志护栏")
    p2 = _make_persona(client, "他人格")
    cid = studio_creations.create_creation(settings, p1, title="日志安全")["id"]
    ws_dir = studio_creations.creation_workspace_dir(p1, cid)
    (ws_dir / "index.html").write_text("precious-files", encoding="utf-8")

    jdir = studio_creations.journals_root(settings)
    jdir.mkdir(parents=True, exist_ok=True)
    jpath = studio_creations._journal_path(settings, cid)

    destructive_calls: list[tuple[str, str]] = []
    real_rmtree = shutil.rmtree
    real_rename = os.rename

    def spy_rmtree(target, *a, **kw):
        destructive_calls.append(("rmtree", str(target)))
        return real_rmtree(target, *a, **kw)

    def spy_rename(src, dst):
        destructive_calls.append(("rename", f"{src}->{dst}"))
        return real_rename(src, dst)

    bad_payloads = [
        "{not valid json",
        '{"creation_id": "' + cid + '", "persona_id": "' + p1 + '", "swap_id": "s1", "version_id": "cver_1", "stage": "swapped"}',  # missing all path fields (would have been Path(""))
        '{"creation_id": "' + cid + '", "persona_id": "' + p1 + '", "swap_id": "s1", "version_id": "cver_1", "stage": "swapped", "ws_dir": "", "new_dir": "", "backup_dir": "", "snap_dir": ""}',
        '{"creation_id": "' + cid + '", "persona_id": "' + p2 + '", "swap_id": "s1", "version_id": "cver_1", "stage": "swapped", "ws_dir": "' + str(ws_dir) + '", "new_dir": "/tmp/evil", "backup_dir": "/tmp/evil2", "snap_dir": "/tmp/evil3"}',
        '{"creation_id": "' + cid + '", "persona_id": "' + p1 + '", "swap_id": "../escape", "version_id": "cver_1", "stage": "swapped", "ws_dir": "' + str(ws_dir) + '", "new_dir": ".", "backup_dir": ".", "snap_dir": "."}',
    ]

    with monkeypatch.context() as m:
        m.setattr(shutil, "rmtree", spy_rmtree)
        m.setattr(os, "rename", spy_rename)
        for raw_json in bad_payloads:
            jpath.write_text(raw_json, encoding="utf-8")
            rec = studio_creations.recover_on_restart(settings)
            assert rec["journals_corrupted"] == 1
            assert rec["journals_rolled_back"] == 0
            assert rec["journals_completed"] == 0
            assert jpath.exists(), "corrupted journal must be preserved on disk for inspection"
            assert (ws_dir / "index.html").read_text(encoding="utf-8") == "precious-files"

    assert destructive_calls == [], f"must NEVER perform destructive fs ops on bad journals: {destructive_calls}"
    jpath.unlink(missing_ok=True)


def test_r3_p1_crash_after_swap_uncommitted_with_unexpired_lock_recovers_all_states(client, settings):
    """Scenario 1: Crash after swap, before DB commit, while write_lock is STILL unexpired ->
    files roll back, unexpired dead lock is cleared, creation/session/turn all become needs_verification.
    """
    p1 = _make_persona(client, "场景一恢复")
    created = studio_creations.create_creation(settings, p1, title="未过期锁崩溃")
    cid = created["id"]
    sid = created["session_id"]
    ws_dir = studio_creations.creation_workspace_dir(p1, cid)
    (ws_dir / "index.html").write_text("v1-orig-scene1", encoding="utf-8")

    # Simulate swapped state with uncommitted version + unexpired lock + running creation/session/turn
    swap_id = "swap_scene1"
    uncommitted_vid = "cver_scene1_uncommitted"
    backup_dir = ws_dir.parent / f".merge_bak_{cid}_{swap_id}"
    new_dir = ws_dir.parent / f".merge_new_{cid}_{swap_id}"
    snap_dir = studio_creations.snapshots_root(settings) / cid / uncommitted_vid
    os.rename(ws_dir, backup_dir)
    ws_dir.mkdir()
    (ws_dir / "index.html").write_text("v2-uncommitted", encoding="utf-8")
    snap_dir.mkdir(parents=True)
    (snap_dir / "index.html").write_text("v2-uncommitted", encoding="utf-8")

    studio_creations._write_journal(
        settings,
        cid,
        {
            "creation_id": cid,
            "persona_id": p1,
            "swap_id": swap_id,
            "version_id": uncommitted_vid,
            "ws_dir": str(ws_dir),
            "new_dir": str(new_dir),
            "backup_dir": str(backup_dir),
            "snap_dir": str(snap_dir),
            "stage": "swapped",
        },
    )

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "UPDATE studio_creations SET delegation_status='running', "
                "write_lock_owner='codex:cturn_s1', write_lock_expires_at='2099-01-01T00:00:00Z' WHERE id=?",
                (cid,),
            )
            conn.execute("UPDATE studio_sessions SET status='running' WHERE id=?", (sid,))
            conn.execute(
                "INSERT INTO studio_turns(id, session_id, creation_id, persona_id, seq, request_id, actor, mode, prompt_text, status, created_at, updated_at) "
                "VALUES ('cturn_s1', ?, ?, ?, 1, 'req_s1', 'persona', 'edit', '修改', 'running', '2026-12-19T00:00:00Z', '2026-12-19T00:00:00Z')",
                (sid, cid, p1),
            )
    finally:
        conn.close()

    rec = studio_creations.recover_on_restart(settings)
    assert rec["journals_rolled_back"] == 1
    assert rec["locks_cleared"] >= 1
    assert rec["creations_marked_needs_verification"] >= 1
    assert rec["sessions_marked_needs_verification"] >= 1
    assert rec["turns_marked_needs_verification"] >= 1

    # Files rolled back to v1, dead lock cleared, creation/session/turn all needs_verification!
    assert (ws_dir / "index.html").read_text(encoding="utf-8") == "v1-orig-scene1"
    detail = studio_creations.get_creation(settings, cid, persona_id=p1)
    assert detail["write_lock_owner"] is None
    assert detail["delegation_status"] == "needs_verification"
    conn = connect(settings.db_path)
    try:
        assert conn.execute("SELECT status FROM studio_sessions WHERE id=?", (sid,)).fetchone()[0] == "needs_verification"
        assert conn.execute("SELECT status FROM studio_turns WHERE id='cturn_s1'").fetchone()[0] == "needs_verification"
    finally:
        conn.close()


def test_r3_p1_crash_after_db_commit_before_turn_finish_recovers_session_and_turn(client, settings):
    """Scenario 2: DB already committed version (creation=idle, lock=NULL), but Codex turn crashed
    before closing session/turn -> files & version preserved, session & turn move to needs_verification.
    """
    p1 = _make_persona(client, "场景二恢复")
    created = studio_creations.create_creation(settings, p1, title="提交后回合中断")
    cid = created["id"]
    sid = created["session_id"]
    ws_dir = studio_creations.creation_workspace_dir(p1, cid)
    (ws_dir / "index.html").write_text("v1-committed-scene2", encoding="utf-8")
    v1 = studio_creations.create_snapshot(settings, cid, persona_id=p1)

    swap_id = "swap_scene2"
    backup_dir = ws_dir.parent / f".merge_bak_{cid}_{swap_id}"
    new_dir = ws_dir.parent / f".merge_new_{cid}_{swap_id}"
    backup_dir.mkdir()
    (backup_dir / "index.html").write_text("v0-old", encoding="utf-8")

    studio_creations._write_journal(
        settings,
        cid,
        {
            "creation_id": cid,
            "persona_id": p1,
            "swap_id": swap_id,
            "version_id": v1["id"],
            "ws_dir": str(ws_dir),
            "new_dir": str(new_dir),
            "backup_dir": str(backup_dir),
            "snap_dir": str(studio_creations.snapshots_root(settings) / v1["snapshot_rel_path"]),
            "stage": "swapped",
        },
    )

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            # Creation is already idle & unlocked, but session and turn were still 'running'!
            conn.execute("UPDATE studio_creations SET delegation_status='idle', write_lock_owner=NULL WHERE id=?", (cid,))
            conn.execute("UPDATE studio_sessions SET status='running' WHERE id=?", (sid,))
            conn.execute(
                "INSERT INTO studio_turns(id, session_id, creation_id, persona_id, seq, request_id, actor, mode, prompt_text, status, created_at, updated_at) "
                "VALUES ('cturn_s2', ?, ?, ?, 1, 'req_s2', 'persona', 'edit', '修改', 'running', '2026-12-19T00:00:00Z', '2026-12-19T00:00:00Z')",
                (sid, cid, p1),
            )
    finally:
        conn.close()

    rec = studio_creations.recover_on_restart(settings)
    assert rec["journals_completed"] == 1
    assert rec["sessions_marked_needs_verification"] == 1
    assert rec["turns_marked_needs_verification"] == 1
    assert (ws_dir / "index.html").read_text(encoding="utf-8") == "v1-committed-scene2"
    assert not backup_dir.exists()

    detail = studio_creations.get_creation(settings, cid, persona_id=p1)
    assert detail["delegation_status"] == "idle"
    assert detail["latest_version_id"] == v1["id"]
    conn = connect(settings.db_path)
    try:
        assert conn.execute("SELECT status FROM studio_sessions WHERE id=?", (sid,)).fetchone()[0] == "needs_verification"
        assert conn.execute("SELECT status FROM studio_turns WHERE id='cturn_s2'").fetchone()[0] == "needs_verification"
    finally:
        conn.close()



def test_r4_p1_corrupted_journal_blocks_edit_preserves_scene_and_allows_explicit_resolve(client, settings, tmp_path: Path):
    """Corrupted journal -> restart -> retry edit delegation -> MUST block edit, preserve scene &
    journal, keep read-only & other creations working, and allow edit again only after explicit resolve.
    """
    from app.services import studio_codex

    p1 = _make_persona(client, "损坏日志持续保护")
    c1 = studio_creations.create_creation(settings, p1, title="受保护作品")
    c2 = studio_creations.create_creation(settings, p1, title="其他正常作品")
    cid1, cid2 = c1["id"], c2["id"]

    ws1 = studio_creations.creation_workspace_dir(p1, cid1)
    ws2 = studio_creations.creation_workspace_dir(p1, cid2)
    (ws1 / "index.html").write_text("original-c1-scene", encoding="utf-8")
    (ws2 / "index.html").write_text("original-c2", encoding="utf-8")

    # 1. Plant corrupted journal for c1 & run restart recovery
    jdir = studio_creations.journals_root(settings)
    jdir.mkdir(parents=True, exist_ok=True)
    jpath = studio_creations._journal_path(settings, cid1)
    corrupted_raw = '{"creation_id": "' + cid1 + '", "stage": "swapped"}'  # incomplete / missing paths
    jpath.write_text(corrupted_raw, encoding="utf-8")

    rec = studio_creations.recover_on_restart(settings)
    assert rec["journals_corrupted"] == 1
    assert studio_creations.get_creation(settings, cid1, persona_id=p1)["delegation_status"] == "needs_verification"
    assert jpath.read_text(encoding="utf-8") == corrupted_raw

    def edit_runner(*, mode, work_dir, prompt_text, **_):
        if mode == "edit":
            (work_dir / "index.html").write_text(f"edited:{prompt_text}", encoding="utf-8")
        return {"reply": "ok", "thread_id": "thr_r4", "interrupted": False}

    # 2. Attempting new edit delegation, write lock, or merge on c1 MUST fail with Conflict!
    with pytest.raises(Conflict, match="异常回写日志"):
        studio_codex.ask_codex(
            settings, cid1, persona_id=p1, message="覆盖它", mode="edit", request_id="r4-blocked", background=False, runner=edit_runner
        )
    with pytest.raises(Conflict, match="异常回写日志"):
        studio_creations.acquire_write_lock(settings, cid1, "r4-lock", persona_id=p1)

    # Original scene AND corrupted journal are 100% preserved!
    assert (ws1 / "index.html").read_text(encoding="utf-8") == "original-c1-scene"
    assert jpath.read_text(encoding="utf-8") == corrupted_raw

    # 3. Read-only access on c1 (files + discuss mode) STILL WORKS!
    assert studio_creations.read_creation_file(settings, cid1, "index.html", persona_id=p1)["content"] == "original-c1-scene"
    disc = studio_codex.ask_codex(
        settings, cid1, persona_id=p1, message="只读讨论现场", mode="discuss", request_id="r4-disc", background=False, runner=edit_runner
    )
    assert disc["turn"]["status"] == "completed"
    assert (ws1 / "index.html").read_text(encoding="utf-8") == "original-c1-scene"
    assert jpath.read_text(encoding="utf-8") == corrupted_raw

    # 4. Another creation c2 is completely unaffected and can run edit normally!
    r_c2 = studio_codex.ask_codex(
        settings, cid2, persona_id=p1, message="改c2", mode="edit", request_id="r4-c2", background=False, runner=edit_runner
    )
    assert r_c2["turn"]["status"] == "completed"
    assert (ws2 / "index.html").read_text(encoding="utf-8") == "edited:改c2"

    # 5. Explicit verification resolution clears the guard -> c1 can accept edit again!
    res = client.post(
        f"/api/studio/creations/{cid1}/resolve-recovery",
        json={"persona_id": p1, "actor": "owner", "note": "人工核实原目录完整无误"},
    )
    assert res.status_code == 200, res.text
    assert res.json()["delegation_status"] == "idle"
    assert not jpath.exists()

    r_c1_after = studio_codex.ask_codex(
        settings, cid1, persona_id=p1, message="解除后再修改", mode="edit", request_id="r4-c1-ok", background=False, runner=edit_runner
    )
    assert r_c1_after["turn"]["status"] == "completed"
    assert (ws1 / "index.html").read_text(encoding="utf-8") == "edited:解除后再修改"



def test_r5_resolve_rejects_idle_and_active_running_codex_delegation(client, settings):
    """resolve-recovery MUST reject normal idle creations AND actively running Codex delegations."""
    from app.services import studio_codex

    p1 = _make_persona(client, "解除资格校验")
    cid = studio_creations.create_creation(settings, p1, title="正常委托不被误解除")["id"]
    ws_dir = studio_creations.creation_workspace_dir(p1, cid)
    (ws_dir / "index.html").write_text("v1", encoding="utf-8")

    # 1. Normal idle creation without journal -> 409
    r_idle = client.post(f"/api/studio/creations/{cid}/resolve-recovery", json={"persona_id": p1})
    assert r_idle.status_code == 409

    # 2. Active running Codex edit delegation -> 409, write lock intact, delegation completes cleanly!
    started = threading.Event()
    allow_finish = threading.Event()

    def slow_edit_runner(*, work_dir, **_):
        started.set()
        assert allow_finish.wait(timeout=5)
        (work_dir / "index.html").write_text("v2-clean-finish", encoding="utf-8")
        return {"reply": "完成", "thread_id": "thr_r5", "interrupted": False}

    studio_codex.ask_codex(
        settings, cid, persona_id=p1, message="正常修改", mode="edit", request_id="r5-active", background=True, runner=slow_edit_runner
    )
    assert started.wait(timeout=3)

    r_active = client.post(f"/api/studio/creations/{cid}/resolve-recovery", json={"persona_id": p1})
    assert r_active.status_code == 409
    # Lock & running status must still be untouched!
    mid = studio_creations.get_creation(settings, cid, persona_id=p1)
    assert mid["delegation_status"] == "running"
    assert mid["write_lock_owner"] is not None

    allow_finish.set()
    for _ in range(40):
        st = studio_codex.get_codex_status(settings, cid, persona_id=p1)
        if st["latest_turn"] and st["latest_turn"]["status"] == "completed":
            break
        time.sleep(0.05)
    assert st["latest_turn"]["status"] == "completed"
    assert (ws_dir / "index.html").read_text(encoding="utf-8") == "v2-clean-finish"


def test_r5_resolve_db_insert_failure_preserves_journal_and_write_protection(client, settings):
    """If DB transaction fails (e.g. studio_events INSERT fails), journal MUST NOT be deleted and
    write protection MUST remain active until a subsequent commit succeeds.
    """
    import sqlite3

    p1 = _make_persona(client, "事务回滚保日志")
    cid = studio_creations.create_creation(settings, p1, title="解除事务原子性")["id"]
    ws_dir = studio_creations.creation_workspace_dir(p1, cid)
    (ws_dir / "index.html").write_text("keep-scene", encoding="utf-8")

    jdir = studio_creations.journals_root(settings)
    jdir.mkdir(parents=True, exist_ok=True)
    jpath = studio_creations._journal_path(settings, cid)
    corrupted_raw = '{"creation_id": "' + cid + '", "stage": "swapped"}'
    jpath.write_text(corrupted_raw, encoding="utf-8")
    studio_creations.recover_on_restart(settings)

    # Inject DB failure on INSERT INTO studio_events via a temporary SQLite trigger
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "CREATE TRIGGER fail_studio_event_insert BEFORE INSERT ON studio_events "
                "BEGIN SELECT RAISE(ABORT, 'injected_event_insert_fail'); END"
            )
    finally:
        conn.close()

    with pytest.raises(sqlite3.IntegrityError, match="injected_event_insert_fail"):
        studio_creations.resolve_unrecovered_journal(settings, cid, persona_id=p1, actor="owner", note="尝试解除")

    # Journal STILL exists, status STILL needs_verification, write lock STILL blocked!
    assert jpath.exists() and jpath.read_text(encoding="utf-8") == corrupted_raw
    assert studio_creations.get_creation(settings, cid, persona_id=p1)["delegation_status"] == "needs_verification"
    with pytest.raises(Conflict, match="异常回写日志"):
        studio_creations.acquire_write_lock(settings, cid, "should-still-fail", persona_id=p1)

    # Remove trigger -> retry resolve succeeds cleanly and removes journal!
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("DROP TRIGGER fail_studio_event_insert")
    finally:
        conn.close()

    resolved = studio_creations.resolve_unrecovered_journal(settings, cid, persona_id=p1, actor="owner", note="核实通过")
    assert resolved["delegation_status"] == "idle"
    assert not jpath.exists()


@pytest.fixture(autouse=True)
def _configure_test_studio_codex_model(monkeypatch):
    """Test-only fixture: provide a synthetic Codex catalog and configure (codex_model, codex_reasoning_effort)
    for personas created during non-model-config regression tests."""
    from app.services import studio_codex as _sc_fix, studio_controls as _sctrl_fix, studio_creations as _scr_fix

    monkeypatch.setattr(
        _sc_fix,
        "STUDIO_CATALOG_PROVIDER",
        lambda _s, refresh=False: {
            "available": True,
            "models": [{"id": "test-codex", "name": "Test Codex", "reasoning_efforts": ["medium", "high"]}],
            "error": "",
        },
    )
    _orig_create = _scr_fix.create_creation

    def _wrapped_create(settings, persona_id, *args, **kwargs):
        st = _sctrl_fix.get_persona_studio_status(settings, persona_id, include_host_check=False)
        if not st.get("codex_model") or not st.get("codex_reasoning_effort"):
            _sctrl_fix.update_persona_studio_controls(
                settings, persona_id, codex_model="test-codex", codex_reasoning_effort="medium",
            )
        return _orig_create(settings, persona_id, *args, **kwargs)

    monkeypatch.setattr(_scr_fix, "create_creation", _wrapped_create)
