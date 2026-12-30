import argparse
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from utils import (
    extract_audio,
    parse_bilingual_srt,
    create_silence_aware_mfa_corpus,
    collect_chunked_textgrid_words,
    merge_alignment_to_blocks,
    fill_subtitle_gaps,
    summarize_alignment_quality,
    write_srt,
    load_dictionary_words,
    compute_oov_counts,
    merge_dictionary_files,
    missing_textgrid_segment_names,
    textgrid_segment_names,
    left_edge_constrained_segment_names,
    select_left_edge_recovery_names,
    create_retry_mfa_corpus,
    install_recovered_textgrids,
    stabilize_timestamp_alignment,
    compact_internal_long_silences,
    restore_compacted_timeline,
)

DEFAULT_ALIGNMENT_BEAM = 40
DEFAULT_ALIGNMENT_RETRY_BEAM = 100
WIDE_ALIGNMENT_BEAM = 400
WIDE_ALIGNMENT_RETRY_BEAM = 1600
LOCAL_RECOVERY_ATTEMPTS = (
    (12.0, 400, 1600),
    (30.0, 800, 3200),
)
LEFT_EDGE_RECOVERY_PADDING = 12.0

def _alignment_attempts_for_timeline(timeline_scale, segmentation_strategy=None):
    """Use wide search when chunk boundaries are already acoustically bounded."""
    if segmentation_strategy in {"text_weight", "silence"}:
        return [(WIDE_ALIGNMENT_BEAM, WIDE_ALIGNMENT_RETRY_BEAM)]
    if timeline_scale < 0.9 and segmentation_strategy != "silence":
        return [(WIDE_ALIGNMENT_BEAM, WIDE_ALIGNMENT_RETRY_BEAM)]
    return [
        (DEFAULT_ALIGNMENT_BEAM, DEFAULT_ALIGNMENT_RETRY_BEAM),
        (WIDE_ALIGNMENT_BEAM, WIDE_ALIGNMENT_RETRY_BEAM),
    ]

def _log(logs, message):
    timestamp = time.strftime("%H:%M:%S")
    line = f"[{timestamp}] {message}"
    logs.append(line)
    print(line)
    return "\n".join(logs)

def _busy(log_text, output_path=None):
    return output_path, log_text

def _ready(log_text, output_path=None):
    return output_path, log_text

def _command_env():
    env = os.environ.copy()
    env_bin = os.path.dirname(sys.executable)
    env["PATH"] = env_bin + os.pathsep + env.get("PATH", "")
    return env

def _mfa_command():
    env_mfa = os.path.join(os.path.dirname(sys.executable), "mfa")
    if os.path.exists(env_mfa):
        return env_mfa
    return shutil.which("mfa") or "mfa"

def _mfa_align_command(
    corpus_dir,
    dictionary_path,
    model_path,
    output_dir,
    temp_dir=None,
    beam=40,
    retry_beam=100,
    num_jobs=None,
):
    cmd = [
        _mfa_command(),
        "align",
        corpus_dir,
        dictionary_path,
        model_path,
        output_dir,
        "--clean",
        "--single_speaker",
        "--beam",
        str(beam),
        "--retry_beam",
        str(retry_beam),
    ]
    if num_jobs is not None:
        cmd.extend(["--num_jobs", str(int(num_jobs))])
    if temp_dir:
        cmd.extend(["--temporary_directory", temp_dir])
    return cmd

def _stream_command(cmd, logs, step_name):
    _log(logs, f"{step_name}: {' '.join(cmd)}")
    process = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=0,
        env=_command_env(),
    )
    output_queue = queue.Queue()

    def reader():
        try:
            while True:
                chunk = process.stdout.read(1)
                if chunk == "":
                    break
                output_queue.put(chunk)
        finally:
            if process.stdout:
                process.stdout.close()

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()

    buffer = ""
    changed = False
    last_flush = time.monotonic()
    while process.poll() is None or not output_queue.empty():
        try:
            chunk = output_queue.get(timeout=0.2)
        except queue.Empty:
            chunk = None

        if chunk is not None:
            if chunk in ("\n", "\r"):
                line = buffer.strip()
                if line:
                    _log(logs, line)
                    changed = True
                buffer = ""
            else:
                buffer += chunk

        now = time.monotonic()
        if changed or (now - last_flush >= 2.0):
            changed = False
            last_flush = now
            yield "\n".join(logs)

    thread.join(timeout=1)
    if buffer.strip():
        _log(logs, buffer.strip())
        yield "\n".join(logs)

    return_code = process.wait()
    if return_code != 0:
        raise RuntimeError(f"{step_name}失败，退出码 {return_code}")

