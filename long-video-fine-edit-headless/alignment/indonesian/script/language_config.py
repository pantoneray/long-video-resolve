"""Indonesian model identity and transcript normalization (no stdlib shadowing)."""
from collections import Counter
from pathlib import Path
import re
import unicodedata

MODEL_ID = "cahya/wav2vec2-large-xlsr-indonesian"
MODEL_REVISION = "fe66c9f1114e958d0c08de5dcc7e82bb8001d4a1"
WEIGHTS_SHA256 = "c5040535ffd0d67f26d24fbebbc3b9c887450085e7014c9294e25494d7b3954b"
MODEL_PATH = Path(__file__).resolve().parents[1] / "models/wav2vec2-large-xlsr-indonesian"

_DIGITS = ("nol", "satu", "dua", "tiga", "empat", "lima", "enam", "tujuh", "delapan", "sembilan")


def integer_words(number):
    """Nonnegative Indonesian cardinals below one quadrillion."""
    if not 0 <= number < 10**15:
        raise ValueError("Number must be below 1,000,000,000,000,000; supply its spoken form")
    if number < 10:
        return _DIGITS[number]
    if number < 20:
        return {10: "sepuluh", 11: "sebelas"}.get(number, _DIGITS[number % 10] + " belas")
    for divisor, name in ((10**12, "triliun"), (10**9, "miliar"), (10**6, "juta"),
                          (1000, "ribu"), (100, "ratus"), (10, "puluh")):
        if number >= divisor:
            quotient, remainder = divmod(number, divisor)
            prefix = "se" + name if quotient == 1 and divisor in (100, 1000) else integer_words(quotient) + " " + name
            return prefix + (" " + integer_words(remainder) if remainder else "")


def number_words(token):
    """Read Indonesian dot-grouped integers and comma decimals without float loss."""
    if not re.fullmatch(r"(?:[0-9]+|[1-9][0-9]{0,2}(?:\.[0-9]{3})+)(?:,[0-9]+)?", token):
        raise ValueError(f"Ambiguous number {token!r}; use Indonesian thousands dots/decimal comma or its spoken form")
    integer, separator, fraction = token.partition(",")
    digits = integer.replace(".", "")
    if len(digits) > 1 and digits.startswith("0"):
        words = " ".join(_DIGITS[int(c)] for c in digits)
    else:
        if len(digits) > 15:
            raise ValueError(f"Number {token!r} is too large; supply its spoken form")
        words = integer_words(int(digits))
    if separator:
        words += " koma " + " ".join(_DIGITS[int(c)] for c in fraction)
    return words


def indonesian_text(content):
    lines = []
    for line in content.splitlines():
        line = re.sub(r"<[^>]+>|\{[^}]+\}", "", line)
        letters = [c for c in line if unicodedata.category(c).startswith("L")]
        # A Chinese translation may contain Latin abbreviations such as DNA.
        if letters and all("LATIN" in unicodedata.name(c, "") for c in letters):
            lines.append(line)
    if not lines:
        raise ValueError("No Indonesian Latin-script line; put translation on a separate line")
    return " ".join(lines)


def normalize_text(text, vocab):
    text = unicodedata.normalize("NFKC", text).lower()
    out, changed, unsupported = [], Counter(), Counter()
    # Approximate the Mandarin affricate with Indonesian c for known names.
    # Apply these readings to the alignment input only.
    if 'q' not in vocab:
        readings = {'quran': 'kuran', 'qingyun': 'cingyun',
                    'chongqing': 'chongcing', 'qian': 'cian'}

        def known_reading(match):
            original = match.group()
            spoken = readings[original]
            if not all(letter in vocab for letter in spoken):
                return original
            changed[f'{original}->{spoken}'] += 1
            return spoken

        text = re.sub(r'\b(?:' + '|'.join(readings) + r')\b', known_reading, text)
    def expand(match):
        original = match.group()
        spoken = number_words(original)
        changed[f"{original}->{spoken}"] += 1
        return " " + spoken + " "
    text = re.sub(r"[0-9]+(?:[.,][0-9]+)*", expand, text)
    for char in text:
        if char.isspace():
            out.append(" ")
        elif char in vocab and len(char) == 1 and char != "|":
            out.append(char)
        elif char in "'’ʼ":
            changed[char] += 1
        elif unicodedata.category(char).startswith(("P", "S", "C")):
            out.append(" ")
            changed[char] += 1
        elif "LATIN" in unicodedata.name(char, ""):
            base = "".join(c for c in unicodedata.normalize("NFKD", char)
                           if not unicodedata.category(c).startswith("M"))
            if base and all(c in vocab and c.isalpha() for c in base):
                out.extend(base)
                changed[f"{char}->{base}"] += 1
            else:
                unsupported[char] += 1
        else:
            unsupported[char] += 1
    if unsupported:
        raise ValueError(f"Unsupported characters: {dict(unsupported)}")
    normalized = " ".join("".join(out).split())
    if not normalized:
        raise ValueError("Empty Indonesian text after normalization")
    return normalized, dict(changed)
