"""执行器加固回归：2026-12-04 两次审查提出的问题逐项复现。

每条用例对应审查里的一条结论，用合成文件与合成目录跑，不读真实凭据、
不写正式源码。包装脚本的用例只跑内层脚本／受控副本，不挂载、不提权。
"""
from __future__ import annotations

import errno
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading

import pytest

from app.errors import InvalidRequest
from app.services import daily_executor as executor

import exec_harness

ROOT = Path(__file__).resolve().parents[2]


def _script(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), ROOT / "scripts" / name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def sandbox(settings, tmp_path, monkeypatch):
    monkeypatch.setenv("AEVORA_EXEC_ENABLED", "1")
    monkeypatch.setattr(executor, "ENV_ROOT", tmp_path / "envs")
    exec_harness.install(monkeypatch)
    env = executor.ensure_persona_workspace("persona")
    module = exec_harness.sandbox_module()
    module.RO_CONF = "/nonexistent/exec-ro-mounts.conf"
    call = lambda name, args: executor.call(settings, "persona", "session", name, args)
    return module, env, call


# --- 审查 3：解析与打开之间的父目录交换 -----------------------------------

def test_parent_swapped_after_resolution_cannot_escape(sandbox, tmp_path, monkeypatch):
    """解析完成后再把父目录换成外部链接，必须读不到根外内容。

    这是审查复现的那个真实时序：旧实现先 realpath、再按路径 open，中间那段
    空档足够把 parent 换掉。现在解析只做词法选根，真正的打开由内核按
    RESOLVE_BENEATH 相对描述符完成，换链接只会得到 EXDEV。
    """
    module, env, call = sandbox
    (env / "parent").mkdir()
    (env / "parent" / "x.txt").write_text("SENTINEL inside")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.txt").write_text("SENTINEL outside")

    real_locate = module.locate

    def racing(raw, *, write=False):
        root, relative = real_locate(raw, write=write)
        (env / "parent").rename(env / "original")
        (env / "parent").symlink_to(outside, target_is_directory=True)
        return root, relative

    monkeypatch.setattr(module, "locate", racing)
    with pytest.raises(InvalidRequest):
        call("read_file", {"path": "parent/x.txt"})
    assert (outside / "x.txt").read_text() == "SENTINEL outside"
    assert (env / "original" / "x.txt").read_text() == "SENTINEL inside"


def test_write_through_swapped_parent_cannot_create_outside_file(sandbox, tmp_path, monkeypatch):
    module, env, call = sandbox
    (env / "dir").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    real_locate = module.locate

    def racing(raw, *, write=False):
        root, relative = real_locate(raw, write=write)
        (env / "dir").rename(env / "dir-original")
        (env / "dir").symlink_to(outside, target_is_directory=True)
        return root, relative

    monkeypatch.setattr(module, "locate", racing)
    with pytest.raises(InvalidRequest):
        call("write_file", {"path": "dir/planted.txt", "content": "SENTINEL"})
    assert not (outside / "planted.txt").exists()


def test_link_chain_depth_is_bounded(sandbox):
    """自指链接不能把解析拖成死循环。"""
    module, env, call = sandbox
    (env / "a").symlink_to("b")
    (env / "b").symlink_to("a")
    with pytest.raises(InvalidRequest, match="链接"):
        call("read_file", {"path": "a"})


def test_absolute_link_outside_root_is_rejected(sandbox, tmp_path):
    module, env, call = sandbox
    outside = tmp_path / "outside.txt"
    outside.write_text("SENTINEL outside")
    (env / "escape.txt").symlink_to(outside)
    with pytest.raises(InvalidRequest):
        call("read_file", {"path": "escape.txt"})
    assert outside.read_text() == "SENTINEL outside"


def test_relative_link_pointing_upward_is_rejected(sandbox, tmp_path):
    module, env, call = sandbox
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.txt").write_text("SENTINEL outside")
    (env / "up").symlink_to("../outside")
    with pytest.raises(InvalidRequest, match="上级目录|超出"):
        call("list_dir", {"path": "up"})


