"""scripts/test-full.sh 的证据保护：同批次固定完整提交号、拒绝覆盖、拒绝混版本、
跑完复核版本与工作区。

这些用例在临时 git 仓库里跑真脚本，只把解释器换成桩（打印一行 pytest 风格汇总、
按环境变量给退出码，可选在"跑测试"期间执行一段钩子），不碰真实测试目录与真实证据
目录。
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "test-full.sh"
FILES = ("alpha", "beta", "gamma", "delta")


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def commit(repo: Path, message: str) -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    (root / "backend" / "tests").mkdir(parents=True)
    (root / "backend" / ".venv" / "bin").mkdir(parents=True)
    shutil.copy2(SCRIPT, root / "scripts" / "test-full.sh")
    for name in FILES:
        (root / "backend" / "tests" / f"test_{name}.py").write_text(
            "def test_ok():\n    assert True\n", encoding="utf-8"
        )
    stub = root / "backend" / ".venv" / "bin" / "python"
    stub.write_text(
        "#!/bin/sh\n"
        'if [ -n "${FAKE_PYTHON_HOOK:-}" ]; then eval "$FAKE_PYTHON_HOOK"; fi\n'
        'echo "${FAKE_PYTHON_RESULT:-4 passed in 0.01s}"\n'
        'exit "${FAKE_PYTHON_EXIT:-0}"\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    git(root, "init", "-q")
    git(root, "config", "user.email", "qa@example.invalid")
    git(root, "config", "user.name", "qa")
    commit(root, "v1")
    return root


def run(repo: Path, part: str, log_dir: Path, extra: dict[str, str] | None = None):
    env = {**os.environ, "AEVORA_TEST_LOG_DIR": str(log_dir)}
    env.pop("AEVORA_TEST_BATCH", None)
    env.pop("AEVORA_TEST_PYTHON", None)
    env.update(extra or {})
    return subprocess.run(
        ["bash", str(repo / "scripts" / "test-full.sh"), part],
        capture_output=True,
        text=True,
        env=env,
        timeout=180,
    )


def test_two_parts_record_version_worktree_and_exit(repo: Path, tmp_path: Path) -> None:
    log = tmp_path / "log"
    head = git(repo, "rev-parse", "HEAD")
    assert len(head) == 40

    for part in ("a", "b"):
        done = run(repo, part, log)
        assert done.returncode == 0, done.stderr + done.stdout

    batch = log / head
    assert (batch / "HEAD").read_text().strip() == head, "批次目录名与 HEAD 文件都必须是完整提交号"
    for part in ("a", "b"):
        assert (batch / f"part-{part}.head").read_text().strip() == head
        assert (batch / f"part-{part}.worktree").read_text() == ""
        # 跑完后的状态也要落盘：只记开跑前等于没复核过测试过程。
        assert (batch / f"part-{part}.head-end").read_text().strip() == head
        assert (batch / f"part-{part}.worktree-end").read_text() == ""
        assert (batch / f"part-{part}.drift").read_text().strip() == "0"
        assert (batch / f"part-{part}.exit").read_text().strip() == "0"
        assert "4 passed" in (batch / f"part-{part}.log").read_text()
        assert (batch / f"part-{part}.started").exists()
        assert (batch / f"part-{part}.finished").exists()

    listed_a = (batch / "part-a.files").read_text().split()
    listed_b = (batch / "part-b.files").read_text().split()
    assert set(listed_a).isdisjoint(listed_b)
    assert set(listed_a) | set(listed_b) == {f"tests/test_{name}.py" for name in FILES}

    verify = run(repo, "verify", log)
    assert verify.returncode == 0, verify.stderr
    assert "合计：8 passed" in verify.stdout


def test_existing_evidence_is_not_overwritten(repo: Path, tmp_path: Path) -> None:
    log = tmp_path / "log"
    assert run(repo, "a", log).returncode == 0
    batch = log / git(repo, "rev-parse", "HEAD")
    before = {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in batch.iterdir()}

    again = run(repo, "a", log)
    assert again.returncode == 73
    assert "不覆盖" in again.stderr

    after = {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in batch.iterdir()}
    assert after == before, "重跑被拒时不得改动任何已有证据"


def test_other_commit_cannot_join_a_pinned_batch(repo: Path, tmp_path: Path) -> None:
    log = tmp_path / "log"
    batch_name = "batch-fixed-name"
    assert run(repo, "a", log, {"AEVORA_TEST_BATCH": batch_name}).returncode == 0

    (repo / "backend" / "tests" / "test_alpha.py").write_text(
        "def test_ok():\n    assert True\n\ndef test_more():\n    assert True\n", encoding="utf-8"
    )
    new_head = commit(repo, "v2")
    assert new_head != git(repo, "rev-parse", f"{new_head}^")

    mixed = run(repo, "b", log, {"AEVORA_TEST_BATCH": batch_name})
    assert mixed.returncode == 71
    assert "不同版本不能混进同一批证据" in mixed.stderr
    assert not (log / batch_name / "part-b.log").exists(), "被拒时不得留下 B 片证据"
    assert not (log / new_head).exists(), "也不得偷偷新开目录把 B 片塞进去"

    verify = run(repo, "verify", log, {"AEVORA_TEST_BATCH": batch_name})
    assert verify.returncode != 0


def test_dirty_worktree_is_refused(repo: Path, tmp_path: Path) -> None:
    log = tmp_path / "log"
    target = repo / "backend" / "tests" / "test_alpha.py"
    target.write_text(target.read_text(encoding="utf-8") + "\n# 未提交的改动\n", encoding="utf-8")

    done = run(repo, "a", log)
    assert done.returncode == 70
    assert "工作区有未提交修改" in done.stderr
    assert not log.exists() or not any(log.iterdir()), "被拒时一条证据都不该写"


def test_failing_part_still_records_exit_code(repo: Path, tmp_path: Path) -> None:
    log = tmp_path / "log"
    done = run(repo, "a", log, {"FAKE_PYTHON_EXIT": "3", "FAKE_PYTHON_RESULT": "1 failed in 0.01s"})
    assert done.returncode == 3

    batch = log / git(repo, "rev-parse", "HEAD")
    assert (batch / "part-a.exit").read_text().strip() == "3"
    assert "1 failed" in (batch / "part-a.log").read_text()


def test_verify_rejects_overlapping_file_lists(repo: Path, tmp_path: Path) -> None:
    log = tmp_path / "log"
    assert run(repo, "a", log).returncode == 0
    assert run(repo, "b", log).returncode == 0
    batch = log / git(repo, "rev-parse", "HEAD")

    with (batch / "part-b.files").open("a", encoding="utf-8") as handle:
        handle.write("tests/test_alpha.py\n")

    verify = run(repo, "verify", log)
    assert verify.returncode == 1
    assert "重叠" in verify.stderr


def test_verify_rejects_part_recorded_from_another_version(repo: Path, tmp_path: Path) -> None:
    log = tmp_path / "log"
    assert run(repo, "a", log).returncode == 0
    assert run(repo, "b", log).returncode == 0
    batch = log / git(repo, "rev-parse", "HEAD")
    (batch / "part-b.head").write_text("f" * 40 + "\n", encoding="utf-8")

    verify = run(repo, "verify", log)
    assert verify.returncode == 1
    assert "不一致" in verify.stderr


def test_worktree_change_during_run_invalidates_the_part(repo: Path, tmp_path: Path) -> None:
    """测试途中改源码：开跑前干净不够，跑完必须自己判死。"""
    log = tmp_path / "log"
    target = repo / "backend" / "tests" / "test_alpha.py"
    hook = "printf '\\n# mid-run edit\\n' >> %s" % shlex.quote(str(target))

    done = run(repo, "a", log, {"FAKE_PYTHON_HOOK": hook})
    assert done.returncode == 72, done.stderr + done.stdout

    batch = log / git(repo, "rev-parse", "HEAD")
    assert (batch / "part-a.worktree").read_text() == "", "开跑时确实干净"
    assert (batch / "part-a.worktree-end").read_text().strip() == "M backend/tests/test_alpha.py"
    assert (batch / "part-a.drift").read_text().strip() == "1"
    assert (batch / "part-a.exit").read_text().strip() == "72", "最终退出码要反映不可信"
    assert (batch / "part-a.log").exists(), "证据照留，不是删掉了事"

    verify = run(repo, "verify", log)
    assert verify.returncode != 0
    assert "跑完后的工作区不干净" in verify.stderr or "drift" in verify.stderr


def test_commit_change_during_run_invalidates_the_part(repo: Path, tmp_path: Path) -> None:
    """测试途中切版本（这里是空提交）：这一片不能算作开跑那个提交的结果。"""
    log = tmp_path / "log"
    start = git(repo, "rev-parse", "HEAD")
    hook = "git -C %s commit --allow-empty -q -m mid" % shlex.quote(str(repo))

    done = run(repo, "a", log, {"FAKE_PYTHON_HOOK": hook})
    assert done.returncode == 72, done.stderr + done.stdout

    batch = log / start
    assert (batch / "part-a.head").read_text().strip() == start
    assert (batch / "part-a.head-end").read_text().strip() != start
    assert (batch / "part-a.drift").read_text().strip() == "1"

    verify = run(repo, "verify", log, {"AEVORA_TEST_BATCH": start})
    assert verify.returncode == 1
    assert "不一致" in verify.stderr or "不是" in verify.stderr


@pytest.mark.parametrize("suffix", ["worktree", "worktree-end", "head-end", "drift"])
def test_verify_rejects_missing_record(repo: Path, tmp_path: Path, suffix: str) -> None:
    """缺一份记录就不能算全量：`-s` 在文件不存在时也是假，必须逐项查存在性。"""
    log = tmp_path / "log"
    assert run(repo, "a", log).returncode == 0
    assert run(repo, "b", log).returncode == 0
    batch = log / git(repo, "rev-parse", "HEAD")
    (batch / f"part-b.{suffix}").unlink()

    verify = run(repo, "verify", log)
    assert verify.returncode == 1, verify.stdout + verify.stderr
    assert f"part-b.{suffix}" in verify.stderr
    assert "缺" in verify.stderr


def test_nested_suite_files_are_run_and_missing_evidence_fails(repo: Path, tmp_path: Path) -> None:
    nested = ["tests/migrations/test_upgrade.py", "tests/studio/test_editor.py",
              "tests/regressions/older/test_budget.py"]
    for name in [*nested, "tests/regressions/fixtures.py", "tests/test_data/helper.py"]:
        target = repo / "backend" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("def test_ok(): pass\n", encoding="utf-8")
    head = commit(repo, "nested test layout")
    log = tmp_path / "log"
    paths = []
    for part in ("a", "b"):
        args = tmp_path / f"{part}.args"
        result = run(repo, part, log, {"FAKE_PYTHON_HOOK": 'printf "%s\\n" "$@" > ' + shlex.quote(str(args))})
        assert result.returncode == 0, result.stderr
        manifest = log / head / f"part-{part}.files"
        listed = manifest.read_text().splitlines()
        assert [a for a in args.read_text().splitlines() if a.startswith("tests/")] == listed
        paths.extend(listed)
    assert sorted(paths) == sorted(nested + [f"tests/test_{name}.py" for name in FILES])
    assert run(repo, "verify", log).returncode == 0
    for part in ("a", "b"):
        manifest = log / head / f"part-{part}.files"
        manifest.write_text(manifest.read_text().replace(nested[-1] + "\n", ""))
    assert run(repo, "verify", log).returncode == 1
