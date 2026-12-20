"""scripts/frontend-accept.sh 的证据保护：运行目录独占创建、跑完复核版本与工作区。

在临时 git 仓库里跑真脚本，只把 npm 与 tsc 换成桩：桩按 ``FAKE_NPM_FAIL`` 决定哪个
阶段失败，按 ``FAKE_NPM_HOOK`` 在"跑测试"期间动一下工作区，用来复现"早期阶段失败
后重跑"和"跑到一半改源码"两种场景，不碰真实前端目录与真实证据目录。
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "frontend-accept.sh"

NPM_STUB = """#!/bin/sh
script=""
for arg in "$@"; do
  case "$arg" in
    run|--silent|--) ;;
    *) [ -n "$script" ] || script="$arg" ;;
  esac
done
outdir=""
prev=""
for arg in "$@"; do
  [ "$prev" = "--outDir" ] && outdir="$arg"
  prev="$arg"
done
if [ -n "$outdir" ]; then
  mkdir -p "$outdir"
  printf 'built' > "$outdir/index.html"
fi
if [ -n "${FAKE_NPM_HOOK:-}" ]; then eval "$FAKE_NPM_HOOK"; fi
if [ -n "${FAKE_NPM_FAIL:-}" ] && [ "$script" = "$FAKE_NPM_FAIL" ]; then
  printf 'fake npm: %s failed\\n' "$script"
  exit 1
