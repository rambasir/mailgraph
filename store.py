"""Private managed store. A source supplied to build is a complete snapshot."""
import hashlib
import json
import os
import sqlite3
import zipfile
from collections import Counter
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from . import extract
from .parse import projection, sid, split_messages

SCHEMA = """
CREATE TABLE IF NOT EXISTS doc(id TEXT PRIMARY KEY, path TEXT UNIQUE, digest TEXT, n INTEGER);
CREATE TABLE IF NOT EXISTS occurrence(id TEXT PRIMARY KEY, doc TEXT REFERENCES doc(id) ON DELETE CASCADE,
 ordinal INTEGER, message TEXT, body_id TEXT, body TEXT, headers TEXT, view TEXT);
CREATE INDEX IF NOT EXISTS occurrence_body ON occurrence(body_id);
CREATE TABLE IF NOT EXISTS result(body_id TEXT, engine TEXT, claims TEXT, PRIMARY KEY(body_id,engine));
CREATE TABLE IF NOT EXISTS call(body_id TEXT PRIMARY KEY, model TEXT, purpose TEXT, state TEXT,
 input_tokens INTEGER, output_tokens INTEGER, created TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS suppressed(body_id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS excluded(doc TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS review(number INTEGER PRIMARY KEY, payload TEXT NOT NULL);
"""
EXT = {'.txt','.eml','.email','.mail',''}


