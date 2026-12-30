"""Language-specific text and numeric preparation for forced alignment."""
from dataclasses import dataclass
from functools import lru_cache
import re
import unicodedata as ud

from num2words import num2words
import regex

from .models import OMNI, SWEDISH, Model


@dataclass(frozen=True)
class Language:
    locale: str
    script: str
    decimal: str
    point: str
    group: str = " "
    model: Model = OMNI


LANGUAGES = {
    "russian": Language("ru", "CYRILLIC", ",", "запятая"),
    "japanese": Language("ja", "JAPANESE", ".", "点", ","),
    "burmese": Language("my", "MYANMAR", ".", "ဒသမ", ","),
    "turkish": Language("tr", "LATIN", ",", "virgül", "."),
    "tamil": Language("ta", "TAMIL", ".", "புள்ளி", ","),
    "hebrew": Language("he", "HEBREW", ".", "נקודה", ","),
    "ukrainian": Language("uk", "CYRILLIC", ",", "кома"),
    "italian": Language("it", "LATIN", ",", "virgola", "."),
    "portuguese": Language("pt", "LATIN", ",", "vírgula", "."),
    "german": Language("de", "LATIN", ",", "komma", "."),
    "mongolian": Language("mn", "CYRILLIC", ".", "цэг", ","),
    "malagasy": Language("mg", "LATIN", ",", "faingo"),
    "french": Language("fr", "LATIN", ",", "virgule"),
    "swedish": Language("sv", "LATIN", ",", "komma", " ", SWEDISH),
}

UNKNOWN = -1
NUMBER = r"\p{N}+"
EXPRESSION = regex.compile(
    rf"(?:(?<!\w)(?:USD|MYR|RM|EUR|SEK|TRY|ILS|UAH|MNT|INR|MMK)\s*(?=\d)|[$€£¥₪₹₺₮₴]\s*|[+−-](?=\s*\d)\s*)?"
    rf"{NUMBER}(?:(?:[.,．，:]|\h*[/⁄×*^+−–—-]|[eExX][+−-]?)\s*{NUMBER}|\h+{NUMBER})*"
    r"(?:\s*(?:[%‰$€£¥₪₹₺₮₴]|°[CF]?|(?:USD|MYR|RM|EUR|SEK|TRY|ILS|UAH|MNT|INR|MMK)\b))?",
    regex.IGNORECASE,
)
TAG = re.compile(r"<[^>]+>|\{[^}]+\}")


@lru_cache
def cldr(locale):
    from unicode_rbnf import RbnfEngine

    return RbnfEngine.for_language(locale)


MN_UNITS = "тэг нэг хоёр гурав дөрөв тав зургаа долоо найм ес".split()
MN_COMBINING = "тэг нэг хоёр гурван дөрвөн таван зургаан долоон найман есөн".split()
MN_TENS = "тэг арав хорь гуч дөч тавь жар дал ная ер".split()
MN_LINK = "тэг арван хорин гучин дөчин тавин жаран далан наян ерэн".split()
TR_UNITS = "sıfır bir iki üç dört beş altı yedi sekiz dokuz".split()
TR_TENS = "sıfır on yirmi otuz kırk elli altmış yetmiş seksen doksan".split()
MG_UNITS = "aotra iray roa telo efatra dimy enina fito valo sivy".split()
MG_TENS = "aotra folo roapolo telopolo efapolo dimampolo enimpolo fitopolo valopolo sivifolo".split()
MG_HUNDREDS = "aotra zato roanjato telonjato efajato dimanjato eninjato fitonjato valonjato sivinjato".split()


def mongolian_cardinal(number, combining=False):
    if number < 10:
        return (MN_COMBINING if combining else MN_UNITS)[number]
    for scale, word, linked in ((10**9, "тэрбум", "тэрбум"),
                                (10**6, "сая", "сая"),
                                (1000, "мянга", "мянган"),
                                (100, "зуу", "зуун")):
        if number >= scale:
            head, tail = divmod(number, scale)
            phrase = f"{mongolian_cardinal(head, True)} {linked if tail or combining else word}"
            return f"{phrase} {mongolian_cardinal(tail, combining)}" if tail else phrase
    head, tail = divmod(number, 10)
    word = (MN_LINK if tail or combining else MN_TENS)[head]
    return f"{word} {mongolian_cardinal(tail, combining)}" if tail else word


