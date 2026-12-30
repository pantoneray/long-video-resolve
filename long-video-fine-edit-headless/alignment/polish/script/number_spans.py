"""Polish numeric preparation; original subtitle content is never rewritten."""
import importlib.util
from pathlib import Path
import re
import unicodedata
from num2words import num2words

_spec = importlib.util.spec_from_file_location('_polish_numeric_config', Path(__file__).with_name('language_config.py'))
_config = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_config)
normalize_text = _config.normalize_text
PENALTY = 0.5
MAX_SECONDS = 5.0
MIN_ANCHOR_SCORE = -2.0
MONTHS = 'stycznia lutego marca kwietnia maja czerwca lipca sierpnia września października listopada grudnia'
# Match canonical and decomposed month spellings without changing audit offsets.
SPACE = r'[ \t\u00a0\u202f]'
MONTH_FORMS = sorted({form for month in MONTHS.split()
                      for form in (month, unicodedata.normalize('NFD', month))})
DATE = r'[0-9]{1,2}' + SPACE + r'+(?:' + '|'.join(MONTH_FORMS) + ')' + SPACE + r'+[0-9]{4}'
# Longest whole expression first; separators may never be silently stripped.
DIGITS = r'[0-9²³¹¼-¾⁰-⁹₀-₉]+'
ATOM = DIGITS + r'(?:(?:' + SPACE + r'*[.,:/⁄–—−×*^+-]|[eE][+-]?)' + SPACE + r'*' + DIGITS + '|' + SPACE + r'+' + DIGITS + r')*'
SIGN = r'[+−-]'
CURRENCY = r'(?:PLN\b|USD\b|EUR\b|[$€£¥])'
PREFIX = r'(?:(?:' + SIGN + SPACE + r'*(?:' + CURRENCY + SPACE + r'*)?|' + CURRENCY + SPACE + r'*(?:' + SIGN + SPACE + r'*)?))?'
EXPRESSION = re.compile(PREFIX + '(?:' + DATE + '|' + ATOM + r')(?:' + SPACE + r'*(?:zł(?!\w)|PLN\b|USD\b|EUR\b|[%‰]|[$€£¥]))?', re.I)



def selected_lines(content):
    selected, has_words, offset = [], False, 0
    for original in content.splitlines(keepends=True):
        line = re.sub(r'<[^>]+>|\{[^}]+\}', lambda m: ' ' * len(m.group()), original)
        letters = [c for c in line if unicodedata.category(c).startswith('L')]
        if letters and all('LATIN' in unicodedata.name(c, '') for c in letters):
            selected.append((line.rstrip('\r\n'), offset))
            has_words = True
        elif not letters and any(c.isnumeric() for c in line):
            selected.append((line.rstrip('\r\n'), offset))
        offset += len(original)
    if not has_words:
        raise ValueError('No Polish words; numeric-only subtitle or ambiguous numeric-line ownership')
    return selected


def plain(text, vocab):
    if any(c.isnumeric() for c in text) or any(c in text for c in '%‰×^+−$€£¥=@'):
        raise ValueError(f'Unrecognized numeric notation: {text!r}')
    if not any(c.isalpha() for c in text):
        if any(c not in ' \t.,;:!?()[]{}\"\'’/\\-–—' for c in text):
            raise ValueError(f'Unrecognized symbols: {text!r}')
        return ''
    return normalize_text(text, vocab)[0]


def cardinal(value):
    if value > 999999999:
        raise ValueError('integer exceeds supported range')
    return num2words(value, lang='pl')