def connect(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    db.execute('PRAGMA secure_delete=ON')
    db.executescript(SCHEMA)
    return db


def eligible(name):
    parts = PurePosixPath(name).parts
    return (parts and not any(x.startswith('.') or x == '__MACOSX' for x in parts)
            and PurePosixPath(name).suffix.lower() in EXT)


@contextmanager
def documents(path):
    """Read a ZIP member in place. No archive-controlled path is written to disk."""
    if path.is_dir():
        files = sorted(p for p in path.rglob('*') if p.is_file() and not p.is_symlink())
        entries = [(p.relative_to(path).as_posix(),p) for p in files]
        yield entries, lambda p: p.read_bytes()
    elif path.is_file() and zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            entries = []
            for info in sorted(z.infolist(), key=lambda i:i.filename):
                if info.is_dir():
                    continue
                p = PurePosixPath(info.filename)
                if p.is_absolute() or '..' in p.parts or '\\' in info.filename:
                    raise ValueError('unsafe archive member path')
                if any(x.startswith('.') or x == '__MACOSX' for x in p.parts):
                    continue
                if 'corpus' in p.parts[:-1]:
                    p = PurePosixPath(*p.parts[p.parts.index('corpus')+1:])
                entries.append((str(p),info))
            yield entries, z.read
    else:
        raise ValueError(f'Expected a corpus directory or ZIP at {path}')


def metadata_key(headers, body_id, fallback):
    values = {k:v.strip().casefold() for k,v,_ in headers}
    if values.get('message-id'):
        return sid('msg', 'rfc', values['message-id'])
    date = values.get('date') or values.get('sent')
    if values.get('from') and date:
        return sid('msg', body_id, values['from'], date)
    return sid('msg', body_id, fallback)


def ingest(db, source, before_commit=lambda:None, merge=False):
    existing = {r['id']:r['digest'] for r in db.execute('SELECT id,digest FROM doc')}
    erased = {r[0] for r in db.execute('SELECT body_id FROM suppressed')}
    excluded = {r[0] for r in db.execute('SELECT doc FROM excluded')}
    seen, skipped = set(), []
    changed = 0
    with documents(source) as (entries, read), db:
        for path, ref in entries:
            if not eligible(path):
                skipped.append(path)
                continue
            doc = sid('doc', path)
            if doc in seen:
                raise ValueError(f'duplicate document path: {path}')
            seen.add(doc)
            if doc in excluded:
                continue
            raw = read(ref)
            digest = hashlib.sha256(raw).hexdigest()
            if existing.get(doc) == digest:
                continue
            changed += 1
            db.execute('DELETE FROM doc WHERE id=?',(doc,))
            parts = split_messages(raw)
            db.execute('INSERT INTO doc VALUES(?,?,?,?)',(doc,path,digest,len(parts)))
            repeats = Counter()
            for ordinal, seg in enumerate(parts,1):
                canon, _ = projection(seg['body'])
                bid = sid('body', canon)
                if bid in erased:
                    continue
                signature = sid('seg',bid,seg['headers'])
                repeats[signature] += 1
                oid = sid('occ',doc,signature,repeats[signature])
                msg = metadata_key(seg['headers'],bid,oid)
                db.execute('INSERT INTO occurrence VALUES(?,?,?,?,?,?,?,?)',
                    (oid,doc,ordinal,msg,bid,seg['body'],json.dumps(seg['headers']),seg['view']))
            if parts and not db.execute('SELECT 1 FROM occurrence WHERE doc=?',(doc,)).fetchone():
                db.execute('DELETE FROM doc WHERE id=?',(doc,))
        if not seen:
            raise ValueError('No supported emails found. Existing snapshot was preserved.')
        removed = set() if merge else existing.keys()-seen
        for doc in removed:
            db.execute('DELETE FROM doc WHERE id=?',(doc,))
        current = dict(db.execute('SELECT id,digest FROM doc'))
        if existing != current:
            db.execute('DELETE FROM review')
        prune(db)
        before_commit()
    return {'source_documents':len(seen), 'parsed_documents':changed,
            'removed_documents':len(removed), 'skipped_paths':skipped}


def prune(db):
    db.execute('DELETE FROM result WHERE NOT EXISTS (SELECT 1 FROM occurrence WHERE occurrence.body_id=result.body_id)')


def erase(db, identifier, before_commit=lambda:None):
    with db:
        if db.execute('SELECT 1 FROM doc WHERE id=?',(identifier,)).fetchone():
            db.execute('INSERT OR IGNORE INTO excluded VALUES(?)',(identifier,))
            db.execute('DELETE FROM doc WHERE id=?',(identifier,))
        else:
            bids = [r[0] for r in db.execute('SELECT DISTINCT body_id FROM occurrence WHERE message=? OR id=?',
                                              (identifier,identifier))]
            if not bids:
                raise ValueError('Unknown document, message, or occurrence ID')
            for bid in bids:
                db.execute('INSERT OR IGNORE INTO suppressed VALUES(?)',(bid,))
                db.execute('DELETE FROM occurrence WHERE body_id=?',(bid,))
            # Remove newly empty source documents and their identifying paths.
            db.execute('DELETE FROM doc WHERE n>0 AND NOT EXISTS (SELECT 1 FROM occurrence WHERE occurrence.doc=doc.id)')
        prune(db)
        db.execute('DELETE FROM review')
        before_commit()
    db.execute('VACUUM')


def process(db, engine='local', model='gpt-4o-mini'):
    if engine == 'openai' and not os.environ.get('OPENAI_API_KEY'):
        raise ValueError('OPENAI_API_KEY is required for the selected OpenAI extractor')
    stats = {'new_local_extractions':0, 'new_model_attempts':0}
    version = db.execute("SELECT value FROM settings WHERE key='rules_version'").fetchone()
    if not version or version[0]!=extract.RULES_VERSION:
        with db:
            db.execute("DELETE FROM result WHERE engine='local'")
            db.execute('DELETE FROM review')
            db.execute("INSERT OR REPLACE INTO settings VALUES('rules_version',?)",(extract.RULES_VERSION,))
    # Every canonical body has a deterministic fallback, including failed provider sends.
    rows = db.execute('SELECT body_id,MIN(id) AS representative FROM occurrence GROUP BY body_id').fetchall()
    for row in rows:
        bid = row['body_id']
        need_local = not db.execute("SELECT 1 FROM result WHERE body_id=? AND engine='local'",(bid,)).fetchone()
        need_model = engine=='openai' and not db.execute('SELECT 1 FROM call WHERE body_id=?',(bid,)).fetchone()
        if not need_local and not need_model:
            continue
        raw = db.execute('SELECT body FROM occurrence WHERE id=?',(row['representative'],)).fetchone()[0]
        body, _ = projection(raw)
        if need_local:
            claims = extract.local_extract(body)
            extract.validate(body, claims)
            with db:
                db.execute('INSERT INTO result VALUES(?,?,?)',(bid,'local',json.dumps(claims)))
            stats['new_local_extractions'] += 1
        if not need_model or not body:
            continue
        # Durable reservation precedes I/O. An ambiguous timeout is never retried.
        with db:
            db.execute('INSERT INTO call(body_id,model,purpose,state) VALUES(?,?,?,?)',
                       (bid,model,'business claim extraction','reserved'))
        stats['new_model_attempts'] += 1
        usage = {}
        try:
            output, usage = extract.provider(body,model)
            claims = json.loads(output)['claims']
            extract.validate(body, claims)
            with db:
                db.execute('INSERT INTO result VALUES(?,?,?)',(bid,'openai',json.dumps(claims)))
                db.execute("UPDATE call SET state='ok',input_tokens=?,output_tokens=? WHERE body_id=?",
                           (usage['prompt_tokens'],usage['completion_tokens'],bid))
        except (OSError, ValueError, TypeError, KeyError, IndexError) as exc:
            with db:
                db.execute('UPDATE call SET state=?,input_tokens=?,output_tokens=? WHERE body_id=?',
                           ('failed:'+type(exc).__name__,usage.get('prompt_tokens'),usage.get('completion_tokens'),bid))
    with db:
        previous = db.execute("SELECT value FROM settings WHERE key='engine'").fetchone()
        if previous and previous[0]!=engine:
            db.execute('DELETE FROM review')
        db.execute("INSERT OR REPLACE INTO settings VALUES('engine',?)",(engine,))
    return stats
