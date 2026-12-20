"""Current topic/digest fixtures for retained recall lifecycle and budget tests."""
import hashlib
from contextlib import closing

from app.clock import utcnow_iso
from app.db import connect, tx
from app.ids import new_id
from app.services import daily_digest_store, daily_recall_index


def make_digest(settings, persona_id, title, body):
    topic, digest, revision = new_id('topic'), new_id('digest'), new_id('digestrev')
    markdown = f'# {title}\n\n{body}'
    path = daily_digest_store._digest_path(persona_id, topic, revision)
    sha = daily_digest_store._write_digest_file(settings, path, markdown)
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        conn.execute("INSERT INTO daily_topics (id,persona_id,name,normalized_name,status,created_at,updated_at) VALUES (?,?,?,?,'active',?,?)",
                     (topic,persona_id,title,title+topic,now,now,))
        conn.execute('INSERT INTO daily_topic_digests (id,persona_id,topic_id,created_at,updated_at) VALUES (?,?,?,?,?)', (digest,persona_id,topic,now,now))
        conn.execute("INSERT INTO daily_topic_digest_revisions (id,digest_id,persona_id,topic_id,revision_no,title,relative_path,sha256,body_chars,state,created_at) VALUES (?,?,?,?,1,?,?,?,?,'current',?)",
                     (revision,digest,persona_id,topic,title,path,sha,len(markdown),now))
        conn.execute('UPDATE daily_topic_digests SET current_revision_id=? WHERE id=?', (revision,digest))
        daily_recall_index.enqueue_for_digest(conn, settings, persona_id=persona_id,topic_id=topic,digest_id=digest,revision_id=revision,body_sha256=sha)
    return {'id':digest,'topic_id':topic,'revision_id':revision,'sha256':sha,'title':title,'markdown':markdown,'relative_path':path}


def revise_digest(settings, digest_id, persona_id, title, body, expected_revision_id):
    from app.services import daily_memory_edit
    with closing(connect(settings.db_path)) as conn:
        head=conn.execute('SELECT topic_id FROM daily_topic_digests WHERE id=? AND persona_id=?', (digest_id,persona_id)).fetchone()
    revised=daily_memory_edit.revise(settings,persona_id,'topic',head['topic_id'],title,f'# {title}\n\n{body}',expected_revision_id,new_id('recalltest'))
    with closing(connect(settings.db_path)) as conn:
        row=conn.execute('SELECT * FROM daily_topic_digest_revisions WHERE id=?',(revised['revision_id'],)).fetchone()
    return {'id':digest_id,'topic_id':head['topic_id'],'revision_id':row['id'],'sha256':row['sha256'],'title':title,'relative_path':row['relative_path']}