# --- 审查 4：并发编辑丢改动 ------------------------------------------------

def test_concurrent_edits_are_serialised_end_to_end(sandbox):
    """两处独立编辑都返回成功时，两处改动必须都在。

    旧实现的锁只在写入前拿，两个会话各自读完再写，后写的整段覆盖前一次。
    现在锁覆盖「读—查—改—写」全程。
    """
    module, env, call = sandbox
    call("write_file", {"path": "doc.txt", "content": "alpha\nbeta\ngamma\n"})
    results = []
    errors = []

    def edit(old, new):
        try:
            results.append(call("edit_file", {"path": "doc.txt", "old": old, "new": new}))
        except Exception as exc:  # noqa: BLE001 - 失败也要记下来，供断言
            errors.append(exc)

    threads = [threading.Thread(target=edit, args=("alpha", "ALPHA")),
               threading.Thread(target=edit, args=("gamma", "GAMMA"))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors, errors
    assert len(results) == 2
    text = (env / "doc.txt").read_text()
    assert "ALPHA" in text and "GAMMA" in text


def test_concurrent_writes_leave_one_complete_document(sandbox):
    module, env, call = sandbox
    payloads = ["SENTINEL-%d\n" % index * 200 for index in range(6)]
    threads = [threading.Thread(target=call, args=("write_file",
                                                   {"path": "many.txt", "content": body}))
               for body in payloads]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    final = (env / "many.txt").read_text()
    assert final in payloads
    leftovers = [name for name in os.listdir(env) if name.startswith(".aevora-tmp")]
    assert leftovers == []


# --- 审查 5：编辑大文件静默截断 -------------------------------------------

def test_edit_refuses_oversized_file_and_leaves_it_untouched(sandbox):
    module, env, call = sandbox
    filler = "a" * (2_000_107 - len("SENTINEL\n"))
    body = (filler + "SENTINEL\n").encode()
    (env / "big.txt").write_bytes(body)
    with pytest.raises(InvalidRequest, match="上限"):
        call("edit_file", {"path": "big.txt", "old": "SENTINEL", "new": "changed"})
    assert (env / "big.txt").stat().st_size == len(body)
    assert (env / "big.txt").read_bytes().endswith(b"SENTINEL\n")


def test_read_file_flags_truncation_of_the_file_itself(sandbox):
    module, env, call = sandbox
    (env / "long.txt").write_text("x" * 1_700_000)
    result = call("read_file", {"path": "long.txt", "limit": 5})
    assert result["truncated"] is True
    assert result["file_bytes"] == 1_700_000


# --- 审查 1：只读锚点必须在载荷启动前拆掉 ---------------------------------

def _inner_script():
    script = (ROOT / "scripts/aevora-exec").read_text()
    return script.split("/bin/bash -euc '", 1)[1].split("' </dev/null", 1)[0]


def test_read_only_anchors_are_unmounted_before_the_payload(tmp_path):
    tools = tmp_path / "bin"
    tools.mkdir()
    log = tmp_path / "calls.log"
    for name in ("mount", "umount"):
        helper = tools / name
        helper.write_text("#!/bin/sh\nprintf '%s %s\\n' " + name + " \"$*\" >> " +
                          str(log) + "\nexit 0\n")
        helper.chmod(0o755)
    # 载荷启动前会 setpriv 丢能力；测试以普通用户跑，换成一个只保留命令的桩，
    # 让我们关心的「锚点先拆、载荷后跑」顺序能被观察到。
    setpriv = tools / "setpriv"
    setpriv.write_text("#!/bin/bash\nshift 4\nexec \"$@\"\n")
    setpriv.chmod(0o755)
    source = tmp_path / "source"
    source.mkdir()
    (source / "app.py").write_text("SENTINEL")
    ro_conf = tmp_path / "ro.conf"
    ro_conf.write_text(str(source) + "\n")
    marker = tmp_path / "payload-ran"
    env = {**os.environ, "PATH": str(tools) + ":/usr/bin:/bin",
           "HOME": str(tmp_path), "AEVORA_WORKSPACE": str(tmp_path),
           "AEVORA_EXEC_ROOT": str(tmp_path), "AEVORA_RO_CONF": str(ro_conf),
           "AEVORA_ATTACH_MAP": "", "AEVORA_DNS_SOURCE": "", "AEVORA_DNS_TARGET": "",
           "AEVORA_EXEC_CWD": str(tmp_path),
           "AEVORA_EXEC_CMD": "printf 'payload\\n' >> %s && touch %s" % (log, marker),
           "AEVORA_EXEC_PROBE_PORT": "0"}
    result = subprocess.run(["/bin/bash", "-euc", _inner_script()], env=env,
                            capture_output=True)
    assert result.returncode == 0, result.stderr.decode()
    assert marker.exists()
    calls = log.read_text().splitlines()
    unmounts = [line for line in calls if line.startswith("umount ")]
    assert unmounts, calls
    # 中转锚点一定被拆掉了，而且拆在载荷之前：日志里载荷那行必须在所有
    # umount 之后。
    assert any(re.search(r"/aevora-ro\.[^/]+/ro-0$", line) for line in unmounts), calls
    assert calls[-1] == "payload", calls
    assert all(line.startswith(("mount ", "umount ")) for line in calls[:-1])


# --- 审查 2：stdio 不拿日常源码白名单 -------------------------------------

def _capture_wrapper_argv(broker, monkeypatch):
    seen = {}

    class Stop(Exception):
        pass

    def fake_popen(argv, **kwargs):
        seen["argv"] = argv
        raise Stop

    monkeypatch.setattr(broker.subprocess, "Popen", fake_popen)
    return seen, Stop


@pytest.mark.parametrize("action,expected", [("stdio", "stdio"), ("shell", "daily"), ("fs", "daily")])
def test_only_shell_and_fs_receive_the_daily_source_allowlist(
        tmp_path, monkeypatch, action, expected):
    broker = _script("aevora-exec-broker.py")
    monkeypatch.setattr(broker, "validate", lambda data: ("/tmp", "/tmp", 5))
    monkeypatch.setattr(broker, "attachment_map", lambda data: ([], []))
    monkeypatch.setattr(broker, "STAGE_ROOT", str(tmp_path))
    seen, stop = _capture_wrapper_argv(broker, monkeypatch)
    data = {"action": action, "command": "true", "op": "read_file", "args": {},
            "manifest": {"command": "/bin/true", "args": [], "env": {}},
            "requests": "{}", "ro_conf": broker.RO_CONF}
    with pytest.raises(stop):
        broker.execute(data)
    argv = seen["argv"]
    conf = argv[argv.index("--ro-conf") + 1]
    if expected == "stdio":
        assert conf == broker.STDIO_RO_CONF
        assert conf != broker.RO_CONF
    else:
        assert conf == broker.RO_CONF


def test_attachments_are_staged_concurrently_without_losing_one(tmp_path, monkeypatch):
    broker = _script("aevora-exec-broker.py")
    stage = tmp_path / "stage"
    stage.mkdir()
    monkeypatch.setattr(broker, "STAGE_ROOT", str(stage))
    source = tmp_path / "src.txt"
    source.write_text("SENTINEL payload")
    info = os.lstat(source)
    results = []
    errors = []

    def stage_once():
        try:
            results.append(broker._stage_attachment(str(source), "报告 v1.txt", info))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=stage_once) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors, errors
    assert len(results) == 4 and all(isinstance(item, str) for item in results)
    assert len(set(results)) == 1
    assert Path(results[0]).read_text() == "SENTINEL payload"


