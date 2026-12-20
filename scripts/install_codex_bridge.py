#!/usr/bin/env python3
"""Prepare a reviewable test-only bridge. Default is a read-only preflight.

--apply installs files, never starts/enables services, logs in, or changes API env.
"""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import pwd
import shutil
import subprocess
import sys

REPO=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(REPO/'backend'))
from codex_bridge.isolation import Config
from codex_bridge.auth_cache import read_login


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--apply',action='store_true')
    p.add_argument('--binary',default=shutil.which('codex'))
    p.add_argument('--model',default='')
    p.add_argument('--reuse-cli-login',type=Path,help='明确指定现有CLI auth.json；只复用访问凭据，不复制刷新凭据')
    args=p.parse_args()
    user=pwd.getpwnam('ubuntu')
    binary=Path(args.binary).resolve() if args.binary else Path('/nonexistent')
    if not binary.is_file() or not os.access(binary,os.X_OK):p.error('需要已安装的 Codex CLI 绝对路径')
    companion=binary.parent/'codex-code-mode-host'
    if not companion.is_file() or not os.access(companion,os.X_OK):p.error('缺少与 CLI 配套的 codex-code-mode-host')
    if not Path('/usr/bin/bwrap').exists():p.error('需要 bubblewrap')
    cfg=Config(work=Path('/opt/Aevora-test'),state=Path('/opt/Aevora-codex-state'),binary=binary,
               socket=Path('/run/aevora-codex/bridge.sock'),api_uid=user.pw_uid,
               model=args.model,runtime=Path('/opt/Aevora-test-run/venv312'),
               node=Path('/opt/node-v22.23.3-linux-x64'),
               browsers=Path('/home/ubuntu/.cache/ms-playwright') if Path('/home/ubuntu/.cache/ms-playwright').is_dir() else None)
    # Validate Git as the worktree owner; root must not disable Git ownership checks.
    installer_uid=os.geteuid()
    try:
        if installer_uid==0:os.seteuid(user.pw_uid)
        cfg.check()
    finally:
        if installer_uid==0:os.seteuid(installer_uid)
    account=''
    if args.reuse_cli_login:
        source=args.reuse_cli_login
        if not source.is_absolute() or source.is_symlink() or source.parent.resolve()!=source.parent or source.name!='auth.json': p.error('登录来源必须是绝对真实路径的 auth.json')
        if any(c in str(source.parent) for c in '\n\r\t %:\\'):p.error('登录路径包含不支持的字符')
        try: _,account=read_login(source,user.pw_uid)
        except Exception:p.error('现有CLI登录不可复用，请检查有效期、文件权限和账号状态')
        if Path('/etc/systemd/system/aevora-codex.service.d/login.conf').exists():p.error('登录挂载配置已存在，拒绝覆盖')
    for runtime in (cfg.runtime,cfg.node):
        if not runtime.is_dir():p.error(f'依赖目录不存在：{runtime}')
    version=subprocess.check_output([str(binary),'--version'],text=True).strip()
    print(json.dumps({'preflight':'ok','cli':version,'work':str(cfg.work),'branch':'test',
                      'state':str(cfg.state),'model':cfg.model or 'CLI default','publish_allowed':False,'reuse_cli_login':bool(args.reuse_cli_login)},ensure_ascii=False))
    if not args.apply:return
    if os.geteuid()!=0:p.error('--apply 需要 root 安装固定服务文件；不会启动服务')
    dest=Path('/usr/local/lib/aevora-codex')
    if any(path.exists() for path in (dest,Path('/etc/aevora-codex.json'),Path('/etc/systemd/system/aevora-codex.service'))):
        p.error('安装文件已存在；先核对现有版本与备份，不自动覆盖')
    dest.mkdir(mode=0o755)
    shutil.copytree(REPO/'backend/codex_bridge',dest/'codex_bridge',ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
    shutil.copyfile(binary,dest/'codex');(dest/'codex').chmod(0o755)
    shutil.copyfile(companion,dest/'codex-code-mode-host');(dest/'codex-code-mode-host').chmod(0o755)
    (dest/'entry.py').write_text('import sys\nfrom pathlib import Path\nsys.path.insert(0,str(Path(__file__).resolve().parent))\nfrom codex_bridge.server import main\nmain()\n')
    for path in (dest,*(dest/'codex_bridge').rglob('*')):
        path.chmod(0o755 if path.is_dir() else 0o644)
    config={'work':str(cfg.work),'state':str(cfg.state),'binary':str(dest/'codex'),'socket':str(cfg.socket),
            'api_uid':cfg.api_uid,'model':cfg.model,'runtime':str(cfg.runtime),'node':str(cfg.node),
            'browsers':'/run/aevora-codex-browsers' if cfg.browsers else None,
            'auth_source':'/run/aevora-codex-login/auth.json' if args.reuse_cli_login else None,'auth_account':account}
    conf=Path('/etc/aevora-codex.json')
    if conf.exists():p.error('配置文件已存在，拒绝覆盖')
    conf.write_text(json.dumps(config,ensure_ascii=False,indent=2)+'\n');conf.chmod(0o644)
    unit=Path('/etc/systemd/system/aevora-codex.service')
    if unit.exists():p.error('服务单元已存在，拒绝覆盖')
    shutil.copyfile(REPO/'deploy/aevora-codex.service',unit);unit.chmod(0o644)
    if cfg.browsers:
        override=unit.parent/'aevora-codex.service.d';override.mkdir(mode=0o755,exist_ok=True)
        dropin=override/'browsers.conf'
        dropin.write_text('[Service]\nBindReadOnlyPaths='+str(cfg.browsers)+':/run/aevora-codex-browsers\n');dropin.chmod(0o644)
    if args.reuse_cli_login:
        override=unit.parent/'aevora-codex.service.d';override.mkdir(mode=0o755,exist_ok=True)
        dropin=override/'login.conf'
        if dropin.exists():p.error('登录挂载配置已存在，拒绝覆盖')
        dropin.write_text('[Service]\nBindReadOnlyPaths='+str(args.reuse_cli_login.parent)+':/run/aevora-codex-login\n');dropin.chmod(0o644)
    for directory in (cfg.state,cfg.home,cfg.memory,cfg.state/'control',cfg.state/'empty'):
        directory.mkdir(mode=0o700,parents=True,exist_ok=True)
        os.chown(directory,user.pw_uid,user.pw_gid)
    print('安装完成，未登录、未启动服务、未改API配置或任何运行库。')
    print('登录方式：复用原CLI当前访问凭据，由原CLI续期。' if args.reuse_cli_login else '下一步按部署文档授权后，以 ubuntu 身份在专用 CODEX_HOME 完成登录。')

if __name__=='__main__':main()
