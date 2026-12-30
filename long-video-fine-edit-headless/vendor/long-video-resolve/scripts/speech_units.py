"""Offline reading estimates. Text passed to SRT/Excel is never rewritten."""
from functools import lru_cache
import re
from threading import Lock
import unicodedata

UNITS = {
    'unicode_letters_digits': 'effective_characters_per_minute',
    'whitespace_words': 'words_per_minute',
    'letters_digits_spaces': 'characters_with_spaces_per_minute',
    'hiragana': 'hiragana_per_minute',
    'hindi_syllables': 'syllables_per_minute',
}


@lru_cache(maxsize=1)
def _kana_engine():
    try:
        from pykakasi import kakasi
        from num2words import num2words
    except ImportError as exc:
        raise ValueError('日语计时需要 pykakasi 和 num2words，请安装项目 requirements.txt') from exc
    return kakasi(), num2words


@lru_cache(maxsize=8192)
def hiragana_reading(line):
    # Preserve existing hiragana readings. Unknown kanji must never count as one kana.
    text = unicodedata.normalize('NFKC', line)
    if re.fullmatch(r'[ぁ-ゖゝゞー\s、。！？]*', text):
        return ''.join(re.findall('[ぁ-ゖゝゞー]', text))
    engine, number = _kana_engine()
    digits = 'ぜろ いち に さん よん ご ろく なな はち きゅう'.split()
    letters = 'えー びー しー でぃー いー えふ じー えいち あい じぇー けー える えむ えぬ おー ぴー きゅー あーる えす てぃー ゆー ぶい だぶりゅー えっくす わい ぜっと'.split()
    def read_number(match):
        token = match.group()
        if token.startswith('0') or len(token) > 16:
            return ''.join(digits[int(c)] for c in token)
        return number(int(token), lang='ja')
    text = re.sub(r'[0-9]+', read_number, text)
    text = re.sub(r'[A-Za-z]', lambda m: letters[ord(m.group().upper()) - 65], text)
    out = []
    for segment in engine.convert(text):
        for ch in segment['hira']:
            if 'ぁ' <= ch <= 'ゖ' or ch in 'ゝゞー':
                out.append(ch)
            elif ch.isalnum():
                raise ValueError('日语读音无法确定，请核对读音：' + ch)
    return ''.join(out)


_hi_lock = Lock()


@lru_cache(maxsize=1)
def _phonemes():
    # eSpeak NG retrieval mode never plays audio. Hindi pronunciation includes
    # schwa deletion and conjuncts, unlike counting Unicode characters.
    import ctypes as c
    import os
    try:
        import espeakng_loader as loader
        lib = c.CDLL(loader.get_library_path())
    except (ImportError, OSError) as exc:
        raise ValueError('印地语音节估算需要 espeakng-loader，请安装项目 requirements.txt') from exc
    lib.espeak_Initialize.argtypes = [c.c_int, c.c_int, c.c_char_p, c.c_int]
    if lib.espeak_Initialize(2, 0, os.fsencode(loader.get_data_path()), 0x8000) <= 0:
        raise ValueError('印地语读音库初始化失败')
    fn = lib.espeak_TextToPhonemes
    fn.argtypes = (c.POINTER(c.c_void_p), c.c_int, c.c_int)
    fn.restype = c.c_char_p
    return lib, fn


@lru_cache(maxsize=8192)
def hindi_syllables(line):
    import ctypes as c
    text = unicodedata.normalize('NFC', line)
    if not any(ch.isalnum() for ch in text):
        return 0
    if '\0' in text:
        raise ValueError('印地语文本含空字节')
    with _hi_lock:
        lib, phonemes = _phonemes()
        if lib.espeak_SetVoiceByName(b'hi') != 0:
            raise ValueError('未找到印地语读音库')
        raw = c.create_string_buffer(text.encode('utf-8'))
        cur = c.cast(raw, c.c_void_p)
        count = 0
        while cur.value:
            prev = cur.value
            # UTF-8 input, IPA output, space-separated phonemes. A diphthong
            # or nasalised vowel in one token constitutes one syllable nucleus.
            chunk = phonemes(c.byref(cur), 1, 2 | (32 << 8))
            if chunk is None or cur.value == prev:
                raise ValueError('印地语读音解析失败')
            tokens = re.sub(r'\([^)]*\)', '', chunk.decode()).split()
            count += sum(bool(re.search('[aeiouyɑɒæɐəɚɛɜɝɞɪɨɯɔøœɵʊʌʏ̩]', token)) for token in tokens)
    if not count:
        raise ValueError('无法确定印地语音节，请核对译稿读音')
    return count