def test_unusable_attachment_is_reported_as_a_warning(tmp_path, monkeypatch):
    broker = _script("aevora-exec-broker.py")
    media = tmp_path / "media"
    media.mkdir()
    monkeypatch.setattr(broker, "MEDIA_ROOT", str(media))
    monkeypatch.setattr(broker, "STAGE_ROOT", str(tmp_path / "stage"))
    lines, warnings = broker.attachment_map({"attachments": [
        {"asset_id": "asset1", "relpath": "gone.txt", "name": "报告.txt"}]})
    assert lines == []
    assert warnings and warnings[0]["asset_id"] == "asset1"


# --- 审查 6：JSON 形态的凭据也要脱敏 -------------------------------------

@pytest.mark.parametrize("line", [
    '{"api_key":"synthetic-only-value"}',
    '{"password": "synthetic-only-value"}',
    "{'token': 'synthetic-only-value'}",
    'level=info msg="ok" api_key="synthetic-only-value"',
    '{"client_secret":"synthetic-only-value","user":"x"}',
])
def test_redaction_covers_quoted_and_json_credentials(line):
    broker = _script("aevora-exec-broker.py")
    assert "synthetic-only-value" not in broker.redact(line)


def test_redaction_keeps_unrelated_fields_readable():
    broker = _script("aevora-exec-broker.py")
    text = '{"level":"info","msg":"started","pid":42}'
    assert broker.redact(text) == text


