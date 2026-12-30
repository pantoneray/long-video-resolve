"""Prepare auditable numeric spans without changing subtitle content."""
import re
import unicodedata
from language_config import normalize_text, number_words, integer_words

PENALTY = 0.5
MAX_SECONDS = 5.0
MIN_ANCHOR_SCORE = -2.0
# Recognize numeric notation before compatibility normalization (notably 2²).
NUM = r"[\d\u00b2\u00b3\u00b9\u00bc-\u00be\u2070-\u2079\u2080-\u2089]+"
EXPRESSION = re.compile(
    rf"(?:(?:ke\s*-|rp\.?\s*|usd\s*|idr\s*|[$€£¥]|[+−-])\s*)?"
    rf"{NUM}(?:(?:[.,:/⁄\-–−×*^]|[xXeE][+−-]?)\s*{NUM}|\s+{NUM})*"
    r"(?:\s*(?:[%‰]|persen\b|rupiah\b))?", re.I)


def selected_lines(content):
    selected = []
    has_words = False
    offset = 0
    for original in content.splitlines(keepends=True):
        # Blank tags in place so audit offsets still refer to original content.
        line = re.sub(r"<[^>]+>|\{[^}]+\}", lambda m: ' ' * len(m.group()), original)
        letters = [c for c in line if unicodedata.category(c).startswith('L')]
        if letters and all('LATIN' in unicodedata.name(c, '') for c in letters):
            selected.append((line, offset))
            has_words = True
        elif not letters and any(c.isnumeric() for c in line):
            selected.append((line, offset))
        offset += len(original)
    if not has_words:
        raise ValueError('No Indonesian words; numeric-only subtitle or ambiguous numeric-line ownership')
    return selected


def plain(text, vocab):
    if any(c.isnumeric() for c in text):
        raise ValueError(f'Unrecognized numeric expression: {text!r}')
    if not any(unicodedata.category(c).startswith('L') for c in text):
        if any(not c.isspace() and c not in ".,;:!?()[]{}\"'’/\\-–—…。" and
               unicodedata.category(c) not in ('Ps', 'Pe', 'Pi', 'Pf') for c in text):
            raise ValueError(f'Unrecognized symbols: {text!r}')
        return ''
    # Reject numeric operators left outside a recognized numeric expression.
    if any(c in text for c in '%‰×^+−$€£¥'):
        raise ValueError(f'Unrecognized numeric symbols: {text!r}')
    return normalize_text(text, vocab)[0]


def prepare(content, vocab):
    fragments = []
    for line, offset in selected_lines(content):
        last = 0
        for match in EXPRESSION.finditer(line):
            before = line[last:match.start()]
            # Do not split arbitrary identifiers such as A200 or 200abc.
            if ((match.start() and line[match.start()-1].isalpha()) or
                    (match.end() < len(line) and line[match.end()].isalpha())):
                raise ValueError(f'Number attached to unrecognized identifier: {match.group()!r}')
            text = plain(before, vocab)
            if text:
                fragments.append(dict(kind='text', text=text))
            original = match.group()
            item = dict(original=original, source_start=offset+match.start(), source_end=offset+match.end())
            try:
                normalized = unicodedata.normalize('NFKC', original)
                if original != normalized and not all(c in '０１２３４５６７８９０.,，．' for c in original):
                    raise ValueError('special Unicode numeric notation')
                ordinal = re.fullmatch(r'ke\s*-([1-9][0-9]?)', normalized, re.I)
                if ordinal and 2 <= int(ordinal[1]) <= 99:
                    # Common unambiguous ordinal spelling; do not require an unknown gap.
                    item.update(kind='number', text='ke' + integer_words(int(ordinal[1])),
                                action='converted', number_type='ordinal')
                else:
                    integer = normalized.partition(',')[0].replace('.', '')
                    if len(integer) > 1 and integer.startswith('0'):
                        raise ValueError('leading zeros')
                    item.update(kind='number', text=number_words(normalized), action='converted')
            except ValueError as error:
                item.update(kind='unknown', text=None, action='skipped', reason=str(error))
            fragments.append(item)
            last = match.end()
        tail = plain(line[last:], vocab)
        if tail:
            fragments.append(dict(kind='text', text=tail))
    # Merge numeric-only groups if any component needs an unknown span.
    merged = []
    for item in fragments:
        if merged and merged[-1]['kind'] != 'text' and item['kind'] != 'text':
            previous = merged[-1]
            if previous['kind'] == 'unknown' or item['kind'] == 'unknown':
                previous.update(kind='unknown', text=None, action='skipped', reason='adjacent numeric group',
                                original=content[previous['source_start']:item['source_end']], source_end=item['source_end'])
                continue
        merged.append(item)
    ids, rendered, words, numbers, unknowns = [], [], [], [], []
    virtual_id = max(vocab.values()) + 1
    for item in merged:
        if ids:
            ids.append(vocab['|'])
        if item['kind'] == 'unknown':
            item['token_index'] = len(ids)
            ids.append(virtual_id)
            rendered.append('<numeric-gap>')
            unknowns.append(item)
        else:
            for j, word in enumerate(item['text'].split()):
                if j:
                    ids.append(vocab['|'])
                begin = len(ids)
                ids.extend(vocab[c] for c in word)
                if item['kind'] == 'text':
                    words.append((begin, len(ids)))
            rendered.append(item['text'])
        if item['kind'] != 'text':
            numbers.append(item)
    if not words:
        raise ValueError('No Indonesian text anchors')
    for item in unknowns:
        i = item['token_index']
        left = [w for w in words if w[1] <= i]
        right = [w for w in words if w[0] > i]
        if not left or not right:
            raise ValueError(f'Complex number {item["original"]!r} requires text words on both sides in the same cue')
        item['left_word'], item['right_word'] = left[-1], right[0]
    return dict(ids=ids, text=' '.join(rendered), numbers=numbers, unknowns=unknowns, virtual_id=virtual_id)


def validate(prepared, spans, times, spacing):
    failures = []
    for item in prepared['unknowns']:
        a, b, _ = spans[item['token_index']]
        left, right = item['left_word'], item['right_word']
        ls = sum(s[2] for s in spans[left[0]:left[1]]) / (left[1]-left[0])
        rs = sum(s[2] for s in spans[right[0]:right[1]]) / (right[1]-right[0])
        duration = float(times[b]-times[a]+spacing)
        reason = 'unknown interval exceeds 5 seconds' if duration > MAX_SECONDS + 1e-9 else (
            'weak text anchor' if min(ls, rs) < MIN_ANCHOR_SCORE else None)
        item.update(start=max(0, float(times[a])-spacing/2), end=float(times[b])+spacing/2,
                    duration_seconds=duration, left_word_score=ls, right_word_score=rs, failure_reason=reason)
        if reason:
            failures.append(f'{item["original"]!r}: {reason}')
    return failures