fi
printf 'fake npm: %s ok\\n' "$script"
exit 0
"""

TSC_STUB = """#!/bin/sh
printf 'fake tsc: ok\\n'
exit "${FAKE_TSC_EXIT:-0}"
"""


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    (root / "bin").mkdir()
    (root / "frontend" / "node_modules" / ".bin").mkdir(parents=True)
    (root / "frontend" / "src").mkdir(parents=True)
    shutil.copy2(SCRIPT, root / "scripts" / "frontend-accept.sh")
    (root / "frontend" / "src" / "app.txt").write_text("初始内容\n", encoding="utf-8")
    # node_modules 不入库：既要让脚本看到它存在，又要能在"删掉它"的用例里保持工作区干净。
    (root / ".gitignore").write_text("frontend/node_modules/\n", encoding="utf-8")
    npm = root / "bin" / "npm"
    npm.write_text(NPM_STUB, encoding="utf-8")
    npm.chmod(0o755)
    tsc = root / "frontend" / "node_modules" / ".bin" / "tsc"
    tsc.write_text(TSC_STUB, encoding="utf-8")
    tsc.chmod(0o755)
    git(root, "init", "-q")
    git(root, "config", "user.email", "qa@example.invalid")
    git(root, "config", "user.name", "qa")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "v1")
    return root


def run(repo: Path, log_dir: Path, extra: dict[str, str] | None = None):
    env = {**os.environ, "AEVORA_TEST_LOG_DIR": str(log_dir)}
    env["PATH"] = "%s%s%s" % (repo / "bin", os.pathsep, env.get("PATH", ""))
    env.pop("FAKE_NPM_FAIL", None)
    env.pop("FAKE_NPM_HOOK", None)
    env.pop("FAKE_TSC_EXIT", None)
    env.update(extra or {})
    return subprocess.run(
        ["bash", str(repo / "scripts" / "frontend-accept.sh")],
        capture_output=True,
        text=True,
        env=env,
        timeout=180,
    )


def test_full_run_records_pre_and_post_state(repo: Path, tmp_path: Path) -> None:
    log = tmp_path / "log"
    head = git(repo, "rev-parse", "HEAD")

    done = run(repo, log)
    assert done.returncode == 0, done.stderr + done.stdout

    target = log / "frontend" / head
    assert (target / "HEAD").read_text().strip() == head
    assert (target / "worktree").read_text() == "", "开跑时工作区干净（零字节）"
    assert (target / "HEAD-end").read_text().strip() == head
    assert (target / "worktree-end").read_text() == "", "跑完后工作区仍干净（零字节）"
    assert (target / "drift").read_text().strip() == "0"
    assert not (target / "ABORTED").exists()

    summary = (target / "SUMMARY").read_text()
    assert "drift=0" in summary
    assert "跑后复核" in summary
    assert (target / "started").exists() and (target / "finished").exists()
    assert sorted(p.stem for p in target.glob("*.exit")) == sorted(
        [
            "unit-api",
            "unit-markdown",
            "tsc",
            "build",
            "browser-stream",
            "browser-markdown",
            "browser-chat-layout",
            "browser-cache",
            "browser-starcore",
        ]
    )


def test_early_stage_failure_is_not_overwritten_on_rerun(repo: Path, tmp_path: Path) -> None:
    """单元测试先挂：那时还没有 SUMMARY／build.exit，重跑绝不能把失败证据盖掉。"""
    log = tmp_path / "log"
    head = git(repo, "rev-parse", "HEAD")

    first = run(repo, log, {"FAKE_NPM_FAIL": "test:api"})
    assert first.returncode == 1, first.stderr + first.stdout

    target = log / "frontend" / head
    assert target.is_dir()
    assert not (target / "SUMMARY").exists(), "早期失败时本来就没有 SUMMARY"
    assert "unit-api" in (target / "ABORTED").read_text()
    assert (target / "unit-api.exit").read_text().strip() == "1"
    kept = {
        path.name: (path.read_bytes(), path.stat().st_mtime_ns)
        for path in target.iterdir()
    }

    second = run(repo, log)  # 这次会"成功"，但不许动上一次的目录
    assert second.returncode == 73, second.stderr + second.stdout
    assert "已存在" in second.stderr

    after = {
        path.name: (path.read_bytes(), path.stat().st_mtime_ns)
        for path in target.iterdir()
    }
    assert after == kept, "被拒时不得改动任何已有证据"


def test_existing_directory_without_any_marker_blocks_run(repo: Path, tmp_path: Path) -> None:
    """判据是目录本身，不是 SUMMARY：手建的目录同样拦。"""
    log = tmp_path / "log"
    head = git(repo, "rev-parse", "HEAD")
    target = log / "frontend" / head
    target.mkdir(parents=True)

    done = run(repo, log)
    assert done.returncode == 73, done.stderr + done.stdout
    assert list(target.iterdir()) == [], "被拒时不该往里写东西"


def test_worktree_change_during_run_invalidates_the_run(repo: Path, tmp_path: Path) -> None:
    log = tmp_path / "log"
    head = git(repo, "rev-parse", "HEAD")
    victim = repo / "frontend" / "src" / "app.txt"
    hook = "printf '改\\n' >> %s" % shlex.quote(str(victim))

    done = run(repo, log, {"FAKE_NPM_HOOK": hook})
    assert done.returncode == 72, done.stderr + done.stdout

    target = log / "frontend" / head
    assert (target / "worktree").read_text() == "", "开跑时确实干净"
    assert (target / "worktree-end").read_text().strip() == "M frontend/src/app.txt"
    assert (target / "drift").read_text().strip() == "1"
    assert "无效" in (target / "SUMMARY").read_text()
    assert "无效" in done.stderr


def test_commit_change_during_run_invalidates_the_run(repo: Path, tmp_path: Path) -> None:
    log = tmp_path / "log"
    head = git(repo, "rev-parse", "HEAD")
    hook = "git -C %s commit --allow-empty -q -m mid" % shlex.quote(str(repo))

    done = run(repo, log, {"FAKE_NPM_HOOK": hook})
    assert done.returncode == 72, done.stderr + done.stdout

    target = log / "frontend" / head
    assert (target / "HEAD-end").read_text().strip() != head
    assert (target / "drift").read_text().strip() == "1"


def test_dirty_worktree_is_refused_before_creating_the_directory(
    repo: Path, tmp_path: Path
) -> None:
    log = tmp_path / "log"
    victim = repo / "frontend" / "src" / "app.txt"
    victim.write_text("未提交的改动\n", encoding="utf-8")

    done = run(repo, log)
    assert done.returncode == 70, done.stderr + done.stdout
    assert not (log / "frontend").exists(), "被拒时连目录都不该建"


def test_missing_node_modules_is_refused_before_creating_the_directory(
    repo: Path, tmp_path: Path
) -> None:
    """环境缺失要挡在建目录之前，否则一个空目录会把装好依赖后的重跑也堵死。"""
    log = tmp_path / "log"
    shutil.rmtree(repo / "frontend" / "node_modules")

    done = run(repo, log)
    assert done.returncode == 68, done.stderr + done.stdout
    assert not (log / "frontend").exists()