# --- 审查 8：IP 枚举失败必须拒绝启动 --------------------------------------

def test_missing_ip_command_refuses_to_start(tmp_path):
    script = (ROOT / "scripts/aevora-exec").read_text()
    fake_ip = tmp_path / "ip"
    fake_ip.write_text("#!/bin/sh\nexit 1\n")
    fake_ip.chmod(0o755)
    patched = script.replace(
        "for candidate in /usr/sbin/ip /sbin/ip /usr/bin/ip /bin/ip; do",
        'for candidate in "' + str(fake_ip) + '"; do')
    assert patched != script
    executor_root = tmp_path / "srv"
    env_dir = executor_root / "persona" / "session"
    env_dir.mkdir(parents=True)
    wrapper = tmp_path / "wrapper"
    wrapper.write_text(patched)
    wrapper.chmod(0o755)
    result = subprocess.run(
        [str(wrapper), "--task-id", "t1", "--env", str(env_dir),
         "--cwd", str(env_dir), "--timeout", "5", "--ro-conf", "/dev/null",
         "--", "touch " + str(tmp_path / "payload-ran")],
        env={**os.environ, "AEVORA_EXEC_ROOT": str(executor_root)},
        capture_output=True)
    assert result.returncode == 69
    assert "枚举" in result.stderr.decode()
    assert not (tmp_path / "payload-ran").exists()


# --- 复核 2：上线操作单里的验收载荷必须真的能被 broker 接受 ----------------

def test_host_acceptance_payload_matches_the_broker_protocol(tmp_path, monkeypatch):
    """操作单曾写成 {"action":"host","query":{...}}，broker 会直接拒绝。

    这里把「操作单里那一段」当契约测：正确的 action/env/op/args 形状要过校验，
    旧写法必须被拒，避免文档再漂回一个跑不通的示例。
    """
    broker = _script("aevora-exec-broker.py")
    monkeypatch.setattr(broker, "EXEC_ROOT", str(tmp_path))
    monkeypatch.setattr(broker.pwd, "getpwnam", lambda _: type("P", (), {"pw_uid": os.getuid()}))
    tmp_path.chmod(0o750)
    (tmp_path / "persona").mkdir(mode=0o750)
    env = tmp_path / "persona" / "session"
    env.mkdir(mode=0o770)
    good = {"action": "host", "env": str(env), "cwd": str(env),
            "op": "services", "args": {}, "timeout": 60}
    assert broker.validate(good)[2] == 60
    stale = {"action": "host", "query": {"kind": "services"}}
    with pytest.raises(ValueError):
        broker.validate(stale)
    with pytest.raises(ValueError, match="未知的只读查询"):
        broker.validate({**good, "op": "restart"})


# --- 复核 3：卸载演练实例不动共享组 ---------------------------------------

def test_uninstall_keeps_shared_group_for_namespaced_installs():
    script = (ROOT / "scripts/install_executor.sh").read_text()
    assert re.search(
        r'if \[\[ "\$UNIT_STEM" == aevora-exec && "\$EXEC_ROOT" == /srv/aevora-env \]\]; then\s*\n'
        r'\s*gpasswd -d "\$API_USER" "\$RUNNER_USER"', script), \
        "gpasswd 必须在默认命名空间分支内，否则卸载演练实例会摘掉正式依赖的组"