def convert(original):
    value = unicodedata.normalize('NFC', original).strip()
    sign = ''
    def take_sign(value):
        if value.startswith(('-', '−', '+')):
            return ('plus ' if value[0] == '+' else 'minus '), value[1:].lstrip()
        return '', value
    sign, value = take_sign(value)
    prefix = re.match(r'PLN\b\s*', value, re.I)
    suffix = re.search(r'\s*(?:PLN|zł)$', value, re.I)
    currency = bool(prefix or suffix)
    if prefix and suffix:
        raise ValueError('duplicate currency markers')
    if prefix:
        value = value[prefix.end():]
        inner_sign, value = take_sign(value)
        if inner_sign and sign:
            raise ValueError('duplicate numeric signs')
        sign = sign or inner_sign
    elif suffix:
        value = value[:suffix.start()]
    percent = value.endswith('%')
    if percent:
        if currency:
            raise ValueError('mixed currency and percentage')
        value = value[:-1].rstrip()
    if not re.fullmatch(r'(?:[0-9]+|[0-9]{1,3}(?:[ \t\u00a0\u202f][0-9]{3})+)(?:,[0-9]+)?', value):
        raise ValueError('date/time, ambiguous or complex numeric notation')
    value = re.sub(r'[ \t\u00a0\u202f]', '', value)
    integer, sep, fraction = value.partition(',')
    if len(integer) > 1 and integer.startswith('0'):
        raise ValueError('leading zeros')
    words = cardinal(int(integer))
    if len(fraction) > (2 if currency else 6):
        raise ValueError('too many decimal places')
    if currency:
        # Decimal string avoids float rounding and num2words integer-as-cents semantics.
        from decimal import Decimal
        words = num2words(Decimal(integer + '.' + (fraction or '00')), lang='pl', to='currency', currency='PLN', separator=' i')
        if not sep:
            words = words.split(' i ', 1)[0]  # no unspoken zero-grosz suffix
    elif sep:
        zeros = len(fraction) - len(fraction.lstrip('0'))
        tail = fraction.lstrip('0')
        words += ' przecinek ' + ' '.join(['zero'] * zeros + ([cardinal(int(tail))] if tail else []))
    if percent:
        words += ' procent'
    return sign + words


def prepare(content, vocab):
    lines = selected_lines(content)
    if not any(c.isnumeric() for line, _ in lines for c in line):
        return None  # preserve the existing no-number path exactly
    fragments = []
    for line, offset in lines:
        last = 0
        for match in EXPRESSION.finditer(line):
            if ((match.start() and line[match.start()-1].isalnum()) or
                    (match.end() < len(line) and line[match.end()].isalnum())):
                raise ValueError(f'Number attached to identifier: {match.group()!r}')
            between = line[last:match.start()]
            if last and between.strip() and all(c in '.:/⁄–—−×*^+- \t' for c in between):
                raise ValueError(f'Malformed numeric separator: {between!r}')
            text = plain(between, vocab)
            if text:
                fragments.append(dict(kind='text', text=text))
            original = match.group()
            item = dict(original=original, source_start=offset+match.start(), source_end=offset+match.end(),
                        expression_type=('date' if re.fullmatch(DATE, original, re.I) or re.fullmatch(r'[0-9]{1,4}[./-][0-9]{1,2}[./-][0-9]{1,4}', original) else
                                         'time' if ':' in original else 'percentage' if '%' in original else
                                         'currency' if re.search(r'zł|PLN|USD|EUR|[$€£¥]', original, re.I) else 'numeric'))
            try:
                rendered = convert(original)
                rendered = normalize_text(rendered, vocab)[0]
                item.update(kind='number', text=rendered, action='converted')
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
                components = previous.get('components', [dict(previous)]) + [dict(item)]
                previous.update(components=components, expression_type='merged', kind='unknown', text=None, action='skipped', reason='adjacent numeric group',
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
        raise ValueError('No Polish text anchors')
    for item in unknowns:
        i = item['token_index']
        left = [w for w in words if w[1] <= i]
        right = [w for w in words if w[0] > i]
        if not left or not right:
            raise ValueError(f'Complex number {item["original"]!r} requires text words on both sides in the same cue')
        item['left_word'], item['right_word'] = left[-1], right[0]
    return dict(ids=ids, text=' '.join(rendered), numbers=numbers, unknowns=unknowns, virtual_id=virtual_id,
                settings=dict(unknown_penalty=PENALTY, max_unknown_seconds=MAX_SECONDS, min_anchor_score=MIN_ANCHOR_SCORE))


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
