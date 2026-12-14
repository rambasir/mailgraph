"""Extractive answers. Search assertions and their graph neighbours, never the inbox."""
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from .parse import sid

QUESTIONS = [
    ('What changed in the Red Rock expansion at Station 4, and why?', ('red rock',), ('station 4', 'expansion', 'changed', 'because')),
    ('Which Red Rock stations were expected to be delayed, until when, and what response or mitigation was proposed?', ('red rock',), ('delay', 'station', 'until', 'mitigation', 'proposed')),
    ('What was the Richardson Products payment problem? How much was due, why did Richardson say it had not paid, and who was following up?', ('richardson',), ('due', 'paid', 'invoice', 'follow', 'payment')),
    ('What Colorado tax payment was recommended under protest? What was it for, and what separate assessment did the team recommend not paying?', ('colorado',), ('tax', 'pay', 'assessment', 'protest')),
    ('In the MSN matter, what had already happened, what still needed to happen, and what was the team instructed not to do?', ('msn',), ('filed', 'instruction', 'not', 'still', 'needed')),
    ('Which Red Rock contracts needed to be amended, and what receipt-point or volume changes were requested?', ('red rock',), ('contract', 'amend', 'receipt', 'volume')),
    ('What position was Transwestern preparing in response to the CPUC protest concerning USGT? What supporting information had not yet been reviewed or incorporated?', ('usgt','cpuc'), ('protest', 'review', 'transwestern', 'response', 'incorporated')),
    ('Which matters in the corpus have an explicit deadline, scheduled date or effective date? For each, what action was expected and who appears responsible?', (), ('deadline','scheduled','effective','until','due')),
    ('What was Kevin Davby’s exact new title and job description, and from what date did the change take effect?', ('davby',), ('title','role','description','effective','attachment')),
    ('Which counterparties terminated deals with Corvane, which deals did they terminate, and when did the terminations take effect?', ('terminat','cancell'), ('deal','effective','counterparty','agreement')),
]
STOP = set('a an the of on in as at it to was were is be been has had have did does do for and or from by who what which why how when much with yet new still could would that this are their about me show tell our they appears'.split())
WORDS = re.compile(r"[\w]+",re.UNICODE)


def words(text):
    return [t for t in WORDS.findall(text.casefold()) if t not in STOP]


def keyed(text):
    return ' '.join(WORDS.findall(text.casefold()))


@dataclass
class Record:
    node: dict
    refs: list
    args: list
    subject: str
    senders: list
    scope: str


class Search:
    def __init__(self,graph):
        nodes = {n['id']:n for n in graph['nodes']}
        self.nodes = nodes
        arguments, asserted, senders = defaultdict(list), {}, defaultdict(list)
        self.participants = defaultdict(list)
        for e in graph['edges']:
            if e['relation']=='asserts':
                asserted[e['target']] = e['evidence']
            elif nodes[e['source']]['type']=='assertion':
                arguments[e['source']].append((e['relation'],nodes[e['target']]))
            elif e['relation']=='sent_by':
                senders[e['source']].append(e['evidence'][0])
            if e['relation'] in ('sent_by','copied_to','addressed_to','blind_copied_to'):
                self.participants[e['relation']].append(e)
        subjects, context = defaultdict(list),defaultdict(list)
        for n in nodes.values():
            if n['type']=='occurrence':
                subjects[n['id']] = [v for k,v,_ in n['headers'] if k=='subject']
                context[n['document']].extend(subjects[n['id']])
        self.records = []
        self.by_occurrence = defaultdict(list)
        self.subjects = subjects
        self.df = Counter()
        # A balance or an explanation often uses "they" after naming the party.
        # Carry topic terms across assertions of the same message only.
        message_terms = defaultdict(set)
        for aid,refs in asserted.items():
            message_terms[refs[0]['message']].update(words(nodes[aid]['label']))
        message_topics = {}
        for aid,refs in asserted.items():
            msg = refs[0]['message']
            topic = message_topics.setdefault(msg,set())
            label = keyed(nodes[aid]['label'])
            for _,anchors,_ in QUESTIONS:
                topic.update(a for a in anchors if a in label)
        for aid,refs in asserted.items():
            n = nodes[aid]
            args = arguments[aid]
            subj = ' '.join(sorted({s for r in refs for s in subjects[r['occurrence']]}))
            thread = ' '.join(sorted({s for r in refs for s in context[r['document']]}))
            msg = refs[0]['message']
            scope = keyed(' '.join([n['label'],subj,thread,*sorted(message_terms[msg]),*sorted(message_topics[msg])]
                                   + [a['label'] for _,a in args]))
            record = Record(n,refs,args,subj,senders[refs[0]['occurrence']],scope)
            self.records.append(record)
            for ref in refs:
                self.by_occurrence[ref['occurrence']].append(record)
            self.df.update(set(words(scope)))

    def find(self,question,number,limit=None):
        question, anchors, hints = QUESTIONS[number-1]
        terms = set(words(question))
        rows = []
        for rec in self.records:
            text = keyed(rec.node['label'])
            if anchors and not any(a in rec.scope for a in anchors):
                continue
            if number==8:
                has_date = any(role=='date' for role,_ in rec.args)
                timing = re.search(r'\b(?:scheduled|meeting|hearing|effective|until|due|deadline|before|by|will|must|shall|set for|takes effect|took effect|no later than)\b',text)
                if not has_date or not timing:
                    continue
            ts = set(words(text))
            topic = set(words(rec.subject))
            scope = set(words(rec.scope))
            score = 0
            for t in terms & scope:
                idf = 1 + math.log((len(self.records)+1)/(self.df[t]+1))
                score += idf * (3 if t in ts else 1 if t in topic else .25)
            score += sum(3 for h in hints if h in text)
            if score or anchors or number==8:
                rows.append((score,rec))
        rows.sort(key=lambda x:(-x[0],x[1].refs[0]['document'],x[1].refs[0]['ordinal'],x[1].refs[0]['start']))
        return [r for _,r in rows[:limit]] if limit is not None else [r for _,r in rows]

def citation_id(ref):
    return sid('cite',ref['occurrence'],ref['field'],ref['start'],ref['end'])


def render_citation(ref,nodes):
    doc = nodes[ref['document']]
    quote = ref['quote']
    fence = '`' * max(3, max((len(m[0])+1 for m in re.finditer(r'`+',quote)), default=0))
    return (f"{doc['label']} · {doc['id']} · message {ref['ordinal']} · {ref['message']} · {ref['occurrence']} "
            f"· {ref['field']} [{ref['start']},{ref['end']}) · {citation_id(ref)}\n\n{fence}text\n{quote}\n{fence}")


def render(search, records):
    if not records:
        return 'No matching assertion was extracted. The available graph cannot establish an answer.'
    blocks = []
    for rec in records:
        ref = rec.refs[0]
        blocks.append(render_citation(ref,search.nodes))
        if rec.senders:
            blocks.append(render_citation(rec.senders[0],search.nodes))
    return '\n\n'.join(blocks)


def evidence_report(search,numbered):
    lines = ['# Evidence for review','',
             'Each section retrieves graph assertions and their source passages. Sender headers identify the author. '
             'Review the passages before drawing conclusions about responsibility, chronology or missing facts.']
    for i,(q,_,_) in enumerate(QUESTIONS,1):
        rows = numbered[i]
        lines.extend(['',f'## {i}. {q}','',render(search,rows)])
    return '\n'.join(lines)+'\n'