# --- 三次复核 P1-1：新建目录与 glob 枚举同样要保持锚定 ---------------------

def test_new_directory_is_opened_without_following(sandbox, tmp_path, monkeypatch):
    """mkdir 与 open 之间把新目录换成外部链接，不能把文件写到根外。

    上一版在建目录后补的 open 少了 O_NOFOLLOW，chmod 又是按名字做的：交换
    一次就能顺着外部目录写出去（复现里 outside/planted.txt 真的出现了）。
    现在新建与已存在走同一条安全打开，权限也只按描述符改。
    """
    module, env, call = sandbox
    outside = tmp_path / "outside"
    outside.mkdir()
    real_mkdir = os.mkdir

    def racing_mkdir(path, mode=0o777, *, dir_fd=None):
        real_mkdir(path, mode, dir_fd=dir_fd)
        # 目录刚建好、还没打开：把它换成指向外面的链接。
        os.rmdir(path, dir_fd=dir_fd)
        os.symlink(str(outside), path, dir_fd=dir_fd)

    monkeypatch.setattr(module.os, "mkdir", racing_mkdir)
    with pytest.raises(InvalidRequest) as excinfo:
        call("write_file", {"path": "fresh/planted.txt", "content": "LEAK"})
    # O_DIRECTORY|O_NOFOLLOW 撞链接时内核回 ENOTDIR，所以拒绝文案是"不是目录"；
    # 重点是没跟进去，不是具体措辞。
    assert "不是目录" in str(excinfo.value) or "超出执行环境范围" in str(excinfo.value)
    assert not (outside / "planted.txt").exists()


def test_glob_enumeration_keeps_the_directory_anchor(sandbox, tmp_path, monkeypatch):
    """glob 曾在"验证目录"之后退回字符串遍历，起始目录换成外链就能列出根外文件名。

    现在枚举全程用已锚定的描述符，子目录也用 O_NOFOLLOW 从父描述符打开；
    手里那个 fd 指向的仍是交换前的目录，根外的名字不可能进来。
    """
    module, env, call = sandbox
    (env / "docs").mkdir()
    (env / "docs" / "inside.txt").write_text("inside")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret-name.txt").write_text("x")

    real_open_dir = module.open_dir
    state = {"swapped": False}

    def swap_after_open(root, relative, *, create=False):
        fd = real_open_dir(root, relative, create=create)
        if not state["swapped"] and relative == "docs":
            state["swapped"] = True
            os.rename(env / "docs", env / "docs-away")   # 手里的 fd 仍指向它
            (env / "docs").symlink_to(outside)
        return fd

    monkeypatch.setattr(module, "open_dir", swap_after_open)
    out = call("glob", {"path": "docs", "pattern": "*.txt"})
    names = [os.path.basename(path) for path in out["matches"]]
    assert "secret-name.txt" not in names, "枚举跟进了根外的链接"
    assert "inside.txt" in names


# --- 三次复核 P1-2：两次地址枚举各看各的退出码 ----------------------------

@pytest.mark.parametrize("broken", ["-4", "-6"])
def test_address_enumeration_failure_per_family_refuses_to_start(tmp_path, broken):
    """一条 ip 命令失败、另一条成功时不能一路放行。

    旧写法把 -4 与 -6 塞进同一个 $()，只有最后一条的退出码算数：IPv4 失败、
    IPv6 成功就只留下 IPv6，本机公网 IPv4 漏掉，只剩回环防护。两次枚举现在
    分别检查退出码。
    """
    script = (ROOT / "scripts/aevora-exec").read_text()
    fake_ip = tmp_path / "ip"
    fake_ip.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "%s" ]; then exit 2; fi\n'
        'echo "2: eth0    inet6 2001:db8::9/64 scope global"\n' % broken)
    fake_ip.chmod(0o755)
    patched = script.replace(
        "for candidate in /usr/sbin/ip /sbin/ip /usr/bin/ip /bin/ip; do",
        'for candidate in "' + str(fake_ip) + '"; do')
    assert patched != script
    executor_root = tmp_path / "srv"
    env_dir = executor_root / "persona" / "session"
    env_dir.mkdir(parents=True)
    wrapper = tmp_path / "wrapper"
    wrapper.write_text(patched)
    wrapper.chmod(0o755)
    result = subprocess.run(
        [str(wrapper), "--task-id", "t1", "--env", str(env_dir),
         "--cwd", str(env_dir), "--timeout", "5", "--ro-conf", "/dev/null",
         "--", "touch " + str(tmp_path / "payload-ran")],
        env={**os.environ, "AEVORA_EXEC_ROOT": str(executor_root)},
        capture_output=True)
    assert result.returncode == 69, result.stderr
    assert "枚举失败" in result.stderr.decode()
    assert not (tmp_path / "payload-ran").exists()


