import argparse
from collections import Counter
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import zipfile

from .graph import check, materialize
from .index import ask, build_index
from .query import QUESTIONS, Search, evidence_report
from .review import Review, saved, snapshot_id
from .store import connect, erase, ingest, process

ARTIFACTS = ('graph.json','search.sqlite','evidence.md','answers.md','metrics.json','model-calls.jsonl')


@contextmanager
def lock(state, exclusive):
    state.mkdir(parents=True, exist_ok=True)
    with (state/'.lock').open('a') as f:
        fcntl.flock(f,fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield


def write(path, text):
    with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=path.parent,prefix='.mailgraph-stage-',delete=False) as f:
        try:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            Path(f.name).unlink(missing_ok=True)
            raise
    os.replace(f.name,path)


def invalidate(state):
    for name in ARTIFACTS:
        (state/name).unlink(missing_ok=True)
    for partial in state.glob('.mailgraph-stage-*'):
        partial.unlink(missing_ok=True)


def export(db,state,changes,start):
    graph = materialize(db)
    refs = check(graph)
    calls = [dict(r) for r in db.execute('SELECT * FROM call ORDER BY created,body_id')]
    counts = Counter(n['type'] for n in graph['nodes'])
    usage = {'attempts':len(calls),'input_tokens_reported':sum(c['input_tokens'] or 0 for c in calls),
             'output_tokens_reported':sum(c['output_tokens'] or 0 for c in calls),
             'attempts_without_usage':sum(c['input_tokens'] is None or c['output_tokens'] is None for c in calls),
             'states':dict(Counter(c['state'] for c in calls))}
    metrics = {'snapshot':snapshot_id(graph),'last_operation':changes,'nodes_by_type':dict(sorted(counts.items())),
               'unique_bodies':db.execute('SELECT COUNT(DISTINCT body_id) FROM occurrence').fetchone()[0],
               'edges':len(graph['edges']),'verified_edge_citations':refs,'model_ledger':usage,
               'assertions_by_extractor':dict(Counter(n['extractor'] for n in graph['nodes'] if n['type']=='assertion'))}
    write(state/'graph.json',json.dumps(graph,ensure_ascii=False,indent=2)+'\n')
    write(state/'model-calls.jsonl',''.join(json.dumps(c)+'\n' for c in calls))
    search = Search(graph)
    numbered = {i:search.find(q,i) for i,(q,_,_) in enumerate(QUESTIONS,1)}
    write(state/'evidence.md',evidence_report(search,numbered))
    answers = saved(db)
    metrics['reviewed_questions'] = len(answers)
    reviewed = {}
    if answers:
        reviewer = Review(graph)
        reviewed = {a['number']:reviewer.render(a) for a in answers}
        write(state/'answers.md','# Reviewed answers\n\n'+'\n\n'.join(reviewed.values())+'\n')
    build_index(state/'search.sqlite',search,numbered,reviewed,metrics['snapshot'])
    metrics['elapsed_seconds_before_metrics_write'] = round(time.monotonic()-start,3)
    write(state/'metrics.json',json.dumps(metrics,indent=2)+'\n')
    return metrics


def parser():
    p = argparse.ArgumentParser(description='Build and query a private, cited mail graph.')
    p.add_argument('--state',type=Path,default=Path('build'),help='managed private output and cache directory (default: build)')
    subs = p.add_subparsers(dest='cmd',required=True)
    build = subs.add_parser('build',help='synchronize one full directory or ZIP snapshot')
    build.add_argument('source',type=Path,nargs='?',default=Path('corpus'))
    build.add_argument('--engine',choices=['local','openai'],default='local')
    build.add_argument('--model',default='gpt-4o-mini')
    build.add_argument('--merge',action='store_true',help='add or update only the supplied paths, preserving other documents')
    ask = subs.add_parser('ask',help='return graph passages for a new question or a question number (1–10)')
    ask.add_argument('question')
    ask.add_argument('--limit',type=int,default=None,help='maximum passages; defaults to 12 for free text, all for numbered questions')
    verify = subs.add_parser('verify',help='check every exported citation against the managed message and document manifest')
    verify.add_argument('--source',type=Path,help='also replay the original directory or ZIP and compare each occurrence')
    delete = subs.add_parser('erase',help='forget one document, or suppress all copies of one message body')
    delete.add_argument('id')
    review = subs.add_parser('review',help='validate and publish a cited interpretation into the private build')
    review.add_argument('file',type=Path,help='review JSON pinned to a graph snapshot')
    return p


def main(args=None):
    a = parser().parse_args(args)
    state = a.state.resolve()
    os.umask(0o077)
    if a.cmd=='ask' and a.limit is not None and a.limit<1:
        raise ValueError('limit must be positive')
    if a.cmd!='build' and not (state/'state.sqlite').exists():
        raise ValueError('No managed store found. Build the corpus first.')
    if a.cmd=='build' and (state==a.source.resolve() or state.is_relative_to(a.source.resolve())):
        raise ValueError('Keep the managed state directory outside the input corpus')
    with lock(state,a.cmd not in ('ask','verify')):
        if a.cmd in ('ask','verify'):
            path = state/'graph.json'
            if not path.exists() or not (state/'metrics.json').exists():
                raise ValueError('Export incomplete. Run build on the full snapshot.')
            if a.cmd=='ask':
                print(ask(state/'search.sqlite',a.question,a.limit))
                return
            graph = json.loads(path.read_text())
            if a.cmd=='verify':
                n = check(graph)
                with sqlite3.connect(state/'state.sqlite') as db:
                    db.row_factory = sqlite3.Row
                    if graph!=materialize(db):
                        raise ValueError('Export differs from the managed source and extraction cache')
                    if a.source:
                        replay = connect(':memory:')
                        try:
                            for table in ('suppressed','excluded'):
                                replay.executemany(f'INSERT INTO {table} VALUES(?)',db.execute(f'SELECT * FROM {table}'))
                            ingest(replay,a.source)
                            for table in ('doc','occurrence'):
                                sql = f'SELECT * FROM {table} ORDER BY id'
                                if db.execute(sql).fetchall()!=replay.execute(sql).fetchall():
                                    raise ValueError('Original input differs from managed source: '+table)
                        finally:
                            replay.close()
                print(f'Verified {n} citation spans and reproduced the graph from the managed source.')
            return
        start = time.monotonic()
        db = connect(state/'state.sqlite')
        try:
            if a.cmd=='build':
                if a.engine=='openai' and not os.getenv('OPENAI_API_KEY'):
                    raise ValueError('Set OPENAI_API_KEY to run the OpenAI extractor')
                changes = ingest(db,a.source,lambda:invalidate(state),merge=a.merge)
                changes.update(process(db,a.engine,a.model))
            elif a.cmd=='erase':
                erase(db,a.id,lambda:invalidate(state))
                changes = {'operation':'erasure'}
            else:
                reviewer = Review(materialize(db))
                reviewer.save(db,json.loads(a.file.read_text()),lambda:invalidate(state))
                changes = {'operation':'review'}
            print(json.dumps(export(db,state,changes,start),indent=2))
        finally:
            db.close()


if __name__ == '__main__':
    try:
        main()
    except (ValueError,OSError,sqlite3.Error,zipfile.BadZipFile) as exc:
        sys.exit(f'mailgraph: {exc}')