def _has_no_alignments_error(logs, start_index):
    """Return whether MFA reported that no utterance could be aligned."""
    attempt_log = "\n".join(logs[start_index:]).lower()
    return (
        "noalignmentserror" in attempt_log
        or "there were no successful alignments" in attempt_log
    )

def _has_temporary_file_collision(logs, start_index):
    """Return whether MFA failed on a stale alignment symlink/file."""
    attempt_log = "\n".join(logs[start_index:]).lower()
    return bool(
        "fileexistserror" in attempt_log
        or "samefileerror" in attempt_log
        or "ali_first_pass.merged" in attempt_log
    )

_PORTUGUESE_TRANSLITERATION = str.maketrans({
    "ā": "a",
    "ē": "e",
    "ī": "i",
    "ō": "o",
    "ö": "o",
    "ū": "u",
    "ü": "u",
    "ṃ": "m",
    "ṁ": "m",
    "ṅ": "n",
    # IAST palatal nasal: use Portuguese "nh", which maps to MFA phone /ɲ/.
    "ñ": "nh",
    "ṇ": "n",
    "ṛ": "r",
    "ś": "s",
    "ṣ": "s",
    "ṭ": "t",
    "ḍ": "d",
    "ḥ": "h",
})

_SIMPLE_CHAR_PHONES = {
    "a": ["a"],
    "á": ["a"],
    "à": ["a"],
    "â": ["ɐ"],
    "ã": ["ɐ̃"],
    "b": ["b"],
    "d": ["d"],
    "e": ["e"],
    "é": ["ɛ"],
    "ê": ["e"],
    "f": ["f"],
    "h": [],
    "i": ["i"],
    "í": ["i"],
    "j": ["ʒ"],
    "k": ["k"],
    "l": ["l"],
    "m": ["m"],
    "n": ["n"],
    "o": ["o"],
    "ó": ["ɔ"],
    "ô": ["o"],
    "õ": ["õ"],
    "p": ["p"],
    "q": ["k"],
    "r": ["ɾ"],
    "s": ["s"],
    "t": ["t"],
    "u": ["u"],
    "ú": ["u"],
    "v": ["v"],
    "w": ["w"],
    "x": ["ʃ"],
    "y": ["i"],
    "z": ["z"],
}

# c/g/ç are resolved contextually in _oov_word_to_pronunciation rather than
# through _SIMPLE_CHAR_PHONES, but they are still valid normalized spelling.
_SUPPORTED_SPELLING_CHARS = frozenset(_SIMPLE_CHAR_PHONES) | {"c", "g", "ç"}

def _is_one_of(value, choices):
    return bool(value) and value in choices

def _is_vowel(ch):
    return bool(ch) and ch in "aáàâãeéêiíoóôõuú"

def _normalize_oov_spelling(word):
    """Normalize Latin-script OOVs without invoking a trained G2P model."""
    translated = word.lower().translate(_PORTUGUESE_TRANSLITERATION)
    normalized = []
    for ch in translated:
        if ch in _SUPPORTED_SPELLING_CHARS:
            normalized.append(ch)
            continue
        if not ch.isalpha():
            continue

        # Deterministic fallback for unlisted Latin diacritics.  Preserve the
        # Portuguese letters handled above, while reducing e.g. ğ/č/ž to g/c/z.
        decomposed = unicodedata.normalize("NFKD", ch)
        base_letters = [
            item.lower()
            for item in decomposed
            if item.isalpha() and not unicodedata.combining(item)
        ]
        if not base_letters or any(item not in _SUPPORTED_SPELLING_CHARS for item in base_letters):
            return None
        normalized.extend(base_letters)
    return "".join(normalized)

def _nasal_vowel_phone(ch):
    if ch in "aáàâã":
        return "ɐ̃"
    if ch in "eéê":
        return "ẽ"
    if ch in "ií":
        return "ĩ"
    if ch in "oóôõ":
        return "õ"
    if ch in "uú":
        return "ũ"
    return None

