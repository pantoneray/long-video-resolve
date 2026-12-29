"""Word-aware line breaks for the target-language subtitle region."""
import ctypes
import os
import re
import sys
from ctypes.util import find_library
from functools import lru_cache
from pathlib import Path


MIN_TARGET_FIRST_LINE_WORDS = 3
MIN_TARGET_CHINESE_GAP_PX = 8
NATIVE_SUBTITLE_CHARACTERS_PER_LINE = 60
DEFAULT_TWO_LINE_MAX_WIDTH_PX = 1700
WORD_GROUP = re.compile(r'[^\s\u200b]+')
MYANMAR = re.compile(r'[\u1000-\u109f\uaa60-\uaa7f\ua9e0-\ua9ff]')


def native_line_length(text):
    """Count the UTF-16 units used by the native subtitle editor."""
    return len(text.encode('utf-16-le')) // 2


@lru_cache(maxsize=1)
def myanmar_iterator():
    if os.name == 'nt':
        library = str(Path(os.environ['SystemRoot']) / 'System32' / 'icu.dll')
    elif sys.platform == 'darwin':
        library = '/usr/lib/libicucore.A.dylib'
    else:
        library = find_library('icuuc')
    try:
        if not library:
            raise OSError('ICU library is missing')
        icu = ctypes.CDLL(library)
        version = re.search(r'\.so\.(\d+)', library)
        suffix = f'_{version[1]}' if version else ''

        def bind(name, result, *arguments):
            function = getattr(icu, name + suffix)
            function.restype = result
            function.argtypes = arguments
            return function

        pointer = ctypes.c_void_p
        integer = ctypes.c_int32
        return (
            bind('ubrk_open', pointer, ctypes.c_int, ctypes.c_char_p, pointer, integer, ctypes.POINTER(integer)),
            bind('ubrk_first', integer, pointer),
            bind('ubrk_next', integer, pointer),
            bind('ubrk_getRuleStatus', integer, pointer),
            bind('ubrk_close', None, pointer),
        )
    except (OSError, AttributeError) as exc:
        raise ValueError('无法加载系统 ICU 缅语词典分词，请检查运行环境') from exc


def myanmar_words(text):
    """Use ICU word status to ignore punctuation and preserve UTF-16 boundaries."""
    open_iterator, first, next_boundary, status, close = myanmar_iterator()
    positions = [0]
    for index, char in enumerate(text, 1):
        if ord(char) > 0xffff:
            positions.append(None)
        positions.append(index)
    buffer = ctypes.create_string_buffer(text.encode('utf-16-le'))
    error = ctypes.c_int32()
    iterator = open_iterator(1, b'my', buffer, len(positions) - 1, ctypes.byref(error))
    try:
        if not iterator or error.value > 0:
            raise ValueError(f'缅语词典分词失败（ICU {error.value}）')
        start = first(iterator)
        while (end := next_boundary(iterator)) >= 0:
            if status(iterator) >= 100:
                yield positions[start], positions[end]
            start = end
    finally:
        if iterator:
            close(iterator)


def word_spans(text, locale):
    if locale in ('ja','yue'):
        return [m.span() for m in re.finditer(r'[一-鿿ぁ-んァ-ヺ々]|[A-Za-z0-9]+',text)]
    if locale == 'my' and MYANMAR.search(text):
        return list(myanmar_words(text))
    return [match.span() for match in WORD_GROUP.finditer(text) if any(char.isalnum() for char in match[0])]


def word_count(text, locale):
    return len(word_spans(text, locale))


def split_options(text, locale, minimum_words):
    if locale in ('ja','yue'):
        spans=word_spans(text,locale)
        boundaries=((i,i) for i,_ in spans[minimum_words:] if text[i] not in 'ぁぃぅぇぉっゃゅょァィゥェォッャュョ' and text[i-1] not in '「（『【')
    elif locale == 'my' and MYANMAR.search(text):
        spans = word_spans(text, locale)
        boundaries = ((start, start) for start, _ in spans[minimum_words:])
    else:
        boundaries = (match.span() for match in re.finditer(r'[ \t\u200b]+', text))
    for start, end in boundaries:
        if not 0 < start <= end < len(text):
            continue
        left = text[:start].rstrip()
        right = text[end:].lstrip()
        if word_count(left, locale) >= minimum_words and word_count(right, locale):
            yield left, right


def target_line_options(lines, locale, minimum_words, measure, fits, *, two_line_fits=None):
    """Yield fitting layouts, with a single line and balanced breaks first."""
    text = ('' if locale in ('ja','yue') else ' ').join(lines)
    if fits(text):
        yield [text]

    def rank(pair):
        if locale == 'fr':
            left, right = pair
            hanging = left.casefold().split()[-1] in {
                'à','au','aux','avec','chez','dans','de','des','du','en','et','la','le','les',
                'par','pour','sans','sous','sur','un','une','vers','ou','que','qui','ce','cette',
                'ces','mon','ma','mes','ton','ta','tes','son','sa','ses','notre','nos','votre','vos',
                'leur','leurs','autour'}
            a, b = measure(left), measure(right)
            # Favor punctuation within a balanced range. Keep French spaced punctuation attached.
            penalty = 0 if left.endswith((',', '.', ':', ';', '?', '!')) else .18 * (a + b)
            return (right[0] in ',.:;?!»' or left.endswith('«'), word_count(right, locale) < 2,
                    hanging, abs(a - b) + penalty)
        return word_count(pair[1], locale) == 1, max(map(measure, pair))

    pairs = sorted(split_options(text, locale, minimum_words), key=rank)
    yielded = set()
    for pair in pairs:
        if all(fits(line) for line in pair):
            yielded.add(pair)
            yield list(pair)
    if two_line_fits is not None:
        for pair in pairs:
            if pair not in yielded and all(two_line_fits(line) for line in pair):
                yield list(pair)


def target_lines(lines, locale, minimum_words, measure, fits):
    return next(target_line_options(lines, locale, minimum_words, measure, fits), None)


def caption_text_matches(source, source_count, display, display_count, locale):
    """Preserve both texts across soft breaks and Burmese word boundaries."""
    def normalize(text):
        return ' '.join(text.replace('\u200b', ' ').split())

    if normalize(' '.join(source[source_count:])) != normalize(' '.join(display[display_count:])):
        return False
    original = normalize(' '.join(source[:source_count]))
    shown = [normalize(line) for line in display[:display_count]]
    return original == ' '.join(shown) or (locale in ('my','ja','yue') and original == ''.join(shown) or locale in ('ja','yue') and normalize(''.join(source[:source_count])) == ''.join(shown))
