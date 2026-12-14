"""Pin a human interpretation to graph evidence from a specific corpus snapshot."""
import json
from .parse import sid
from .query import QUESTIONS, citation_id, render_citation


def snapshot_id(graph):
    docs = [(n['id'],n['source_sha256']) for n in graph['nodes'] if n['type']=='document']
    # Also changes when a quoted message is suppressed inside a retained document.
    return sid('snapshot',docs,[e['id'] for e in graph['edges']])


class Review:
    def __init__(self,graph):
        self.nodes = {n['id']:n for n in graph['nodes']}
        self.refs = {citation_id(r):r for e in graph['edges'] for r in e['evidence']}
        self.snapshot = snapshot_id(graph)

    def save(self,db,data,before_commit=lambda:None):
        if not isinstance(data,dict) or data.get('snapshot')!=self.snapshot:
            raise ValueError('Review must name the current snapshot from metrics.json')
        answers = data.get('answers')
        if not isinstance(answers,list) or not answers:
            raise ValueError('Review needs a nonempty answers list')
        seen = set()
        with db:
            for answer in answers:
                number = answer.get('number')
                if type(number) is not int or not 1<=number<=10 or number in seen:
                    raise ValueError('Invalid or repeated question number')
                seen.add(number)
                if answer.get('coverage') not in ('answered','partial','insufficient'):
                    raise ValueError('Invalid review coverage')
                claims = answer.get('claims')
                if not isinstance(claims,list) or (not claims and answer['coverage']!='insufficient'):
                    raise ValueError('Answered and partial results need cited claims')
                for claim in claims:
                    if not isinstance(claim.get('text'),str) or not claim['text'].strip():
                        raise ValueError('Missing reviewed claim')
                    refs = claim.get('citations')
                    if not isinstance(refs,list) or not refs or any(r not in self.refs for r in refs):
                        raise ValueError('Each reviewed claim needs a valid graph citation')
                db.execute('INSERT OR REPLACE INTO review VALUES(?,?)',(number,json.dumps(answer)))
            before_commit()

    def render(self,answer):
        number = answer['number']
        blocks = [f"## {number}. {QUESTIONS[number-1][0]}",f"Coverage · {answer['coverage']}"]
        for claim in answer['claims']:
            blocks.append(claim['text'])
            blocks.extend(render_citation(self.refs[key],self.nodes) for key in claim['citations'])
        if not answer['claims']:
            blocks.append('The reviewed graph evidence is insufficient to establish an answer.')
        return '\n\n'.join(blocks)


def saved(db):
    return [json.loads(r[0]) for r in db.execute('SELECT payload FROM review ORDER BY number')]
