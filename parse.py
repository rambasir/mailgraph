"""Split decoded email into occurrences. Offsets count Unicode code points."""
import hashlib
import json
import re
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses
from html.parser import HTMLParser

HEADER = re.compile(r'^(From|To|Cc|Bcc|Sent|Date|Subject|Message-ID|Reply-To|X-From|X-To|X-cc|[\w-]+):[ \t]*(.*)$', re.I)
FIELDS = {'from', 'to', 'cc', 'bcc', 'sent', 'date', 'subject', 'message-id', 'reply-to', 'x-from', 'x-to', 'x-cc'}
MARK = re.compile(r'^\s*(?:-+\s*(?:original message|forwarded (?:message|by\b.*?))\s*-*|begin forwarded message:)\s*$', re.I)
ON = re.compile(r'^On (.+) wrote:\s*$', re.I)
PREFIX = re.compile(r'^[ \t]*(?:>[ \t]?)+')
EMAIL = re.compile(r'[\w.!#$%&\'*+/=?^_`{|}~-]+@[\w.-]+\.[a-z]{2,}', re.I)


def sid(kind, *parts):
    data = json.dumps(parts, ensure_ascii=False, separators=(',', ':')).encode()
    return kind + '_' + hashlib.sha256(data).hexdigest()[:24]


def clean_line(line):
    return PREFIX.sub('', line).rstrip('\r\n')


def projection(body):
    """Collapse whitespace for matching, map each output character back to its source."""
    chars, locations = [], []
    pos = 0
    for line in body.splitlines(keepends=True):
        prefix = PREFIX.match(line)
        start = prefix.end() if prefix else 0
        for i in range(start, len(line)):
            c = line[i]
            if c.isspace():
                if chars and chars[-1] != ' ':
                    chars.append(' ')
                    locations.append(pos + i)
            else:
                chars.append(c)
                locations.append(pos + i)
        pos += len(line)
    if chars and chars[-1] == ' ':
        chars.pop()
        locations.pop()
    return ''.join(chars), locations


class VisibleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag in ('style', 'script'):
            self.hidden += 1
        if tag in ('br', 'p', 'div', 'tr', 'li'):
            self.parts.append('\n')

    def handle_endtag(self, tag):
        if tag in ('style', 'script'):
            self.hidden = max(0, self.hidden - 1)
        if tag in ('p', 'div', 'tr', 'li'):
            self.parts.append('\n')


def decode(raw):
    """Retain plain source when possible. MIME citations refer to the decoded view."""
    try:
        plain = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        plain = raw.decode('cp1252', errors='replace')
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    if not (msg['MIME-Version'] or msg['Content-Type'] or msg['Content-Transfer-Encoding']):
        return plain, 'plain text'
    headers = plain.splitlines(keepends=True)
    head = []
    for line in headers:
        if not line.strip():
            break
        head.append(line)
    part = msg.get_body(preferencelist=('plain', 'html'))
    if part is None:
        return ''.join(head) + '\n', 'no inline text MIME part'
    content = part.get_content()
    view = 'decoded MIME text'
    if part.get_content_type() == 'text/html':
        parser = VisibleText()
        parser.feed(content)
        content = ''.join(parser.parts)
        view = 'decoded HTML visible text'
    return ''.join(head) + '\n' + content, view


def split_messages(raw):
    text, view = decode(raw)
    lines = text.splitlines(keepends=True)
    segments = []
    headers, body = [], []
    in_header = True
    depth = None
    lotus = {}
    # Notes prints author and timestamp on unlabelled lines above To/Cc/Subject.
    for i,line in enumerate(lines):
        stamp = clean_line(line).strip()
        if not re.fullmatch(r'\d{1,2}/\d{1,2}/\d{2,4}\s+\d{1,2}:\d{2}(?:\s*[AP]M)?',stamp,re.I):
            continue
        if i and any(re.match(r'\s*(?:to|cc|subject):',clean_line(s),re.I) for s in lines[i+1:i+4]):
            name = clean_line(lines[i-1]).strip()
            if re.fullmatch(r"[\w.'/-]+(?: [\w.'/-]+){1,5}",name):
                lotus[i-1] = 'from'
                lotus[i] = 'date'
    def finish():
        if headers or ''.join(body).strip():
            segments.append({'headers': headers.copy(), 'body': ''.join(body), 'view': view})
        headers.clear()
        body.clear()

    for i, line in enumerate(lines):
        visible = clean_line(line)
        prefix = PREFIX.match(line)
        line_depth = prefix[0].count('>') if prefix else 0
        if i in lotus:
            if lotus[i]=='from':
                finish()
                depth = None
            in_header = True
            headers.append([lotus[i],visible.strip(),line.rstrip('\r\n')])
            continue
        if MARK.match(visible) or ON.match(visible):
            finish()
            depth = None
            if ON.match(visible):
                headers.append(['attribution', ON.match(visible)[1], line.rstrip('\r\n')])
            in_header = True
            continue
        match = HEADER.match(visible.lstrip())
        if match and match[1].lower() == 'from' and not in_header:
            nearby = [clean_line(x).lstrip() for x in lines[i+1:i+6]]
            if any(re.match(r'(?:to|sent|date|subject|cc):', x, re.I) for x in nearby):
                finish()
                in_header = True
                depth = None
        if in_header:
            if match and (match[1].lower() in FIELDS or any(h[0] != 'attribution' for h in headers)
                          or match[1].lower() in ('mime-version', 'return-path', 'received', 'content-type')):
                headers.append([match[1].lower(), match[2], line.rstrip('\r\n')])
                continue
            if not visible.strip() and (not headers or headers[-1][0] == 'attribution'):
                continue
            if visible[:1] in (' ', '\t') and headers and visible.strip():
                headers[-1][1] += ' ' + visible.strip()
                headers[-1][2] += '\n' + line.rstrip('\r\n')
                continue
            in_header = False
            if not visible.strip():
                continue
        if visible.strip():
            if depth is not None and line_depth!=depth and body:
                finish()
            depth = line_depth
        body.append(line)
    finish()
    return segments


def contacts(value):
    # Outlook sometimes leaves "Last, First" unquoted. Fix only an entire,
    # unambiguous display-name/address pair or a two-token bare name.
    name_part = r"[A-Za-zÀ-ž.'-]+"
    reversed_name = re.fullmatch(
        rf'\s*({name_part}),\s*({name_part})(?:\s*<([^<>]+)>)?\s*',value)
    if reversed_name:
        last,first,address = reversed_name.groups()
        if not address or EMAIL.fullmatch(address):
            yield f'{first} {last}', (address or '').casefold()
            return
    if ';' in value and '"' not in value:
        for part in value.split(';'):
            if part.strip():
                yield from contacts(part.strip())
        return
    tail = re.fullmatch(r'(.+>)\s*,\s*([A-Za-zÀ-ž.\'-]+(?: [A-Za-zÀ-ž.\'-]+){1,3})',value)
    if tail:
        yield from contacts(tail[1])
        yield tail[2], ''
        return
    # Python 3.13's strict mode discards an entire list for one malformed address.
    try:
        pairs = getaddresses([value], strict=False)
    except TypeError:
        pairs = getaddresses([value])
    seen = set()
    for name, address in pairs:
        if EMAIL.fullmatch(address):
            key = address.casefold()
            if key not in seen:
                yield name.strip(), key
                seen.add(key)
    if not seen and re.fullmatch(r"[A-Za-zÀ-ž.'-]+(?: [A-Za-zÀ-ž.'-]+){1,3}", value.strip()):
        yield value.strip(), ''