# --- 三次复核 P2-1：链接解析与锁键统一到同一真实目标 ----------------------

def test_edit_follows_two_level_file_links(sandbox):
    """top -> mid -> real.txt：编辑 top 必须改到 real.txt，中间链接要留着。

    只展开一层会把 mid 替换成普通文件、real.txt 保持旧值，调用方还收到 ok。
    """
    module, env, call = sandbox
    (env / "real.txt").write_text("value: old\n")
    (env / "mid").symlink_to("real.txt")
    (env / "top").symlink_to("mid")
    out = call("edit_file", {"path": "top", "old": "old", "new": "new"})
    assert "new" in out["diff"]
    assert (env / "real.txt").read_text() == "value: new\n"
    assert (env / "mid").is_symlink(), "中间层链接被替换成了普通文件"
    assert (env / "top").is_symlink()


def test_concurrent_edits_through_directory_alias_share_one_lock(sandbox):
    """alias/doc.txt 与 real/doc.txt 是同一个文件，必须落进同一把锁。

    锁键取解析后的真实路径；按别名各拿一把锁时，两处改动只会剩一处。
    """
    module, env, call = sandbox
    (env / "real").mkdir()
    (env / "real" / "doc.txt").write_text("alpha\nbeta\n")
    (env / "alias").symlink_to("real")
    results, errors = [], []

    def edit(path, old, new):
        try:
            results.append(call("edit_file", {"path": path, "old": old, "new": new}))
        except Exception as exc:  # noqa: BLE001 - 失败也要记下来，供断言
            errors.append(exc)

    threads = [
        threading.Thread(target=edit, args=("alias/doc.txt", "alpha", "ALPHA")),
        threading.Thread(target=edit, args=("real/doc.txt", "beta", "BETA")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors, errors
    assert len(results) == 2
    text = (env / "real" / "doc.txt").read_text()
    assert "ALPHA" in text and "BETA" in text


# --- 三次复核 P2-2：提交失败要清掉本次临时文件 ----------------------------

def test_failed_write_removes_its_temporary_file(sandbox, monkeypatch):
    """磁盘满时原文件保住，本次临时文件也必须清掉。

    上一版只在成功路径收尾：ENOSPC 之后 `.aevora-tmp-*` 里留着半个正文。
    """
    module, env, call = sandbox
    (env / "doc.txt").write_text("keep me")

    def full(fd, data):
        os.write(fd, b"partial")            # 先落一点，再报满
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(module, "write_all", full)
    with pytest.raises((OSError, InvalidRequest)):
        call("write_file", {"path": "doc.txt", "content": "x" * 200})
    assert (env / "doc.txt").read_text() == "keep me"
    assert [name for name in os.listdir(env) if name.startswith(".aevora-tmp")] == []


def test_failed_rename_removes_its_temporary_file(sandbox, monkeypatch):
    module, env, call = sandbox
    (env / "doc.txt").write_text("keep me")

    def refuse(*args, **kwargs):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(module.os, "rename", refuse)
    with pytest.raises((OSError, InvalidRequest)):
        call("write_file", {"path": "doc.txt", "content": "new"})
    assert (env / "doc.txt").read_text() == "keep me"
    assert [name for name in os.listdir(env) if name.startswith(".aevora-tmp")] == []
