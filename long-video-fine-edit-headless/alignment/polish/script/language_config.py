"""Pinned Polish model and lossless Polish alphabet normalization."""
from pathlib import Path
from collections import Counter
import re
import unicodedata

MODEL_ID = 'jonatasgrosman/wav2vec2-large-xlsr-53-polish'
MODEL_REVISION = '6b1cea36bd8bc5f65ec8081667cd9c0207d51970'
WEIGHTS_SHA256 = '1bd2a29f3b6093cc7a0f9ad39d56b5b11ae00f588878035e117e379dd3c204a6'
MODEL_PATH = Path(__file__).resolve().parents[1] / 'models/wav2vec2-large-xlsr-53-polish'


def polish_text(content):
    lines = []
    for line in content.splitlines():
        line = re.sub(r'<[^>]+>|\{[^}]+\}', '', line)
        letters = [c for c in line if unicodedata.category(c).startswith('L')]
        if letters and all('LATIN' in unicodedata.name(c, '') for c in letters):
            lines.append(line)
        elif not letters and any(c.isnumeric() for c in line):
            raise ValueError('Numeric-only line is unsupported; supply spoken Polish text')
    if not lines:
        raise ValueError('No Polish Latin-script line; put translation on a separate line')
    return ' '.join(lines)


def normalize_text(text, vocab):
    text = unicodedata.normalize('NFC', text).lower()
    out, changed, unsupported = [], Counter(), Counter()
    for char in text:
        if char.isnumeric():
            unsupported[char] += 1
        elif char.isspace():
            out.append(' ')
        elif char in "'’ʼ":
            changed[char] += 1
        elif unicodedata.category(char).startswith(('P', 'S', 'C')):
            out.append(' ')
            changed[char] += 1
        elif char in vocab and len(char) == 1 and char != '|':
            out.append(char)
        else:
            unsupported[char] += 1
    if unsupported:
        raise ValueError(f'Unsupported letters/numbers; supply spoken Polish text: {dict(unsupported)}')
    normalized = ' '.join(''.join(out).split())
    if not normalized:
        raise ValueError('Empty Polish text after normalization')
    return normalized, dict(changed)
