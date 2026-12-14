"""Disk-backed retrieval index built exclusively from graph edges and citations."""
import os
from pathlib import Path
import re
import sqlite3
import tempfile

from .query import QUESTIONS, Record, citation_id, render, words

PARTICIPANTS = [
    (r'\b(?:bcc|blind.copied)\b','blind_copied_to'),
    (r'\b(?:cc|cced|copied)\b','copied_to'),
    (r'\b(?:recipient|recipients|addressed to)\b','addressed_to'),
    (r'\b(?:sender|who sent|who wrote)\b','sent_by'),
]
NO_MATCH = 'No matching assertion was extracted. The available graph cannot establish an answer.'


def build_index(path,search,numbered,reviewed,snapshot):
    with tempfile.NamedTemporaryFile(dir=path.parent,prefix='.mailgraph-stage-',delete=False) as f:
        temp = Path(f.name)
    db = sqlite3.connect(temp)
    try:
        db.executescript("""
        CREATE TABLE entry(id INTEGER PRIMARY KEY, kind TEXT, citation_block TEXT);
        CREATE VIRTUAL TABLE terms USING fts5(passage, subject, context, tokenize='porter unicode61');
        CREATE TABLE numbered(number INTEGER, rank INTEGER, entry INTEGER, PRIMARY KEY(number,rank));
        CREATE TABLE reviewed(number INTEGER PRIMARY KEY, text TEXT);
        CREATE TABLE manifest(snapshot TEXT PRIMARY KEY);
        """)
        def insert(kind,record,terms):
            row = db.execute('INSERT INTO entry(kind,citation_block) VALUES(?,?)',
                             (kind,render(search,[record]))).lastrowid
            db.execute('INSERT INTO terms(rowid,passage,subject,context) VALUES(?,?,?,?)',(row,*terms))
            return row
        records = {}
        for r in search.records:
            records[r.node['id']] = insert('assertion',r,(r.node['label'],r.subject,r.scope))
        for role,edges in search.participants.items():
            seen = set()
            for e in edges:
                ref = e['evidence'][0]
                key = citation_id(ref)
                if key in seen:
                    continue
                seen.add(key)
                oid = e['source']
                subject = ' '.join(search.subjects[oid])
                context = ' '.join(r.node['label'] for r in search.by_occurrence[oid])
                rec = Record(search.nodes[e['target']],[ref],[],subject,[],'')
                insert(role,rec,(ref['quote'],subject,context))
        for number,rows in numbered.items():
            db.executemany('INSERT INTO numbered VALUES(?,?,?)',
                           ((number,i,records[r.node['id']]) for i,r in enumerate(rows)))
        db.executemany('INSERT INTO reviewed VALUES(?,?)',reviewed.items())
        db.execute('INSERT INTO manifest VALUES(?)',(snapshot,))
        db.commit()
        db.close()
        os.replace(temp,path)
    finally:
        db.close()
        temp.unlink(missing_ok=True)


def ask(path,question,limit):
    db = sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)
    try:
        number = int(question) if question.isdecimal() and 1<=int(question)<=len(QUESTIONS) else None
        if number:
            reviewed = db.execute('SELECT text FROM reviewed WHERE number=?',(number,)).fetchone()
            if reviewed:
                return reviewed[0]
            rows = db.execute('SELECT citation_block FROM numbered n JOIN entry e ON e.id=n.entry '
                              'WHERE number=? ORDER BY rank LIMIT ?',(number,limit or -1))
        else:
            kind = 'assertion'
            terms = set(words(question))
            for pattern,relation in PARTICIPANTS:
                if re.search(pattern,question,re.I):
                    kind = relation
                    terms -= set('cc cced copied blind bcc recipient recipients addressed sender sent wrote email emails message thread'.split())
                    break
            if terms:
                match = ' OR '.join('"'+t+'"' for t in sorted(terms))
                rows = db.execute('SELECT citation_block FROM terms JOIN entry ON entry.id=terms.rowid '
                                  'WHERE terms MATCH ? AND kind=? ORDER BY bm25(terms,5,2,0.3),entry.id LIMIT ?',
                                  (match,kind,limit or 12))
            elif kind!='assertion':
                rows = db.execute('SELECT citation_block FROM entry WHERE kind=? ORDER BY id LIMIT ?',(kind,limit or 12))
            else:
                return NO_MATCH
        return '\n\n'.join(r[0] for r in rows) or NO_MATCH
    finally:
        db.close()
