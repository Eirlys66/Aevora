"""Filesystem isolation is outside Codex, including its own configuration/tools."""
from __future__ import annotations
import os
import subprocess
import stat
from dataclasses import dataclass
from pathlib import Path
from .commits import commit_changes

@dataclass(frozen=True)
class Config:
    work: Path
    state: Path
    binary: Path
    socket: Path
    api_uid: int
    model: str = ''
    runtime: Path | None = None
    node: Path | None = None
    auth_source: Path | None = None
    auth_account: str = ''
    browsers: Path | None = None

    @property
    def inspection_socket(self): return self.socket.with_name('inspect.sock')

    @property
    def home(self): return self.state/'home'
    @property
    def memory(self): return self.state/'memory'

    def git(self, *args, input=None, index_file=None):
        env={'PATH':'/usr/bin:/bin','HOME':'/nonexistent','LANG':'C.UTF-8',
             'GIT_CONFIG_NOSYSTEM':'1','GIT_CONFIG_GLOBAL':'/dev/null','GIT_TERMINAL_PROMPT':'0',
             'GIT_LITERAL_PATHSPECS':'1','GIT_OPTIONAL_LOCKS':'0'}
        if index_file is not None: env['GIT_INDEX_FILE']=str(index_file)
        return subprocess.run(['/usr/bin/git','-c','core.hooksPath=/dev/null','-c','core.fsmonitor=false',
            '-c','commit.gpgsign=false','-c','user.name=Aevora Codex','-c','user.email=codex@aevora.local',
            '-C',str(self.work),*args],env=env,input=input,capture_output=True,timeout=30,check=True).stdout.decode().strip()

    def check(self):
        if self.auth_source and (not self.auth_source.is_absolute() or len(self.auth_account)!=64 or any(c not in '0123456789abcdef' for c in self.auth_account)):
            raise ValueError('复用登录必须固定来源及账号指纹')
        if self.work.is_symlink() or self.work.resolve()!=self.work or not self.work.is_dir():
            raise ValueError('测试目录必须是固定真实目录')
        if self.git('symbolic-ref','--quiet','HEAD')!='refs/heads/test':
            raise ValueError('工作目录当前不是 test 分支，已拒绝启动')
        common=Path(self.git('rev-parse','--path-format=absolute','--git-common-dir'))
        if self.work==common or self.work in common.parents:
            raise ValueError('必须使用独立 test worktree，Git 元数据不能位于可写代码树内')
        if self.state==self.work or self.work in self.state.parents or self.state in self.work.parents:
            raise ValueError('Codex 状态目录必须与代码目录分离')
        return common

    def prepare(self):
        self.check()
        for p in (self.state,self.home,self.memory,self.state/'control',self.state/'empty'):
            p.mkdir(parents=True,exist_ok=True,mode=0o700)
            if p.is_symlink(): raise ValueError('状态路径不能是符号链接')
        index=self.memory/'MEMORY.md'
        if not index.exists():
            index.write_text('# Aevora 工作区记忆\n\n只记录开发约定、已确认决定和任务交接。不接入日常区人格或记忆。\n')
            index.chmod(0o600)
        # Empty directory used to hide runtime data and sockets from all agent tools.
        return self

    def command(self):
        common=self.check()
        argv=['/usr/bin/bwrap','--die-with-parent','--new-session','--unshare-user','--unshare-pid',
              '--unshare-ipc','--unshare-uts','--ro-bind','/','/','--proc','/proc','--dev','/dev',
              '--tmpfs','/run','--tmpfs','/tmp','--tmpfs','/opt','--tmpfs','/home','--tmpfs','/root',
              '--tmpfs','/srv','--tmpfs','/var','--tmpfs','/mnt','--tmpfs','/media','--tmpfs','/etc',
              '--ro-bind','/etc/ssl','/etc/ssl','--ro-bind','/etc/resolv.conf','/etc/resolv.conf',
              '--ro-bind','/etc/hosts','/etc/hosts','--ro-bind','/etc/nsswitch.conf','/etc/nsswitch.conf',
              '--ro-bind','/etc/passwd','/etc/passwd','--ro-bind','/etc/group','/etc/group',
              '--bind',str(self.work),str(self.work),
              '--ro-bind',str(self.work/'.git'),str(self.work/'.git'),
              '--ro-bind',str(common),str(common),
              '--bind',str(self.home),'/home/aevora-codex','--bind',str(self.memory),'/home/aevora-memory',
              '--ro-bind',str(self.binary.parent),'/home/codex-runtime','--chdir',str(self.work)]
        for name in ('data','backups','artifacts','projects','.codex'):
            p=self.work/name
            if p.exists(): argv+=['--ro-bind',str(self.state/'empty'),str(p)]
        for p in (self.runtime,self.node):
            if p: argv+=['--ro-bind',str(p),str(p)]
        if self.browsers: argv+=['--ro-bind',str(self.browsers),'/home/aevora-browsers']
        if self.inspection_socket.exists():
            if not stat.S_ISSOCK(self.inspection_socket.lstat().st_mode): raise ValueError('维护入口必须是固定 socket')
            argv+=['--ro-bind',str(self.inspection_socket),'/run/aevora-inspection.sock']
        # No service control socket, sudo privilege, host process namespace or API environment.
        argv+=['--cap-drop','ALL','--','/home/codex-runtime/'+self.binary.name,'app-server','--listen','stdio://',
               '-c','approval_policy="never"','-c','sandbox_mode="workspace-write"',
               '-c','sandbox_workspace_write.network_access=true',
               '-c','mcp_servers={}','-c','hooks={}','--disable','apps']
        return argv

    def environment(self):
        node_path=str(self.node/'bin')+':' if self.node else ''
        python_path=str(self.runtime/'bin')+':' if self.runtime else ''
        return {'HOME':'/home/aevora-codex','CODEX_HOME':'/home/aevora-codex','TMPDIR':'/tmp','LANG':'C.UTF-8',
                'PATH':'/home/codex-runtime:'+python_path+node_path+'/usr/local/bin:/usr/bin:/bin','PYTHONDONTWRITEBYTECODE':'1',
                **({'PLAYWRIGHT_BROWSERS_PATH':'/home/aevora-browsers'} if self.browsers else {}),
                'GIT_CONFIG_NOSYSTEM':'1','GIT_CONFIG_GLOBAL':'/dev/null'}

    def memory_index(self):
        # Memory is model-writable data. Never follow a link from it on the host.
        directory=os.open(self.memory,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:
            try: fd=os.open('MEMORY.md',os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=directory)
            except OSError: return ''
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode): return ''
                return os.read(fd,16000).decode('utf-8',errors='replace')
            finally: os.close(fd)
        finally: os.close(directory)

    def commit(self, paths, message):
        """Trusted narrow operation; agent never receives writable shared Git metadata."""
        return commit_changes(self, paths, message)