def cardinal(number, locale):
    if locale == "mn":
        return mongolian_cardinal(number)
    if locale == "tr":
        return turkish_cardinal(number)
    if locale == "mg":
        return malagasy_cardinal(number)
    if locale in {"my", "ta"}:
        from unicode_rbnf import FormatPurpose

        return cldr(locale).format_number(number, purpose=FormatPurpose.CARDINAL).text
    return num2words(number, lang=locale)


def turkish_cardinal(number):
    if number < 10:
        return TR_UNITS[number]
    for scale, word in ((10**9, "milyar"), (10**6, "milyon"), (1000, "bin"), (100, "yüz")):
        if number >= scale:
            head, tail = divmod(number, scale)
            prefix = "" if head == 1 and scale in (100, 1000) else turkish_cardinal(head) + " "
            return prefix + word + (" " + turkish_cardinal(tail) if tail else "")
    head, tail = divmod(number, 10)
    return TR_TENS[head] + (" " + TR_UNITS[tail] if tail else "")


def malagasy_cardinal(number):
    if number < 10:
        return MG_UNITS[number]
    for scale, word in ((10**9, "lavitrisa"), (10**6, "tapitrisa"), (10**5, "hetsy"),
                        (10**4, "alina"), (1000, "arivo"), (100, "zato"), (10, "folo")):
        if number >= scale:
            head, tail = divmod(number, scale)
            if scale == 10:
                phrase = MG_TENS[head]
            elif scale == 100:
                phrase = MG_HUNDREDS[head]
            elif scale == 1000 and head == 1:
                phrase = word
            else:
                phrase = f"{malagasy_cardinal(head)} {word}"
            if not tail:
                return phrase
            lower = "iraika" if tail == 1 else malagasy_cardinal(tail)
            join = "ambin'ny" if scale == 10 and head == 1 else "amby" if number < 200 else "sy"
            return f"{lower} {join} {phrase}"
    raise ValueError("无法展开马达加斯加语数词")


def number_words(original, language):
    if any(char.isnumeric() and not char.isdecimal() for char in original):
        raise ValueError("特殊数字字符")
    value = "".join(str(ud.decimal(char)) if char.isdecimal() else char for char in original)
    value = value.translate(str.maketrans({"．": ".", "，": ",", "\u00a0": " ", "\u202f": " "}))
    integer, _, fraction = value.partition(language.decimal)
    group = re.escape(language.group)
    grouping = rf"[1-9][0-9]{{0,2}}(?:{group}[0-9]{{3}})+"
    if language.locale == "ta":
        grouping = rf"(?:{grouping}|[1-9][0-9]?(?:{group}[0-9]{{2}})*{group}[0-9]{{3}})"
    if not re.fullmatch(rf"(?:0|[1-9][0-9]*|{grouping})", integer):
        raise ValueError("数字格式或读法不明确")
    if language.decimal in value and not re.fullmatch(r"[0-9]{1,6}", fraction):
        raise ValueError("小数格式或读法不明确")
    digits = integer.replace(language.group, "")
    if len(digits) > 10:
        raise ValueError("数字超出普通读法范围")
    number = cardinal(int(digits), language.locale)
    if fraction:
        separator = "" if language.locale == "my" else " "
        return separator.join([number, language.point, *(cardinal(int(digit), language.locale) for digit in fraction)])
    return number


def normalize(text, language):
    text = ud.normalize("NFC", text)
    if language.locale == "sv":
        # Latin transliterations may include long vowels absent from VoxRex.
        # Keep Swedish å, ä, ö and the actual subtitle content untouched.
        text = text.translate(str.maketrans("ĀĒĪŌŪāēīōū", "AEIOUaeiou"))
    if language.locale == "tr":
        text = text.translate(str.maketrans({"I": "ı", "İ": "i"}))
    if language.locale == "uk":
        text = text.translate(str.maketrans("", "", "'’ʼ"))
    clean = []
    for char in text.lower():
        category = ud.category(char)
        if category == "Cf" or (language.locale == "he" and category.startswith("M")):
            continue
        clean.append(char if category[0] in "LM" else " ")
    return " ".join("".join(clean).split())


