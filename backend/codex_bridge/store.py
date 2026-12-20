"""Private presentation history. Codex rollout files remain the agent's history."""
from __future__ import annotations
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

ACTIVE = ('starting', 'running', 'stopping')

def now():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

class Store:
    def __init__(self, root: Path):
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = root / 'workspace.sqlite3'
        with self.db() as c:
            version=c.execute('PRAGMA user_version').fetchone()[0]
            if version not in (0,1,2,3): raise ValueError('工作区记录版本不兼容，拒绝重建')
            c.executescript('''
                CREATE TABLE IF NOT EXISTS sessions (
                    task TEXT PRIMARY KEY, thread TEXT, updated TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, task TEXT NOT NULL, key TEXT NOT NULL,
                    content TEXT NOT NULL, status TEXT NOT NULL, turn TEXT,
                    items TEXT NOT NULL DEFAULT '[]', error TEXT NOT NULL DEFAULT '',
                    created TEXT NOT NULL, updated TEXT NOT NULL, UNIQUE(task,key));
                CREATE UNIQUE INDEX IF NOT EXISTS one_writer ON runs((1))
                    WHERE status IN ('starting','running','stopping');
                CREATE INDEX IF NOT EXISTS runs_task ON runs(task,created,id);
            ''')
            c.execute('BEGIN IMMEDIATE')
            columns={r['name'] for r in c.execute('PRAGMA table_info(runs)')}
            for name,definition in {'model':"TEXT NOT NULL DEFAULT ''",'actual_model':"TEXT NOT NULL DEFAULT ''",'effort':"TEXT NOT NULL DEFAULT ''",'actual_effort':"TEXT NOT NULL DEFAULT ''",'phase':"TEXT NOT NULL DEFAULT ''",'activity':"TEXT NOT NULL DEFAULT ''",'error_code':"TEXT NOT NULL DEFAULT ''",'truncated':'INTEGER NOT NULL DEFAULT 0'}.items():
                if name not in columns: c.execute(f'ALTER TABLE runs ADD COLUMN {name} {definition}')
            c.execute("CREATE TABLE IF NOT EXISTS options (key TEXT PRIMARY KEY,value TEXT NOT NULL)")
            c.execute("CREATE TABLE IF NOT EXISTS controls (id TEXT PRIMARY KEY,run TEXT NOT NULL,key TEXT NOT NULL,content TEXT NOT NULL,status TEXT NOT NULL,created TEXT NOT NULL, UNIQUE(run,key))")
            c.execute('PRAGMA user_version=3')
        self.path.chmod(0o600)

    @contextmanager
    def db(self):
        c = sqlite3.connect(self.path, timeout=5)
        c.row_factory = sqlite3.Row
        try:
            with c:
                yield c
        finally:
            c.close()

    def recover(self):
        with self.db() as c:
            c.execute("UPDATE runs SET status='interrupted',error=?,updated=? WHERE status IN ('starting','running','stopping')",
                      ('连接已中断；已保存的修改可能仍在，请先核对后继续。', now()))

            c.execute("UPDATE controls SET status='unknown' WHERE status IN ('pending','sending')")

    def option(self, key, default=''):
        with self.db() as c:
            row=c.execute('SELECT value FROM options WHERE key=?',(key,)).fetchone()
            return row['value'] if row else default

    def set_option(self, key, value):
        with self.db() as c:
            c.execute('INSERT INTO options VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,value))

    def session(self, task):
        with self.db() as c:
            r = c.execute('SELECT thread FROM sessions WHERE task=?', (task,)).fetchone()
            return r['thread'] if r else None

    def bind(self, task, thread):
        with self.db() as c:
            c.execute('INSERT INTO sessions VALUES(?,?,?) ON CONFLICT(task) DO UPDATE SET thread=excluded.thread,updated=excluded.updated',
                      (task, thread, now()))

    def reserve(self, task, key, content, ident, model="", effort=""):
        with self.db() as c:
            c.execute('BEGIN IMMEDIATE')
            old = c.execute('SELECT * FROM runs WHERE task=? AND key=?', (task,key)).fetchone()
            if old:
                if old['content'] != content:
                    raise ValueError('相同发送标识的内容不一致')
                return dict(old), False
            try:
                c.execute('INSERT INTO runs(id,task,key,content,status,created,updated,model,effort) VALUES(?,?,?,?,?,?,?,?,?)',
                          (ident,task,key,content,'starting',now(),now(),model,effort))
            except sqlite3.IntegrityError as exc:
                raise ValueError('测试目录已有 Codex 任务在运行，请等待完成或先停止。') from exc
            return dict(c.execute('SELECT * FROM runs WHERE id=?', (ident,)).fetchone()), True

    def update(self, ident, **fields):
        assert set(fields) <= {'status','items','error','turn','model','actual_model','effort','actual_effort','phase','activity','error_code','truncated'}
        if 'items' in fields:
            fields['items'] = json.dumps(fields['items'],ensure_ascii=False)
        fields['updated'] = now()
        with self.db() as c:
            c.execute('UPDATE runs SET '+','.join(f'{k}=?' for k in fields)+' WHERE id=?', (*fields.values(),ident))

    def control(self, task, ident, key, content):
        with self.db() as c:
            c.execute('BEGIN IMMEDIATE')
            row=c.execute('SELECT * FROM runs WHERE task=? AND id=?',(task,ident)).fetchone()
            if not row: raise ValueError('运行记录不存在')
            old=c.execute('SELECT * FROM controls WHERE run=? AND key=?',(ident,key)).fetchone()
            if old:
                if old['content']!=content: raise ValueError('相同发送标识的内容不一致')
                return dict(old)
            if row['status']!='running' or not row['turn']: raise ValueError('本轮尚未开始、已结束或正在停止，请稍后作为新消息发送。')
            if c.execute("SELECT count(*) FROM controls WHERE run=?",(ident,)).fetchone()[0]>=50:
                raise ValueError('本轮补充指令已达50条，请等待完成后继续。')
            used=c.execute('SELECT coalesce(sum(length(cast(content as blob))),0) FROM controls WHERE run=?',(ident,)).fetchone()[0]
            if used+len(content.encode())>120000: raise ValueError('本轮补充内容过长，请等待完成后继续。')
            import uuid
            control=uuid.uuid4().hex
            c.execute('INSERT INTO controls VALUES(?,?,?,?,?,?)',(control,ident,key,content,'pending',now()))
            return dict(c.execute('SELECT * FROM controls WHERE id=?',(control,)).fetchone())

    def controls(self, ident):
        with self.db() as c:
            return [dict(r) for r in c.execute('SELECT * FROM controls WHERE run=? ORDER BY rowid',(ident,))]

    def control_status(self, ident, status):
        with self.db() as c: c.execute('UPDATE controls SET status=? WHERE id=?',(status,ident))

    def finish_controls(self, ident):
        with self.db() as c:
            c.execute("UPDATE controls SET status=CASE WHEN status='pending' THEN 'failed' ELSE 'unknown' END WHERE run=? AND status IN ('pending','sending')",(ident,))

    def detail(self, task, ident):
        with self.db() as c:
            row=c.execute('SELECT * FROM runs WHERE task=? AND id=?',(task,ident)).fetchone()
        if not row: raise ValueError('运行记录不存在')
        return self.present(row)

    def present(self, row, preview=False):
        r=dict(row);r.pop('task',None)
        r['items']=json.loads(r['items']);r['has_process']=any(i['type']!='agentMessage' for i in r['items'])
        if preview:
            r['items']=[dict(i,text=i.get('text','')[-16000:]) for i in r['items'] if i['type']=='agentMessage']
        r['detail_loaded']=not preview;r['controls']=self.controls(r['id'])
        return r

    def history(self, task, before=None):
        with self.db() as c:
            cursor=None
            if before:
                cursor=c.execute('SELECT rowid FROM runs WHERE task=? AND id=?',(task,before)).fetchone()
                if not cursor: raise ValueError('历史游标无效')
            rows=c.execute('SELECT * FROM runs WHERE task=? AND rowid<? ORDER BY rowid DESC LIMIT 21',
                           (task,cursor[0] if cursor else 9223372036854775807)).fetchall()
            active=c.execute("SELECT task FROM runs WHERE status IN ('starting','running','stopping') LIMIT 1").fetchone()
        result=[];used=0
        for row in rows[:20]:
            r=self.present(row,preview=bool(result) or bool(before))
            size=len(json.dumps(r,ensure_ascii=False).encode())
            if used+size>1500000: break
            used+=size;result.append(r)
        limited=len(rows)>len(result)
        return {'runs':list(reversed(result)), 'thread_id':self.session(task),
                'busy_elsewhere':bool(active and active['task']!=task),'history_limited':limited,
                'next_before':result[-1]['id'] if limited and result else None}