def _oov_word_to_pronunciation(word):
    """Approximate Portuguese spelling using phones supported by Portuguese MFA."""
    normalized = _normalize_oov_spelling(word)
    if not normalized:
        return None
    phones = []
    i = 0

    while i < len(normalized):
        ch = normalized[i]
        nxt = normalized[i + 1] if i + 1 < len(normalized) else ""
        nxt2 = normalized[i + 2] if i + 2 < len(normalized) else ""

        if normalized.startswith("ão", i):
            phones.extend(["ɐ̃", "w̃"])
            i += 2
            continue

        if normalized.startswith("ãe", i):
            phones.extend(["ɐ̃", "j̃"])
            i += 2
            continue

        if normalized.startswith("õe", i):
            phones.extend(["õ", "j̃"])
            i += 2
            continue

        if normalized.startswith("ch", i):
            phones.append("ʃ")
            i += 2
            continue

        if normalized.startswith("lh", i):
            phones.append("ʎ")
            i += 2
            continue

        if normalized.startswith("nh", i):
            phones.append("ɲ")
            i += 2
            continue

        if normalized.startswith("rr", i):
            phones.append("ʁ")
            i += 2
            continue

        if normalized.startswith("ss", i):
            phones.append("s")
            i += 2
            continue

        if ch == "q" and nxt == "u":
            phones.append("k")
            i += 2 if _is_one_of(nxt2, "eéêií") else 1
            continue

        if ch == "g":
            if nxt == "u" and _is_one_of(nxt2, "eéêií"):
                phones.append("ɡ")
                i += 2
            elif _is_one_of(nxt, "eéêií"):
                phones.append("ʒ")
                i += 1
            else:
                phones.append("ɡ")
                i += 1
            continue

        if ch == "c":
            phones.append("s" if _is_one_of(nxt, "eéêií") else "k")
            i += 1
            continue

        if ch == "ç":
            phones.append("s")
            i += 1
            continue

        if ch == "r":
            prev = normalized[i - 1] if i > 0 else ""
            phones.append("ʁ" if i == 0 or prev in "lns" else "ɾ")
            i += 1
            continue

        if ch in "ií" and _is_vowel(nxt):
            phones.append("j")
            i += 1
            continue

        if ch in "uú" and _is_vowel(nxt):
            phones.append("w")
            i += 1
            continue

        nasal_phone = _nasal_vowel_phone(ch)
        if (
            nasal_phone
            and nxt
            and nxt in "mn"
            and not (nxt == "n" and nxt2 == "h")
            and (not nxt2 or not _is_vowel(nxt2))
        ):
            phones.append(nasal_phone)
            i += 2
            continue

        if ch == "s":
            prev = normalized[i - 1] if i > 0 else ""
            phones.append("z" if _is_vowel(prev) and _is_vowel(nxt) else "s")
            i += 1
            continue

        if ch == "e" and i == len(normalized) - 1:
            phones.append("i")
            i += 1
            continue

        if ch == "o" and i == len(normalized) - 1:
            phones.append("u")
            i += 1
            continue

        mapped = _SIMPLE_CHAR_PHONES.get(ch)
        if mapped is None:
            return None
        phones.extend(mapped)
        i += 1

    return " ".join(phones) if phones else None

def _generate_direct_oov_dictionary(oov_counts, output_path, logs):
    skipped = []
    with open(output_path, "w", encoding="utf-8") as f:
        for word in sorted(oov_counts.keys()):
            pronunciation = _oov_word_to_pronunciation(word)
            if not pronunciation:
                skipped.append(word)
                continue
            f.write(f"{word}\t{pronunciation}\n")
    if skipped:
        _log(logs, f"以下缺词无法自动按拼写补词，请手动补充: {', '.join(skipped[:20])}")
    return len(oov_counts) - len(skipped), skipped

