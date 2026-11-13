#!/usr/bin/env python3
"""Explicit v120 -> v121 data migration: stdio env values leave SQLite.

Stop API/Worker and create a consistent database+credential backup first.
All new credential files are durable before the single DB commit. Old payloads
remain intact if anything fails; no live application is imported or initialized.
"""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import uuid

SOURCE_VERSION = '120'
TARGET_VERSION = '121'


def _stage(db_path: Path, values: dict) -> tuple[str, Path]:
    directory = db_path.parent / 'tool_secrets'
    directory.mkdir(mode=0o700, exist_ok=True)
    ref = 'secfile_' + uuid.uuid4().hex
    target = directory / (ref + '.json')
    fd, temporary = tempfile.mkstemp(dir=directory, prefix='.migration-')
    try:
        with os.fdopen(fd,'w') as handle:
            json.dump({'version':1,'token':json.dumps(values,ensure_ascii=False)},handle,ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary,target)
        parent_fd = os.open(directory,os.O_RDONLY|os.O_DIRECTORY)
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return ref,target


def _checkpoint(conn):
    busy, *_ = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    if busy:
        raise RuntimeError("数据迁移已提交；WAL仍有读取者，停止读取后重跑以完成清理")


def upgrade(db_path: Path):
    conn = sqlite3.connect(db_path.resolve().as_uri()+'?mode=rw',uri=True,isolation_level=None)
    staged = []
    committed = False
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA secure_delete=ON")
        version = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if version is None or version[0] not in {SOURCE_VERSION,TARGET_VERSION}:
            raise RuntimeError('仅支持 v120 -> v121')
        rows = conn.execute("SELECT id,runtime_manifest FROM daily_tool_packages WHERE transport='local_stdio'").fetchall()
        if version[0] == TARGET_VERSION:
            if any((json.loads(raw or '{}').get('env') or {}) for _,raw in rows):
                raise RuntimeError('v121 标记与凭据数据格式不一致')
            _checkpoint(conn)
            return
        prepared = []
        for identity, raw in rows:
            manifest = json.loads(raw or '{}')
            values = manifest.pop('env',{})
            if not isinstance(values,dict) or any(not isinstance(k,str) or not isinstance(v,str) for k,v in values.items()):
                raise RuntimeError('stdio 环境配置损坏，未迁移')
            if values:
                ref,path = _stage(db_path,values)
                staged.append(path)
                manifest.update(env_ref=ref,env_keys=sorted(values))
            else:
                manifest.setdefault('env_ref',None)
                manifest.setdefault('env_keys',[])
            prepared.append((json.dumps(manifest,ensure_ascii=False),identity,raw))
        conn.execute('BEGIN IMMEDIATE')
        if conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] != SOURCE_VERSION:
            raise RuntimeError('版本已变化，拒绝并发迁移')
        if conn.execute("SELECT id,runtime_manifest FROM daily_tool_packages WHERE transport='local_stdio'").fetchall() != rows:
            raise RuntimeError('stdio配置已变化，请先停止所有写者')
        for encoded,identity,old in prepared:
            conn.execute('UPDATE daily_tool_packages SET runtime_manifest=? WHERE id=?',(encoded,identity))
        if conn.execute('PRAGMA foreign_key_check').fetchone():
            raise RuntimeError('外键校验失败')
        if conn.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise RuntimeError('完整性校验失败')
        conn.execute("UPDATE meta SET value=?,updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE key='schema_version'",(TARGET_VERSION,))
        conn.execute('COMMIT')
        committed = True
        _checkpoint(conn)
    finally:
        if conn.in_transaction:
            conn.execute('ROLLBACK')
        conn.close()
        if not committed:
            for path in staged:
                path.unlink(missing_ok=True)


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('db_path',type=Path)
    upgrade(parser.parse_args().db_path)
