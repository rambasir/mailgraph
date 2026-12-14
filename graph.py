"""Build a directed graph of assertions, participants and cited arguments."""
import json
import re
from collections import defaultdict
from .parse import contacts, projection, sid
from .extract import SELF_ACTION, arguments, local_extract


def name_key(name):
    name = name.strip(' "')
    if name.count(',') == 1:
        last, first = name.split(',')
        name = first.strip() + ' ' + last.strip()
    return ' '.join(name.casefold().split())


class Identities:
    def __init__(self, rows):
        self.names = defaultdict(set)
        self.labels = {}
        for row in rows:
            for key, val, _ in json.loads(row['headers']):
                if key not in ('from','to','cc','bcc'):
                    continue
                for name, address in contacts(val):
                    if name and address:
                        self.names[name_key(name)].add(address)
                        self.labels.setdefault(address,name)
                    if address:
                        local = address.partition('@')[0]
                        if re.fullmatch(r'[a-z]+\.[a-z]+',local):
                            self.names[local.replace('.',' ')].add(address)

    def person(self, name, address, context):
        candidates = self.names.get(name_key(name),set())
        if not address and len(candidates)==1:
            address = next(iter(candidates))
        if address:
            return {'id':sid('person',address),'type':'person','label':self.labels.get(address,address),'address':address}
        # Unmatched names stay local to the message to avoid merging homonyms.
        return {'id':sid('person',name_key(name),context),'type':'person','label':name,'resolution':'name only'}


def materialize(db):
    nodes, edges = {}, {}
    def node(n):
        nodes.setdefault(n['id'],n)
        return n['id']
    def edge(source, relation, target, evidence):
        eid = sid('edge',source,relation,target)
        e = edges.setdefault(eid,{'id':eid,'source':source,'relation':relation,'target':target,'evidence':[]})
        if evidence not in e['evidence']:
            e['evidence'].append(evidence)

    def entity_node(kind, surface, msg, assertion=None):
        if kind=='person':
            return node(identities.person(surface,'',msg))
        scope = msg if kind in ('date','quantity','amount','role','other') else ''
        if kind=='payment':
            scope = assertion or msg
        entity = {'id':sid(kind,name_key(surface),scope),'type':kind,'label':surface}
        if kind=='amount':
            entity['precision'] = ('qualified' if re.search(
                r'\b(approximately|about|roughly|nearly|estimated|up to|at least)\b', surface,re.I)
                else 'as written')
        return node(entity)

    docs = [dict(r) for r in db.execute('SELECT * FROM doc ORDER BY path')]
    for d in docs:
        node({'id':d['id'],'type':'document','label':d['path'],'source_sha256':d['digest']})
    rows = db.execute('SELECT * FROM occurrence ORDER BY doc,ordinal').fetchall()
    identities = Identities(rows)
    settings = db.execute("SELECT value FROM settings WHERE key='engine'").fetchone()
    engine = settings[0] if settings else 'local'
    cache = {(r['body_id'],r['engine']):json.loads(r['claims']) for r in db.execute('SELECT * FROM result')}
    for r in rows:
        doc, msg, oid, body = r['doc'], r['message'], r['id'], r['body']
        headers = json.loads(r['headers'])
        node({'id':msg,'type':'message','label':msg})
        node({'id':oid,'type':'occurrence','document':doc,'message':msg,'ordinal':r['ordinal'],
              'body_id':r['body_id'],'view':r['view'],'headers':headers,'body':body})
        def cite(field,start,end,value):
            return {'document':doc,'message':msg,'occurrence':oid,'ordinal':r['ordinal'],
                    'field':field,'start':start,'end':end,'quote':value[start:end]}
        ref = (cite('header:0',0,len(headers[0][2]),headers[0][2]) if headers else
               cite('body',0,min(len(body),100),body))
        edge(doc,'contains',oid,ref)
        edge(oid,'instance_of',msg,ref)
        authors = {}
        for i,(key,val,original) in enumerate(headers):
            if key=='subject':
                subject_args = arguments(val)
                for _,kind,surface in subject_args:
                    if surface in original:
                        edge(oid,'subject_mentions',entity_node(kind,surface,msg),
                             cite(f'header:{i}',0,len(original),original))
                if any(role=='date' for role,_,_ in subject_args):
                    for c in local_extract(val):
                        if c['quote'] not in original:
                            continue
                        aid = sid('assertion',msg,'subject',c['quote'])
                        ref = cite(f'header:{i}',0,len(original),original)
                        node({'id':aid,'type':'assertion','label':c['quote'],'tags':c['tags'],'extractor':'local'})
                        edge(msg,'asserts',aid,ref)
                        for role,kind,surface in c['args']:
                            edge(aid,role,entity_node(kind,surface,msg,aid),ref)
            relation = {'from':'sent_by','to':'addressed_to','cc':'copied_to','bcc':'blind_copied_to'}.get(key)
            if relation:
                for name,addr in contacts(val):
                    person = node(identities.person(name,addr,msg))
                    header_ref = cite(f'header:{i}',0,len(original),original)
                    edge(oid,relation,person,header_ref)
                    if relation=='sent_by':
                        authors[person] = header_ref
        canon, lookup = projection(body)
        chosen = engine if (r['body_id'],engine) in cache else 'local'
        for c in cache[(r['body_id'],chosen)]:
            quote = c['quote']
            p = canon.index(quote)
            citation = cite('body',lookup[p],lookup[p+len(quote)-1]+1,body)
            aid = sid('assertion',msg,quote,c['tags'],c['args'])
            node({'id':aid,'type':'assertion','label':quote,'tags':c['tags'],'extractor':chosen})
            edge(msg,'asserts',aid,citation)
            for role,kind,surface in c['args']:
                if role=='actor' and kind=='person' and surface=='I' and SELF_ACTION.match(quote) and len(authors)==1:
                    person,author_ref = next(iter(authors.items()))
                    edge(aid,role,person,citation)
                    edge(aid,role,person,author_ref)
                else:
                    edge(aid,role,entity_node(kind,surface,msg,aid),citation)
    return {'schema_version':1,'nodes':sorted(nodes.values(),key=lambda n:n['id']),
            'edges':sorted(edges.values(),key=lambda e:e['id'])}


def check(graph):
    nodes = {n['id']:n for n in graph['nodes']}
    if len(nodes) != len(graph['nodes']):
        raise ValueError('duplicate node ID')
    for e in graph['edges']:
        if e['source'] not in nodes or e['target'] not in nodes or not e['evidence']:
            raise ValueError(f"unlinked edge {e['id']}")
        for ref in e['evidence']:
            occ = nodes[ref['occurrence']]
            if (occ['document'],occ['message'],occ['ordinal']) != (ref['document'],ref['message'],ref['ordinal']):
                raise ValueError('citation resolves to wrong message')
            field = ref['field']
            text = occ['body'] if field=='body' else occ['headers'][int(field.split(':')[1])][2]
            start,end = ref['start'],ref['end']
            if not (0 <= start < end <= len(text)) or text[start:end] != ref['quote']:
                raise ValueError('citation does not match source span')
    return sum(len(e['evidence']) for e in graph['edges'])