def _append_dictionary_entries(source_path, target_path):
    existing_words = set()
    if os.path.exists(target_path):
        with open(target_path, "r", encoding="utf-8") as f:
            for line in f:
                stripped = line.strip()
                if not stripped or stripped.startswith("#") or stripped.startswith(";"):
                    continue
                existing_words.add(stripped.split(maxsplit=1)[0].lower())

    added = 0
    os.makedirs(os.path.dirname(target_path), exist_ok=True)
    with open(source_path, "r", encoding="utf-8") as f_in, open(target_path, "a", encoding="utf-8") as f_out:
        for line in f_in:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or stripped.startswith(";"):
                continue
            parts = stripped.split()
            if len(parts) < 2:
                continue
            word = parts[0].lower()
            if word in existing_words:
                continue
            f_out.write(stripped + "\n")
            existing_words.add(word)
            added += 1
    return added

def align_subtitles(
    video_file,
    srt_file,
    progress=lambda *a, **kw: None,
):
    """输出 MFA 声学时间，显示留白由精剪处理。"""
    start_time = time.time()
    logs = []

    # 模型路径（相对于脚本）
    base_dir = os.environ["ALIGNMENT_MFA_RESOURCES"]
    dictionary_path = os.path.join(base_dir, "portuguese_mfa.dict")
    model_path = os.path.join(base_dir, "portuguese_mfa.zip")
    custom_dictionary_path = os.path.join(os.getcwd(), "custom.dict")
    # 验证
    if not video_file or not srt_file:
        yield _ready(_log(logs, "请上传视频和字幕文件"))
        return

    if not os.path.exists(dictionary_path):
        yield _ready(_log(logs, f"找不到字典文件: {dictionary_path}"))
        return
    if not os.path.exists(model_path):
        yield _ready(_log(logs, f"找不到模型文件: {model_path}"))
        return

    temp_dir = tempfile.mkdtemp(dir=os.getcwd(), prefix="mfa_portuguese_")
    corpus_dir = os.path.join(temp_dir, "corpus")
    output_dir = os.path.join(temp_dir, "output")
    audio_path = os.path.join(temp_dir, "audio.wav")

    try:
        progress(0.1, desc="解析字幕...")
        yield _busy(_log(logs, "解析字幕..."))
        blocks = parse_bilingual_srt(srt_file.name)
        if not blocks:
            yield _ready(_log(logs, "字幕文件解析失败，请检查格式"))
            return
        yield _busy(_log(logs, f"解析到 {len(blocks)} 个字幕块"))

        filename = os.path.splitext(os.path.basename(video_file))[0]
        output_srt_path = os.path.join(temp_dir, f"{filename}_aligned.srt")
        progress(0.15, desc="提取音频...")
        yield _busy(_log(logs, "提取音频并运行全新 MFA 对齐..."))
        extract_audio(video_file, audio_path)
        compacted_audio_path = os.path.join(temp_dir, "audio_compacted.wav")
        compaction = compact_internal_long_silences(
            audio_path,
            compacted_audio_path,
        )
        if compaction['count']:
            audio_path = compacted_audio_path
            yield _busy(_log(
                logs,
                f"检测到 {compaction['count']} 段超过 10s 的内部编辑静音，"
                f"已自动压缩 {compaction['removed_duration']:.1f}s；"
                "对齐完成后会恢复原视频时间轴；尾部静音仍单独忽略。",
            ))

        progress(0.23, desc="检查缺词...")
        yield _busy(_log(logs, "检查缺词..."))
        dictionary_paths = [dictionary_path]
        if os.path.exists(custom_dictionary_path):
            dictionary_paths.append(custom_dictionary_path)
            yield _busy(_log(logs, f"加载自定义词典: {custom_dictionary_path}"))
        dictionary_words = load_dictionary_words(dictionary_paths)
        oov_counts, total_tokens = compute_oov_counts(blocks, dictionary_words)

        dictionary_to_use = dictionary_path
        if oov_counts:
            sample = ", ".join(sorted(oov_counts.keys())[:20])
            yield _busy(_log(logs, f"检测到缺词 {len(oov_counts)} 个 / {total_tokens} tokens: {sample}"))
            progress(0.24, desc="直接补词...")
            yield _busy(_log(logs, "按拼写规则直接补充缺词到 custom.dict（纯规则，无需训练）..."))
            generated_dictionary_path = os.path.join(temp_dir, "generated_oov.dict")
            generated_count, skipped = _generate_direct_oov_dictionary(oov_counts, generated_dictionary_path, logs)
            if skipped:
                yield _ready(_log(logs, "存在无法自动补充的缺词，请在 portuguese/custom.dict 中手动补充后重试。"))
                return
            added = _append_dictionary_entries(generated_dictionary_path, custom_dictionary_path)
            yield _busy(_log(logs, f"已写入 portuguese/custom.dict: 生成 {generated_count} 条，新增 {added} 条发音"))

            dictionary_paths = [dictionary_path, custom_dictionary_path]
            dictionary_words = load_dictionary_words(dictionary_paths)
            oov_counts, total_tokens = compute_oov_counts(blocks, dictionary_words)
            if oov_counts:
                sample = ", ".join(sorted(oov_counts.keys())[:20])
                yield _ready(_log(logs, f"自动补词后仍有缺词 {len(oov_counts)} 个: {sample}"))
                return
            yield _busy(_log(logs, "缺词已补齐"))

        if os.path.exists(custom_dictionary_path):
            merged_dictionary_path = os.path.join(temp_dir, "merged.dict")
            merge_dictionary_files(dictionary_path, custom_dictionary_path, merged_dictionary_path)
            dictionary_to_use = merged_dictionary_path
            yield _busy(_log(logs, "已合并官方字典与 custom.dict"))

        progress(0.25, desc="准备语料...")
        yield _busy(_log(logs, "准备 MFA 语料..."))
        corpus_dir, corpus_segments = create_silence_aware_mfa_corpus(
            corpus_dir,
            audio_path,
            blocks,
            dictionary_to_use,
        )
        segmentation_strategy = corpus_segments[0].get("strategy", "timestamp")
        if segmentation_strategy == "text_weight":
            ignored_trailing = corpus_segments[0].get(
                "ignored_trailing_silence",
                0.0,
            )
            uniform_note = (
                "检测到全部字幕使用相同占位时间戳，已忽略原时间轴；"
                if corpus_segments[0].get("timestamp_prior_ignored")
                else ""
            )
            yield _busy(_log(
                logs,
                f"{uniform_note}已按正文权重切分为 {len(corpus_segments)} 段，"
                f"每段保留 {corpus_segments[0]['silence_padding']:.0f}s 搜索上下文，"
                f"并使用前后各 {corpus_segments[0].get('text_context_blocks', 0)} 条文本锚点，"
                f"已忽略尾部 {ignored_trailing:.1f}s 无声区",
            ))
        elif segmentation_strategy == "silence":
            trailing_note = ""
            ignored_trailing = corpus_segments[0].get(
                "ignored_trailing_silence",
                0.0,
            )
            if ignored_trailing >= 1.0:
                trailing_note = f"，已忽略尾部 {ignored_trailing:.1f}s 无声区"
            anchored_subsegments = sum(
                1
                for segment in corpus_segments
                if segment.get('text_context_blocks', 0)
            )
            anchor_note = (
                f"，{anchored_subsegments} 个人工子切片已加入前后文本锚点"
                if anchored_subsegments
                else ""
            )
            yield _busy(_log(
                logs,
                f"检测到 {corpus_segments[0]['silence_count']} 段静音"
                f"（阈值 {corpus_segments[0]['silence_duration_threshold']:.2f}s），"
                f"已按真实语音区切分为 {len(corpus_segments)} 段，"
                f"边界保留 {corpus_segments[0]['silence_padding']:.2f}s 上下文"
                f"{anchor_note}"
                f"{trailing_note}",
            ))
        else:
            trailing_note = ""
            ignored_trailing = corpus_segments[0].get(
                "ignored_trailing_silence",
                0.0,
            )
            if ignored_trailing >= 1.0:
                trailing_note = f"，已忽略尾部 {ignored_trailing:.1f}s 无声区"
            yield _busy(_log(
                logs,
                f"未检测到足够长静音，按字幕时间切分为 "
                f"{len(corpus_segments)} 个短语料段{trailing_note}",
            ))
        timeline_scale = corpus_segments[0].get("timeline_scale", 1.0)
        if segmentation_strategy != "silence" and timeline_scale < 0.999:
            yield _busy(_log(
                logs,
                "字幕时间轴长于音频，切分位置已自动缩放为 "
                f"{timeline_scale:.4f} 倍",
            ))

        progress(0.3, desc="MFA 对齐中（可能需要几分钟）...")
        yield _busy(_log(logs, "运行 MFA 对齐..."))
        alignment_attempts = _alignment_attempts_for_timeline(
            timeline_scale,
            segmentation_strategy,
        )
        if alignment_attempts == [
            (WIDE_ALIGNMENT_BEAM, WIDE_ALIGNMENT_RETRY_BEAM),
        ]:
            search_reason = (
                "当前分段策略"
                if segmentation_strategy in {"text_weight", "silence"}
                else "有效语音时间轴缩放较大"
            )
            yield _busy(_log(
                logs,
                f"{search_reason}，直接使用宽搜索 "
                f"（beam={WIDE_ALIGNMENT_BEAM}, "
                f"retry_beam={WIDE_ALIGNMENT_RETRY_BEAM}）",
            ))
        for attempt_number, (beam, retry_beam) in enumerate(
            alignment_attempts,
            start=1,
        ):
            attempt_log_start = len(logs)
            align_cmd = _mfa_align_command(
                corpus_dir,
                dictionary_to_use,
                model_path,
                output_dir,
                temp_dir=os.path.join(
                    temp_dir,
                    f"mfa_temp_{attempt_number}",
                ),
                beam=beam,
                retry_beam=retry_beam,
                num_jobs=4,
            )
            try:
                for log_text in _stream_command(
                    align_cmd,
                    logs,
                    f"MFA 对齐（第 {attempt_number} 次）",
                ):
                    yield _busy(log_text)
            except RuntimeError:
                can_retry = (
                    attempt_number < len(alignment_attempts)
                    and (
                        _has_no_alignments_error(logs, attempt_log_start)
                        or _has_temporary_file_collision(
                            logs,
                            attempt_log_start,
                        )
                    )
                )
                if not can_retry:
                    _, partial_count = collect_chunked_textgrid_words(
                        output_dir,
                        corpus_segments,
                    )
                    if partial_count:
                        yield _busy(_log(
                            logs,
                            f"MFA 命令未完整成功，但已保留 "
                            f"{partial_count}/{len(corpus_segments)} 个 TextGrid，"
                            "转入局部恢复...",
                        ))
                        break
                    raise
                progress(0.45, desc="扩大 MFA 搜索范围后重试...")
                yield _busy(_log(
                    logs,
                    "首次对齐未完成，已切换到新的独立临时目录并扩大搜索范围 "
                    "后重试 "
                    f"（beam={WIDE_ALIGNMENT_BEAM}, "
                    f"retry_beam={WIDE_ALIGNMENT_RETRY_BEAM}）...",
                ))
                continue

            _, aligned_segment_count = collect_chunked_textgrid_words(
                output_dir,
                corpus_segments,
            )
            if aligned_segment_count == len(corpus_segments):
                break
            yield _busy(_log(
                logs,
                "当前对齐生成 "
                f"{aligned_segment_count}/{len(corpus_segments)} 个 TextGrid，"
                "将保留成功结果并仅恢复失败片段...",
            ))
            break

        words, aligned_segment_count = collect_chunked_textgrid_words(
            output_dir,
            corpus_segments,
        )
        for recovery_number, (padding, beam, retry_beam) in enumerate(
            LOCAL_RECOVERY_ATTEMPTS,
            start=1,
        ):
            if aligned_segment_count == len(corpus_segments):
                break
            missing_names = missing_textgrid_segment_names(
                output_dir,
                corpus_segments,
            )
            if not missing_names:
                break

            progress(0.72, desc="局部恢复失败片段...")
            sample_names = ", ".join(missing_names[:8])
            yield _busy(_log(
                logs,
                f"检测到 {len(missing_names)} 个未对齐片段: {sample_names}"
                f"；局部恢复第 {recovery_number} 次，"
                f"扩展前后各 {padding:.0f}s 音频上下文 "
                f"（beam={beam}, retry_beam={retry_beam}）...",
            ))

            recovery_root = os.path.join(
                temp_dir,
                f"recovery_{recovery_number}",
            )
            recovery_corpus = os.path.join(recovery_root, "corpus")
            recovery_output = os.path.join(recovery_root, "output")
            recovery_segments = create_retry_mfa_corpus(
                recovery_corpus,
                audio_path,
                corpus_dir,
                corpus_segments,
                missing_names,
                padding=padding,
            )
            recovery_cmd = _mfa_align_command(
                recovery_corpus,
                dictionary_to_use,
                model_path,
                recovery_output,
                temp_dir=os.path.join(recovery_root, "mfa_temp"),
                beam=beam,
                retry_beam=retry_beam,
                num_jobs=min(4, len(recovery_segments)),
            )
            try:
                for log_text in _stream_command(
                    recovery_cmd,
                    logs,
                    f"MFA 局部恢复（第 {recovery_number} 次）",
                ):
                    yield _busy(log_text)
            except RuntimeError:
                yield _busy(_log(
                    logs,
                    "本轮局部恢复命令未完整成功，"
                    "将保留已生成的 TextGrid 并继续尝试...",
                ))

            installed_names = install_recovered_textgrids(
                recovery_output,
                output_dir,
                missing_names,
            )
            recovered_metadata = {
                segment['filename']: segment
                for segment in recovery_segments
                if segment['filename'] in installed_names
            }
            for index, segment in enumerate(corpus_segments):
                replacement = recovered_metadata.get(segment['filename'])
                if replacement is not None:
                    corpus_segments[index] = replacement

            words, aligned_segment_count = collect_chunked_textgrid_words(
                output_dir,
                corpus_segments,
            )
            yield _busy(_log(
                logs,
                f"局部恢复本轮补回 {len(installed_names)} 段，"
                f"当前 {aligned_segment_count}/{len(corpus_segments)} 段已对齐",
            ))

        # A TextGrid can exist but still be unusable when its first word is
        # pinned to time zero: the correct speech may lie just before the WAV
        # cut.  Retry only toward the left, and install the result only after
        # the first word has moved away from that artificial boundary.
        edge_names = left_edge_constrained_segment_names(
            output_dir,
            corpus_segments,
        )
        segment_metadata = {
            segment['filename']: segment
            for segment in corpus_segments
        }
        edge_names = [
            name
            for name in edge_names
            if not segment_metadata[name].get('recovery_padding_before')
        ]
        preliminary_blocks = merge_alignment_to_blocks(
            words,
            blocks,
            timeline_scale=timeline_scale,
        )
        edge_names = select_left_edge_recovery_names(
            edge_names,
            corpus_segments,
            preliminary_blocks,
        )
        if edge_names:
            progress(0.78, desc="恢复切片左边界字幕...")
            yield _busy(_log(
                logs,
                f"检测到 {len(edge_names)} 个片段首词贴近切片左边界: "
                f"{', '.join(edge_names[:8])}；仅向前扩展 "
                f"{LEFT_EDGE_RECOVERY_PADDING:.0f}s 后重新对齐...",
            ))
            edge_root = os.path.join(temp_dir, "left_edge_recovery")
            edge_corpus = os.path.join(edge_root, "corpus")
            edge_output = os.path.join(edge_root, "output")
            edge_segments = create_retry_mfa_corpus(
                edge_corpus,
                audio_path,
                corpus_dir,
                corpus_segments,
                edge_names,
                padding_before=LEFT_EDGE_RECOVERY_PADDING,
                padding_after=0.0,
            )
            edge_cmd = _mfa_align_command(
                edge_corpus,
                dictionary_to_use,
                model_path,
                edge_output,
                temp_dir=os.path.join(edge_root, "mfa_temp"),
                beam=WIDE_ALIGNMENT_BEAM,
                retry_beam=WIDE_ALIGNMENT_RETRY_BEAM,
                num_jobs=min(4, len(edge_segments)),
            )
            try:
                for log_text in _stream_command(
                    edge_cmd,
                    logs,
                    "MFA 左边界恢复",
                ):
                    yield _busy(log_text)
            except RuntimeError:
                yield _busy(_log(
                    logs,
                    "左边界恢复命令未完整成功，将保留原 TextGrid。",
                ))

            exported_edge_names = textgrid_segment_names(edge_output)
            still_constrained = set(left_edge_constrained_segment_names(
                edge_output,
                edge_segments,
            ))
            accepted_edge_names = (
                set(edge_names)
                & exported_edge_names
                - still_constrained
            )
            installed_edge_names = install_recovered_textgrids(
                edge_output,
                output_dir,
                accepted_edge_names,
            )
            accepted_metadata = {
                segment['filename']: segment
                for segment in edge_segments
                if segment['filename'] in installed_edge_names
            }
            for index, segment in enumerate(corpus_segments):
                replacement = accepted_metadata.get(segment['filename'])
                if replacement is not None:
                    corpus_segments[index] = replacement
            words, aligned_segment_count = collect_chunked_textgrid_words(
                output_dir,
                corpus_segments,
            )
            yield _busy(_log(
                logs,
                f"左边界恢复采用 {len(installed_edge_names)}/{len(edge_names)} 段；"
                "仍贴边的结果已丢弃并保留原对齐。",
            ))

        progress(0.8, desc="合并结果...")
        yield _busy(_log(logs, "合并 TextGrid 到原始字幕..."))
        if aligned_segment_count != len(corpus_segments):
            yield _ready(_log(
                logs,
                "MFA 对齐不完整：仅生成 "
                f"{aligned_segment_count}/{len(corpus_segments)} 个 TextGrid",
            ))
            return
        yield _busy(_log(
            logs,
            f"已合并 {aligned_segment_count}/{len(corpus_segments)} 个 TextGrid",
        ))
        new_blocks = merge_alignment_to_blocks(
            words,
            blocks,
            timeline_scale=timeline_scale,
        )
        if segmentation_strategy != "silence" and timeline_scale < 0.999:
            new_blocks = stabilize_timestamp_alignment(
                new_blocks,
                blocks,
                timeline_scale,
                audio_end=max(
                    segment.get('core_end', segment['end'])
                    for segment in corpus_segments
                ),
            )
        if compaction['count']:
            new_blocks = restore_compacted_timeline(new_blocks, compaction)
            yield _busy(_log(
                logs,
                f"已将压缩时间轴恢复到原视频，补回 "
                f"{compaction['removed_duration']:.1f}s 内部静音",
            ))



        quality = summarize_alignment_quality(new_blocks)
        yield _busy(_log(
            logs,
            "对齐质量："
            f"声学完整匹配 {quality['direct_count']}/{quality['total_count']} 条，"
            f"估算或插值 {quality['estimated_count']} 条，"
            f"低置信度匹配 {quality['low_confidence_count']} 条，"
            f"异常时长拒绝 {quality['rejected_count']} 条",
        ))
        if quality['review_indices']:
            sample = ", ".join(
                str(index)
                for index in quality['review_indices'][:30]
            )
            suffix = "..." if len(quality['review_indices']) > 30 else ""
            yield _busy(_log(
                logs,
                f"建议复查字幕序号: {sample}{suffix}",
            ))

        # 输出文件
        write_srt(new_blocks, output_srt_path)

        progress(1.0, desc="完成!")
        elapsed = time.time() - start_time
        print(f"INFO     Done! Everything took {elapsed:.3f} seconds")
        print(f"对齐完成！总耗时 {elapsed:.1f}s")
        yield _ready(_log(logs, f"完成，总耗时 {elapsed:.1f}s，输出: {output_srt_path}"), output_srt_path)

    except Exception as e:
        error_msg = str(e)
        lines = [l.strip() for l in error_msg.split('\n') if l.strip()]
        if len(lines) > 1:
            error_lines = [l for l in lines if "error" in l.lower() or "exception" in l.lower()]
            error_msg = error_lines[-1] if error_lines else lines[-1]
        print(f"错误: {error_msg}")
        yield _ready(_log(logs, f"错误: {error_msg}"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--media", required=True)
    parser.add_argument("--srt", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--model-dir", required=True)
    args = parser.parse_args()
    os.environ["ALIGNMENT_MFA_RESOURCES"] = os.path.abspath(args.model_dir)
    source, target = map(os.path.abspath, (args.media, args.srt))
    destination = os.path.abspath(args.output)
    with tempfile.TemporaryDirectory() as scratch:
        original = os.getcwd()
        try:
            os.chdir(scratch)
            for result, log in align_subtitles(source, target):
                if result:
                    with open(result, "rb") as src, open(destination, "xb") as dst:
                        shutil.copyfileobj(src, dst)
                    break
            else:
                sys.exit("MFA 未生成字幕，请检查词典和上面的诊断")
        finally:
            os.chdir(original)
