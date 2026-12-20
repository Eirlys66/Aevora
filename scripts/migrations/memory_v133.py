"""Explicit v132 -> v133 snapshot import. No in-place upgrade or source deletion.

The caller must stop writers for the entire preview/apply window. A snapshot and
content-addressed file backup are made before importing. Foreign keys stay ON;
mutual references are deferred only inside the unpublished destination transaction.
Triggers are installed after loading, then the complete target is checked before
commit. Publication never overwrites a destination. Original files remain intact.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import shutil
import tempfile
from urllib.parse import quote

SOURCE_VERSION, TARGET_VERSION = '132', '133'
HERE = Path(__file__).resolve().parent
SOURCE_SCHEMA = HERE / 'schema_v132.sql'
TARGET_SCHEMA = HERE / 'schema_v133.sql'
OLD_TABLES = frozenset('''daily_material_pool daily_material_judgements daily_material_dispositions
 daily_topic_rounds daily_topic_round_materials daily_topic_synthesis_runs daily_topic_coverage_checks
 daily_topic_coverage_items daily_topic_manual_ops daily_topic_digest_sources daily_memories
 daily_memory_revisions daily_memory_sources daily_memory_emotion_cards daily_memory_embeddings
 daily_memory_recall_state daily_self_awareness_t2_sources'''.split())
RESET_TABLES = frozenset('''daily_distillations daily_atomic_memories daily_atomic_memory_revisions
 daily_atomic_memory_sources daily_atomic_memory_assets daily_atomic_memory_emotion_cards
 daily_topics daily_topic_digests daily_topic_digest_revisions daily_topic_digest_atomic_sources
 daily_atomic_topic_dispositions daily_topic_links daily_nightly_runs daily_nightly_plan_items
 daily_recall_index_jobs daily_recall_passages daily_recall_passage_embeddings daily_recall_cue_embeddings
 daily_recall_fts daily_recall_state daily_emotion_cards daily_emotion_card_revisions daily_emotion_card_sources
 daily_topic_emotion_cards daily_reflection_reviews daily_reflection_review_items daily_self_awareness
 daily_self_awareness_revisions daily_self_awareness_chat_sources daily_self_awareness_card_sources
 daily_self_awareness_events daily_cognition_links daily_cognition_review_runs daily_cognition_review_items
 daily_cognition_review_roster daily_cognition_review_state daily_core_memories daily_core_memory_revisions
 daily_core_memory_t3_links daily_core_memory_events daily_core_residency_state daily_memory_events'''.split())
PRESERVE_TABLES = frozenset('''meta projects tasks messages proposals authorizations daily_acks jobs
 job_verifications artifacts events daily_personas daily_conversations daily_turns daily_source_messages
 daily_messages daily_events daily_domains daily_domain_seeds daily_assets daily_message_assets
 daily_turn_attempts daily_turn_context_items daily_tool_packages daily_package_tools
 daily_persona_tool_preferences daily_tool_grants daily_tool_guides daily_tool_experiences
 daily_conversation_tool_loads daily_tool_segments daily_tool_executions daily_tool_approvals
 daily_chat_streams daily_chat_stream_events daily_memory_prompts starcore_notifications
 daily_private_letters daily_worldbook_blocks daily_chat_display_segments'''.split())
CONVERSATION_RESET = dict.fromkeys(('distill_status','distill_expires_at','distill_batch_id',
 'distill_owner','distill_idle_anchor_at','distill_auto_error')) | {'distill_auto_paused': 0}
ACTIVE_GUARDS = (
 ('jobs', "status IN ('leased','running')"), ('daily_turns', "status='pending'"),
 ('daily_turn_attempts', "status='running'"), ('daily_distillations', "status='running'"),
 ('daily_conversations', "distill_status IS NOT NULL OR distill_owner IS NOT NULL"),
 ('daily_material_pool', "state='judging'"),
 ('daily_topic_synthesis_runs', "status IN ('running','coverage_ready','synthesizing')"),
 ('daily_reflection_reviews', "status='running'"),
 ('daily_cognition_review_runs', "status IN ('running','synthesizing')"),
 ('daily_nightly_runs', "status IN ('planning','executing')"),
 ('daily_recall_index_jobs', "status='running'"),
 ('daily_tool_executions', "status='running'"),
 ('daily_chat_streams', "state NOT IN ('completed','failed','interrupted')"),
 ('daily_tool_segments', "status='running'"),
 ('daily_nightly_plan_items', "status='running'"),
)
# Explicit sources: immutable historical identifiers are not inferred from prefixes.
NOTIFICATION_TABLES = {
 'topic':('daily_topics',), 'topic_run':('daily_topic_synthesis_runs',),
 'synthesis_run':('daily_topic_synthesis_runs',), 'memory':('daily_memories',),
 'batch':('daily_distillations',), 'distillation':('daily_distillations',),
 'atomic_memory':('daily_atomic_memories',), 'topic_digest':('daily_topic_digests',),
 'emotion_card':('daily_emotion_cards',), 'self_awareness':('daily_self_awareness',),
 'core_memory':('daily_core_memories',),
}
NOTIFICATION_SOURCES = frozenset(NOTIFICATION_TABLES)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def q(name):
    return '"' + name.replace('"','""') + '"'


@contextmanager
def closing_ro(path):
    conn = open_ro(path)
    try:
        conn.execute('BEGIN')
        yield conn
    finally: conn.close()


def open_ro(path):
    conn = sqlite3.connect('file:' + quote(str(path)) + '?mode=ro', uri=True)
    conn.execute('PRAGMA foreign_keys=ON')
    return conn


def safe_path(path, *, exists=True):
    path = Path(path).absolute()
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise RuntimeError('symlink path refused: ' + str(path))
    if exists and not path.exists():
        raise RuntimeError('missing path: ' + str(path))
    return path.resolve()


def columns(conn, table):
    return [r[1] for r in conn.execute(f'PRAGMA table_xinfo({q(table)})') if r[6] == 0]


def tables(conn):
    return sorted(r[1] for r in conn.execute('PRAGMA table_list')
                  if r[0]=='main' and r[2] in ('table','virtual') and not r[1].startswith('sqlite_'))


def encoded(value):
    return {'blob': value.hex()} if isinstance(value, bytes) else value


def rows(conn, table):
    names = columns(conn, table)
    return [dict(zip(names, row)) for row in conn.execute(f'SELECT {",".join(map(q,names))} FROM {q(table)}')]


def row_hash(data):
    return digest(sorted(canonical({k: encoded(v) for k,v in row.items()}) for row in data))


def schema_signature(conn):
    """SQL keeps CHECK, partial WHERE and trigger bodies; PRAGMAs verify structure.

    Only whitespace outside SQL literals is normalized, never the literals.
    """
    import re
    def normalize(sql):
        tokens = re.findall(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|--[^\n]*|/\*.*?\*/|\S", sql or '', re.S)
        return ''.join(t for t in tokens if not t.startswith(('--','/*')))
    result = {'objects': sorted((typ,name,table,normalize(sql)) for typ,name,table,sql in
        conn.execute('SELECT type,name,tbl_name,sql FROM sqlite_schema WHERE sql IS NOT NULL'))}
    for table in tables(conn):
        result[table] = {
          'columns': list(conn.execute(f'PRAGMA table_xinfo({q(table)})')),
          'fk': sorted(conn.execute(f'PRAGMA foreign_key_list({q(table)})')),
          'indexes': sorted((r[1],r[2],r[3],r[4],list(conn.execute(f'PRAGMA index_xinfo({q(r[1])})')))
                            for r in conn.execute(f'PRAGMA index_list({q(table)})'))}
    return result


def source_signature(conn):
    """Recognize equivalent v132 layouts produced by ADD COLUMN/RENAME.

    Source import addresses every field by name. Ignore source physical column
    positions and simple identifier quoting, while retaining types/defaults,
    CHECK expressions, composite key order, index predicates and trigger bodies.
    Destination validation always uses the strict schema_signature above.
    """
    import re
    result=schema_signature(conn)
    def sql_layout(sql):
        tokens=re.findall(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|.",sql,re.S)
        sql=''.join(token[1:-1] if re.fullmatch(r'"[A-Za-z_][A-Za-z0-9_]*"',token) else token for token in tokens)
        if not sql.startswith('CREATETABLE'): return sql
        first,last=sql.index('('),sql.rindex(')')
        definitions=[];start=first+1;depth=0;quote=None
        for i in range(first+1,last):
            char=sql[i]
            if quote:
                if char==quote: quote=None
            elif char in "'\"": quote=char
            elif char=='(': depth+=1
            elif char==')': depth-=1
            elif char==',' and depth==0:
                definitions.append(sql[start:i]);start=i+1
        definitions.append(sql[start:last])
        return sql[:first+1]+','.join(sorted(definitions))+sql[last:]
    result['objects']=[(typ,name,table,sql_layout(sql)) for typ,name,table,sql in result['objects']]
    for table in tables(conn):
        item=result[table]
        item['columns']=sorted((r[1:] for r in item['columns']),key=lambda r:r[0])
        # FK id is a declaration position; sequence within a composite FK is not.
        groups={}
        for row in item['fk']: groups.setdefault(row[0],[]).append(row[1:])
        item['fk']=sorted(tuple(sorted(group)) for group in groups.values())
        item['indexes']=[(*index[:4],[(row[0],row[1] if row[1]<0 else None,*row[2:])
                                     for row in index[4]]) for index in item['indexes']]
    return result


def reference_schema(path):
    conn = sqlite3.connect(':memory:')
    conn.executescript(path.read_text())
    return conn


def healthy(conn):
    if conn.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
        raise RuntimeError('integrity_check failed')
    if conn.execute('PRAGMA foreign_key_check').fetchall():
        raise RuntimeError('foreign_key_check failed')


def assert_source(conn):
    if conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() != (SOURCE_VERSION,):
        raise RuntimeError('only v132 -> v133; repeated execution is refused')
    expected = reference_schema(SOURCE_SCHEMA)
    try:
        if source_signature(conn) != source_signature(expected):
            raise RuntimeError('source schema differs from frozen v132; inspect before proceeding')
    finally:
        expected.close()
    healthy(conn)
    for table, where in ACTIVE_GUARDS:
        if conn.execute(f'SELECT 1 FROM {q(table)} WHERE {where} LIMIT 1').fetchone():
            raise RuntimeError('active processing: ' + table)


def _pk(conn, table, row):
    pk = sorted((r[5],r[1]) for r in conn.execute(f'PRAGMA table_info({q(table)})') if r[5])
    # FTS logical key, never address its shadow tables.
    return [row[name] for _,name in pk] if pk else [row['passage_id']]


def legacy_owner(conn, table, row):
    """Owning persona of a legacy row; unknown ownership is refused, never skipped.

    daily_topic_coverage_items is the only legacy table without persona_id, so it
    inherits ownership from its check. Any other shape means the row cannot be
    attributed, and an unattributable row may belong to an out-of-scope persona
    whose product the global drop would erase.
    """
    reason = 'missing persona_id'
    if 'persona_id' in row:
        if row['persona_id']:
            return row['persona_id']
        reason = 'empty persona_id'
    elif table == 'daily_topic_coverage_items':
        if not row.get('check_id'):
            reason = 'missing check_id'
        else:
            hit = conn.execute('SELECT persona_id FROM daily_topic_coverage_checks WHERE id=?',
                               (row['check_id'],)).fetchone()
            if hit and hit[0]:
                return hit[0]
            reason = 'parent check missing or without persona_id'
    raise RuntimeError('unresolved legacy owner: table=' + table
                       + ' id=' + str(row.get('id', '<missing>')) + ' reason=' + reason)


def transform(conn, personas, letters, stamp):
    target = reference_schema(TARGET_SCHEMA)
    try:
        if set(tables(conn)) != OLD_TABLES | RESET_TABLES | PRESERVE_TABLES:
            raise RuntimeError('unclassified source tables')
        if set(tables(target)) != RESET_TABLES | PRESERVE_TABLES:
            raise RuntimeError('target table allowlist differs')
        people = {r[0] for r in conn.execute('SELECT id FROM daily_personas')}
        if not personas or not set(personas) <= people:
            raise RuntimeError('explicit existing persona IDs required')
        old_rows = {name: rows(conn,name) for name in tables(conn)}
        # No global drop may silently erase a non-target persona's old products.
        # Ownership is resolved per table (coverage items inherit it from the
        # check); an unattributable row aborts instead of being skipped.
        for name in OLD_TABLES:
            for row in old_rows[name]:
                if legacy_owner(conn, name, row) not in personas:
                    raise RuntimeError('non-target legacy data: '+name)
        for name,field,allowed in (('daily_distillations','output_kind',{'atomic'}),
                ('daily_topics','status',{'active','archived'}),
                *((n,'source_kind',{'atomic_memory','topic_digest'}) for n in
                  ('daily_recall_index_jobs','daily_recall_passages','daily_recall_state','daily_recall_fts'))):
            if any(r[field] not in allowed and r['persona_id'] not in personas for r in old_rows[name]):
                raise RuntimeError('non-target legacy data: '+name)
        passages = {r['id'] for r in old_rows['daily_recall_passages'] if r['persona_id'] in personas}
        conversations = {r['id'] for r in old_rows['daily_conversations'] if r['persona_id'] in personas}
        invalid_sources = {kind:{r['id'] for table in names for r in old_rows[table]
                                if r['persona_id'] in personas}
                           for kind,names in NOTIFICATION_TABLES.items()}
        transformed, report = {}, {}
        for name,data in old_rows.items():
            keep, deleted, changed = [], [], []
            wanted = columns(target,name) if name not in OLD_TABLES else []
            for row in data:
                selected = row.get('persona_id') in personas
                remove = name in OLD_TABLES or name in RESET_TABLES and selected
                if name=='daily_recall_passage_embeddings': remove = row['passage_id'] in passages
                if name=='daily_private_letters': remove = selected and letters=='clear'
                key = _pk(conn,name,row)
                if remove:
                    deleted.append(key); continue
                new = {k: row[k] for k in wanted}
                if name=='daily_conversations' and selected:
                    new.update(CONVERSATION_RESET)
                if name=='meta' and row['key']=='schema_version': new['value']=TARGET_VERSION
                if name=='starcore_notifications' and (row['source_kind'] in NOTIFICATION_SOURCES or
                        row['source_kind']=='conversation' and row['kind'] in {'t1_paused','t1_recovered'} or
                        row['source_kind']=='models' and row['source_id'] in {'material_judge','topic_digest'}) and (
                        selected or row['persona_id'] is None and (row['conversation_id'] in conversations or
                        row['source_id'] in invalid_sources.get(row['source_kind'],set()))):
                    new.update(closed_at=row['closed_at'] or stamp, resolved_at=row['resolved_at'] or stamp)
                if new != row: changed.append(key)
                keep.append(new)
            if name not in OLD_TABLES: transformed[name]=keep
            report[name] = {'action': 'drop_structure' if name in OLD_TABLES else
                'reset_content' if name in RESET_TABLES or name=='daily_private_letters' and letters=='clear' else
                'retain_with_explicit_state_updates' if name in {'meta','daily_conversations','starcore_notifications'} else 'retain',
                'delete_keys': sorted(deleted, key=canonical), 'update_keys': sorted(changed,key=canonical),
                'source_count': len(data), 'retained_count': len(keep),
                'source_hash': row_hash(data), 'retained_hash': row_hash(keep)}
        return transformed, report
    finally:
        target.close()


def _reset_file_references(conn, report):
    references=[]
    root=Path(conn.execute('PRAGMA database_list').fetchone()[2]).parent/'memories'
    for table,entry in report.items():
        removed={canonical(key) for key in entry['delete_keys']}
        if not removed: continue
        for row in rows(conn,table):
            if canonical(_pk(conn,table,row)) not in removed: continue
            for path_col,hash_col in (('relative_path','sha256'),('snapshot_path','snapshot_sha256'),('artifact_path','artifact_sha256')):
                if row.get(path_col):
                    references.append({'table':table,'key':_pk(conn,table,row),
                        'path':str(root/row[path_col]),'sha256':row.get(hash_col),
                        'action':'retain_original_and_backup; database_reference_removed'})
    return sorted(references,key=canonical)


def _file_hash(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024*1024), b''): h.update(block)
    return h.hexdigest()


def file_manifest(source, preserve, *, ignore=()):
    # DB directory always includes model profiles/tool secrets/memories; all extra
    # configuration, media, workspace files are explicitly supplied, never pruned.
    roots = sorted({safe_path(source.parent), *(safe_path(p) for p in preserve)},key=str)
    excluded = {str(source)+suffix for suffix in ('','-wal','-shm','-journal')} | {str(p) for p in ignore}
    files = {}
    for root in roots:
        candidates = [root] if root.is_file() else root.rglob('*')
        for candidate in candidates:
            safe_path(candidate)
            if candidate.is_file() and str(candidate) not in excluded:
                files[str(candidate)]={'sha256': _file_hash(candidate), 'bytes': candidate.stat().st_size,
                                       'mode': candidate.stat().st_mode & 0o777}
    return dict(sorted(files.items()))


def assert_referenced_files(conn, files):
    # Memory originals, snapshots, synthesis artifacts, media and workspace
    # artifacts must all be included in the recoverable file backup.
    memory_root = Path(conn.execute('PRAGMA database_list').fetchone()[2]).parent / 'memories'
    for name in tables(conn):
        names = columns(conn,name)
        for path_col, hash_col in (('relative_path','sha256'),('snapshot_path','snapshot_sha256'),('artifact_path','artifact_sha256')):
            if path_col not in names or hash_col not in names: continue
            for relative,sha in conn.execute(f'SELECT {q(path_col)},{q(hash_col)} FROM {q(name)} WHERE {q(path_col)} IS NOT NULL'):
                path = safe_path(memory_root / relative)
                if not path.is_relative_to(memory_root): raise RuntimeError('memory path escapes root')
                if str(path) not in files or files[str(path)]['sha256'] != sha:
                    raise RuntimeError('uncovered or corrupted memory file: '+str(path))
    for (ref,) in conn.execute('SELECT result_ref FROM daily_tool_executions WHERE result_ref IS NOT NULL'):
        path = safe_path(memory_root.parent / ref)
        if not path.is_relative_to(memory_root.parent) or str(path) not in files:
            raise RuntimeError('uncovered tool result: '+str(path))
    for storage,sha in conn.execute('SELECT storage_path,sha256 FROM artifacts'):
        path = safe_path(storage)
        if str(path) not in files or files[str(path)]['sha256'] != sha:
            raise RuntimeError('uncovered or corrupted artifact: '+str(path))
    # Asset storage_relpath is relative to configured media root. Match by suffix
    # AND hash among explicitly included files; ambiguity is refused.
    for rel,sha,extracted in conn.execute('SELECT storage_relpath,sha256,extracted_relpath FROM daily_assets'):
        if Path(rel).is_absolute() or '..' in Path(rel).parts: raise RuntimeError('invalid asset path')
        matches = [p for p,v in files.items() if p.endswith('/'+rel) and v['sha256']==sha]
        if len(matches)!=1: raise RuntimeError('media root missing or ambiguous: '+rel)
        if extracted and (Path(extracted).is_absolute() or '..' in Path(extracted).parts):
            raise RuntimeError('invalid extracted asset path')
        if extracted and not any(p.endswith('/'+extracted) for p in files):
            raise RuntimeError('extracted asset missing: '+extracted)


def sync_file(path):
    with Path(path).open('rb') as stream: os.fsync(stream.fileno())


def sync_dir(path):
    fd = os.open(path,os.O_RDONLY|os.O_DIRECTORY)
    try: os.fsync(fd)
    finally: os.close(fd)


def write_json(path, data):
    # Exclusive, private artifact; never overwrite an earlier review/receipt.
    with Path(path).open('x',encoding='utf-8') as handle:
        os.chmod(path,0o600); handle.write(json.dumps(data,ensure_ascii=False,sort_keys=True,indent=2)+'\n')
        handle.flush(); os.fsync(handle.fileno())
    sync_dir(Path(path).parent)


def preview(source, destination, backup, personas, letters, preserve=()):
    source = safe_path(source); destination = safe_path(destination,exists=False)
    backup = safe_path(backup,exists=False)
    if letters not in {'preserve','clear'}: raise RuntimeError('explicit letters preserve/clear required')
    if destination.exists() or any(Path(str(destination)+s).exists() for s in ('-wal','-shm','-journal')):
        raise RuntimeError('destination already exists')
    if destination.parent != source.parent: raise RuntimeError('destination must share source file roots')
    if backup.is_relative_to(source.parent) or any(backup.is_relative_to(safe_path(p)) for p in preserve):
        raise RuntimeError('backup must be outside preserved roots')
    conn = open_ro(source)
    try:
        # A single read transaction ties version/activity/data/file references to
        # the same SQLite snapshot, including committed WAL content.
        conn.execute('BEGIN'); assert_source(conn)
        stamp = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        _, report = transform(conn, sorted(set(personas)), letters, stamp)
        files = file_manifest(source,preserve); assert_referenced_files(conn,files)
        backup.mkdir(mode=0o700)
        snapshot = sqlite3.connect(backup/'snapshot.db')
        snapshot.execute('PRAGMA foreign_keys=ON')
        try: conn.backup(snapshot); healthy(snapshot)
        finally: snapshot.close()
        os.chmod(backup/'snapshot.db',0o600); sync_file(backup/'snapshot.db')
        (backup/'files').mkdir(mode=0o700)
        for name, entry in files.items():
            target = backup/'files'/entry['sha256']
            if target.exists(): continue
            with Path(name).open('rb') as src, target.open('xb') as dst:
                os.chmod(target,0o600)
                shutil.copyfileobj(src,dst); dst.flush(); os.fsync(dst.fileno())
            if _file_hash(target)!=entry['sha256']: raise RuntimeError('file changed while backing up')
        sync_dir(backup/'files'); sync_dir(backup); sync_dir(backup.parent)
        plan = {'source_version':SOURCE_VERSION,'target_version':TARGET_VERSION,
                'source':str(source),'source_identity':[source.stat().st_dev,source.stat().st_ino],
                'destination':str(destination),'backup':str(backup),'personas':sorted(set(personas)),
                'letters':letters,'preserve':[str(safe_path(p)) for p in preserve], 'stamp':stamp,
                'source_schema':digest(schema_signature(conn)),
                'tool_sha256':_file_hash(Path(__file__).resolve()),
                'reset_file_references':_reset_file_references(conn,report),
                'target_schema':_target_signature(), 'tables':report,'files':files,
                'file_policy':'retain_all_originals; backup_all_manifest_files; no_unlink',
                'snapshot_sha256':_file_hash(backup/'snapshot.db'),
                'sequences':sorted(conn.execute('SELECT name,seq FROM sqlite_sequence')),
                'letters_summary':[{'persona_id':p,'states':dict(conn.execute(
                    'SELECT status,COUNT(*) FROM daily_private_letters WHERE persona_id=? GROUP BY status',(p,))),
                    'body_action':letters} for p in sorted(set(personas))],
                'structure_drop':{'tables':sorted(OLD_TABLES),'views':['daily_memory_catalog']}}
        plan['plan_sha256']=digest(plan)
        write_json(backup/'plan.json',plan)
        return plan
    finally: conn.close()


def _target_signature():
    conn=reference_schema(TARGET_SCHEMA)
    try: return digest(schema_signature(conn))
    finally: conn.close()


def apply(plan_path, expected_sha, *, failpoint=None):
    plan_path=safe_path(plan_path)
    plan=json.loads(plan_path.read_text())
    signature=plan.pop('plan_sha256',None)
    if signature!=expected_sha or digest(plan)!=expected_sha: raise RuntimeError('plan digest mismatch')
    source=safe_path(plan['source']); destination=safe_path(plan['destination'],exists=False)
    backup=safe_path(plan['backup'])
    if destination.exists() or any(Path(str(destination)+s).exists() for s in ('-wal','-shm','-journal')):
        raise RuntimeError('destination already exists; repeated execution refused')
    if [source.stat().st_dev,source.stat().st_ino]!=plan['source_identity']:
        raise RuntimeError('source identity changed')
    if _file_hash(Path(__file__).resolve())!=plan['tool_sha256']: raise RuntimeError('tool changed after preview')
    if _target_signature()!=plan['target_schema']: raise RuntimeError('target schema changed after preview')
    if _file_hash(backup/'snapshot.db')!=plan['snapshot_sha256']: raise RuntimeError('backup changed')
    # Source must still match the reviewed snapshot; no model or filesystem
    # writes happen under a source write lock. Stop-writers is an operator precondition.
    conn=open_ro(source)
    tmp=None
    try:
        conn.execute('BEGIN'); assert_source(conn)
        _, report=transform(conn,plan['personas'],plan['letters'],plan['stamp'])
        if [list(r) for r in sorted(conn.execute('SELECT name,seq FROM sqlite_sequence'))]!=plan['sequences']:
            raise RuntimeError('source sequence changed; preview again')
        if report!=plan['tables'] or digest(schema_signature(conn))!=plan['source_schema']:
            raise RuntimeError('source changed; preview again')
        if file_manifest(source,plan['preserve'])!=plan['files']: raise RuntimeError('files changed; preview again')
        assert_referenced_files(conn,plan['files'])
        for entry in plan['files'].values():
            if _file_hash(backup/'files'/entry['sha256'])!=entry['sha256']:
                raise RuntimeError('file backup corrupted')
        snap=open_ro(backup/'snapshot.db')
        try:
            assert_source(snap)
            data, snapshot_report=transform(snap,plan['personas'],plan['letters'],plan['stamp'])
            if snapshot_report!=report: raise RuntimeError('snapshot differs from reviewed source')
            fd, name=tempfile.mkstemp(prefix='.v133-',suffix='.db',dir=destination.parent)
            os.close(fd);tmp=Path(name)
            out=sqlite3.connect(tmp,isolation_level=None)
            target=reference_schema(TARGET_SCHEMA)
            try:
                out.execute('PRAGMA foreign_keys=ON');out.execute('BEGIN IMMEDIATE')
                objects=list(target.execute('SELECT type,name,sql FROM sqlite_schema WHERE sql IS NOT NULL'))
                shadows={r[1] for r in target.execute('PRAGMA table_list') if r[2]=='shadow'}
                for typ,name,sql in objects:
                    if typ=='table' and name not in shadows and not name.startswith('sqlite_'): out.execute(sql)
                out.execute('PRAGMA defer_foreign_keys=ON')
                for name,records in data.items():
                    names=columns(out,name)
                    out.executemany(f'INSERT INTO {q(name)} ({",".join(map(q,names))}) VALUES ({",".join("?" for _ in names)})',
                                    [[r[n] for n in names] for r in records])
                # Preserve AUTOINCREMENT high-water marks, including deleted rows.
                for name,seq in snap.execute('SELECT name,seq FROM sqlite_sequence'):
                    if name in data:
                        out.execute('DELETE FROM sqlite_sequence WHERE name=?',(name,))
                        out.execute('INSERT INTO sqlite_sequence VALUES (?,?)',(name,seq))
                for typ,name,sql in objects:
                    if typ!='table' and name not in shadows: out.execute(sql)
                healthy(out)
                if schema_signature(out)!=schema_signature(target): raise RuntimeError('target schema differs')
                for name,records in data.items():
                    if row_hash(rows(out,name))!=row_hash(records): raise RuntimeError('retained data mismatch: '+name)
                if failpoint: failpoint(out)
                out.execute('COMMIT')
            except BaseException:
                if out.in_transaction: out.rollback()
                raise
            finally: out.close();target.close()
        finally: snap.close()
        sync_file(tmp)
        # Post-COMMIT file handling: retain all originals, record backup paths.
        # Never remove directory trees, unreferenced files, media or old evidence.
        receipt={'plan_sha256':signature,'destination':str(destination),
                 'database_sha256':_file_hash(tmp),'backup':str(backup),
                 'files':'originals retained; content-addressed backup verified'}
        if (backup/'prepared.json').exists():
            if json.loads((backup/'prepared.json').read_text())!=receipt: raise RuntimeError('prepared destination differs')
        else: write_json(backup/'prepared.json',receipt)
        # Recheck a fresh read snapshot immediately before publication. The
        # operator still must keep every writer stopped across this window.
        with closing_ro(source) as current:
            assert_source(current)
            _, last_report=transform(current,plan['personas'],plan['letters'],plan['stamp'])
            if last_report!=report or [list(r) for r in sorted(current.execute('SELECT name,seq FROM sqlite_sequence'))]!=plan['sequences']:
                raise RuntimeError('source changed during import')
        if file_manifest(source,plan['preserve'],ignore=(tmp,))!=plan['files']:
            raise RuntimeError('files changed during import')
        os.link(tmp,destination); sync_dir(destination.parent)
        write_json(backup/'receipt.json',receipt)
        return receipt
    finally:
        conn.close()
        if tmp:
            tmp.unlink(missing_ok=True)
            sync_dir(tmp.parent)