def selected_lines(content, language):
    selected, offset, has_target = [], 0, False
    for original in content.splitlines(keepends=True):
        line = TAG.sub(lambda match: " " * len(match[0]), original).rstrip("\r\n")
        names = [ud.name(char, "") for char in line if ud.category(char).startswith("L")]
        # The fine-edit caller has already removed the Chinese translation.
        # Kanji must stay in the alignment text, even on a kanji-only line.
        if language.locale == "ja":
            if any(not name.startswith(("HIRAGANA", "KATAKANA", "CJK ", "LATIN", "IDEOGRAPHIC", "HALFWIDTH KATAKANA"))
                   and name != "KATAKANA-HIRAGANA PROLONGED SOUND MARK" for name in names):
                raise ValueError("日语拍屏需要单语目标稿")
            has_target |= any(not name.startswith("LATIN") for name in names)
            selected.append((line, offset))
        elif not any(name.startswith(("CJK ", "IDEOGRAPHIC ")) for name in names):
            target = any(language.script in name for name in names)
            if names and any(language.script not in name and "LATIN" not in name for name in names):
                raise ValueError("字幕文字不属于所选语种的文字系统")
            if names or any(char.isnumeric() for char in line):
                selected.append((line, offset))
                has_target |= target
        offset += len(original)
    if not has_target:
        raise ValueError("缺少目标语文字或字幕只包含数字")
    return selected


def prepare(content, language, acoustic):
    fragments, numbers = [], []

    def add_text(text):
        if any(char.isnumeric() for char in text):
            raise ValueError(f"无法识别的数字格式 {text!r}")
        clean = normalize(text, language)
        if clean:
            fragments.append(("text", clean))

    for line, offset in selected_lines(content, language):
        previous = 0
        for match in EXPRESSION.finditer(line):
            before = line[match.start() - 1:match.start()] if match.start() else ""
            after = line[match.end():match.end() + 1]
            attached = any(char.isalpha() for char in before + after)
            if attached and language.script not in {"MYANMAR", "TAMIL"}:
                raise ValueError(f"数字紧邻文字，读法不明确 {match[0]!r}")
            add_text(line[previous:match.start()])
            item = {"original": match[0], "source_start": offset + match.start(),
                    "source_end": offset + match.end()}
            try:
                reading = number_words(match[0], language)
                if any(char.isnumeric() for char in reading):
                    raise ValueError("当前语种的读法规则未完整展开该数字")
                reading = normalize(reading, language)
                acoustic.encode(reading)
            except (ValueError, OverflowError) as error:
                item.update(action="unknown", reason=str(error))
                fragments.append(("unknown", item))
            else:
                item.update(action="converted", reading=reading)
                fragments.append(("number", reading))
            numbers.append(item)
            previous = match.end()
        add_text(line[previous:])

    if not any(kind == "text" for kind, _ in fragments):
        raise ValueError("字幕缺少目标语文字定位点")
    if not any(kind == "unknown" for kind, _ in fragments):
        return acoustic.encode(" ".join(value for _, value in fragments)), numbers
    if any("unknown" in (first[0], second[0]) and "text" not in (first[0], second[0])
           for first, second in zip(fragments, fragments[1:])):
        raise ValueError("相邻数字之间缺少可用的文字定位点")

    ids, anchors = [], []
    for kind, value in fragments:
        if ids and ids[-1] != UNKNOWN and kind != "unknown":
            ids.append(acoustic.delimiter)
        if kind != "text":
            if kind == "number":
                ids.extend(acoustic.encode(value))
            else:
                value["token"] = len(ids)
                ids.append(UNKNOWN)
            continue
        for word_index, word in enumerate(value.split()):
            if word_index:
                ids.append(acoustic.delimiter)
            begin = len(ids)
            ids.extend(acoustic.encode(word))
            anchors.append((begin, len(ids)))
    for item in numbers:
        if item["action"] != "unknown":
            continue
        left = [span for span in anchors if span[1] <= item["token"]]
        right = [span for span in anchors if span[0] > item["token"]]
        if not left or not right:
            raise ValueError(f"复杂数字 {item['original']!r} 需要同一条字幕内的左右文字定位点")
        item.update(left=left[-1], right=right[0])
    return ids, numbers
