import argparse
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from utils import (
    extract_audio,
    parse_bilingual_srt,
    create_mfa_corpus,
    parse_textgrid_words,
    merge_alignment_to_blocks,
    fill_subtitle_gaps,
    write_srt,
    load_dictionary_words,
    compute_oov_counts,
    merge_dictionary_files,
)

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

class MFACommandError(RuntimeError):
    def __init__(self, step_name, return_code, output):
        super().__init__(f"{step_name}失败，退出码 {return_code}")
        self.output = output

    @property
    def no_alignments(self):
        return (
            "NoAlignmentsError" in self.output
            or "There were no successful alignments" in self.output
        )


def _stream_command(cmd, logs, step_name, *, mfa_root=None):
    _log(logs, f"{step_name}: {' '.join(cmd)}")
    env = _command_env()
    env["PYTHONIOENCODING"] = "utf-8"
    if mfa_root is not None:
        env["MFA_ROOT_DIR"] = os.fspath(mfa_root)
    process = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=0,
        env=env,
    )
    output_queue = queue.Queue()
    reader_finished = threading.Event()
    reader_errors = []

    def reader():
        try:
            while True:
                chunk = process.stdout.read(1)
                if chunk == "":
                    break
                output_queue.put(chunk)
        except Exception as error:
            reader_errors.append(error)
        finally:
            if process.stdout:
                process.stdout.close()
            reader_finished.set()

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()

    buffer = ""
    command_lines = []
    changed = False
    last_flush = time.monotonic()
    while (
        process.poll() is None
        or not reader_finished.is_set()
        or not output_queue.empty()
    ):
        try:
            chunk = output_queue.get(timeout=0.2)
        except queue.Empty:
            chunk = None

        if chunk is not None:
            if chunk in ("\n", "\r"):
                line = buffer.strip()
                if line:
                    command_lines.append(line)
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
        command_lines.append(buffer.strip())
        _log(logs, buffer.strip())
        yield "\n".join(logs)

    return_code = process.wait()
    if reader_errors:
        raise RuntimeError(f"{step_name}日志读取失败: {reader_errors[0]}")
    if return_code != 0:
        raise MFACommandError(step_name, return_code, "\n".join(command_lines))

_SPANISH_ACCENT_TRANSLATION = str.maketrans({
    "à": "a",
    "á": "a",
    "ā": "a",
    "è": "e",
    "é": "e",
    "ē": "e",
    "ì": "i",
    "í": "i",
    "ī": "i",
    "ò": "o",
    "ó": "o",
    "ō": "o",
    "ö": "o",
    "ù": "u",
    "ú": "u",
    "ū": "u",
    "ç": "c",
    "ṃ": "m",
    "ṁ": "m",
    "ṅ": "n",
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
    "b": ["b"],
    "d": ["d̪"],
    "e": ["e"],
    "f": ["f"],
    "h": [],
    "i": ["i"],
    "j": ["x"],
    "k": ["k"],
    "l": ["l"],
    "m": ["m"],
    "n": ["n"],
    "o": ["o"],
    "p": ["p"],
    "q": ["k"],
    "r": ["r"],
    "s": ["s"],
    "t": ["t̪"],
    "u": ["u"],
    "ü": ["u"],
    "v": ["b"],
    "w": ["w"],
    "x": ["k", "s"],
    "z": ["s"],
}

def _is_one_of(value, choices):
    return bool(value) and value in choices

def _is_vowel(ch):
    return ch in "aeiouü"

def _hard_k_phone(next_vowel):
    return "c" if next_vowel in "ei" else "k"

def _oov_word_to_pronunciation(word):
    """Approximate Spanish spelling as MFA Spanish phones without training G2P."""
    normalized = word.lower().translate(_SPANISH_ACCENT_TRANSLATION)
    normalized = "".join(ch for ch in normalized if ch.isalpha())
    if not normalized:
        return None
    phones = []
    i = 0

    while i < len(normalized):
        ch = normalized[i]
        nxt = normalized[i + 1] if i + 1 < len(normalized) else ""
        nxt2 = normalized[i + 2] if i + 2 < len(normalized) else ""
        nxt3 = normalized[i + 3] if i + 3 < len(normalized) else ""

        if ch.isdigit():
            i += 1
            continue

        if normalized.startswith("ch", i):
            phones.append("tʃ")
            i += 2
            continue

        if normalized.startswith("ll", i):
            phones.append("ʝ")
            i += 2
            continue

        if normalized.startswith("rr", i):
            phones.append("r")
            i += 2
            continue

        if ch == "q" and nxt == "u":
            phones.append(_hard_k_phone(nxt2))
            i += 2
            continue

        if ch == "ñ":
            phones.append("ɲ")
            i += 1
            continue

        if ch == "c":
            phones.append("s" if _is_one_of(nxt, "ei") else _hard_k_phone(nxt))
            i += 1
            continue

        if ch == "g":
            if nxt == "u" and _is_one_of(nxt2, "ei"):
                phones.append("ɟ" if nxt2 in "ei" else "ɡ")
                i += 2
            elif nxt == "ü" and _is_one_of(nxt2, "ei"):
                phones.extend(["ɟ", "w"])
                i += 2
            elif _is_one_of(nxt, "ei"):
                phones.append("x")
                i += 1
            else:
                phones.append("ɡ")
                i += 1
            continue

        if ch == "r":
            prev = normalized[i - 1] if i > 0 else ""
            phones.append("r" if i == 0 or prev in "lns" else "ɾ")
            i += 1
            continue

        if ch == "i" and _is_vowel(nxt):
            phones.append("j")
            i += 1
            continue

        if ch == "u" and _is_vowel(nxt) and i > 0 and normalized[i - 1] not in "qg":
            phones.append("w")
            i += 1
            continue

        if ch == "y":
            phones.append("i" if i == len(normalized) - 1 else "ʝ")
            i += 1
            continue

        if ch == "n" and _is_one_of(nxt, "kgq"):
            phones.append("ŋ")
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

def align_subtitles(video_file, srt_file, progress=lambda *a, **kw: None):
    """输出 MFA 声学时间，显示留白由精剪处理。"""
    start_time = time.time()
    logs = []

    # 模型路径（相对于脚本）
    base_dir = os.environ["ALIGNMENT_MFA_RESOURCES"]
    dictionary_path = os.path.join(base_dir, "spanish_mfa.dict")
    model_path = os.path.join(base_dir, "spanish_mfa.zip")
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

    temp_dir = tempfile.mkdtemp(dir=os.getcwd(), prefix="mfa_spanish_")
    corpus_dir = os.path.join(temp_dir, "corpus")
    output_dir = os.path.join(temp_dir, "output")
    audio_path = os.path.join(temp_dir, "audio.wav")

    try:
        progress(0.1, desc="提取音频...")
        yield _busy(_log(logs, "提取音频..."))
        extract_audio(video_file, audio_path)

        progress(0.2, desc="解析字幕...")
        yield _busy(_log(logs, "解析字幕..."))
        blocks = parse_bilingual_srt(srt_file.name)
        if not blocks:
            yield _ready(_log(logs, "字幕文件解析失败，请检查格式"))
            return
        yield _busy(_log(logs, f"解析到 {len(blocks)} 个字幕块"))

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
            yield _busy(_log(logs, "按拼写规则直接补充缺词到 custom.dict..."))
            generated_dictionary_path = os.path.join(temp_dir, "generated_oov.dict")
            generated_count, skipped = _generate_direct_oov_dictionary(oov_counts, generated_dictionary_path, logs)
            if skipped:
                yield _ready(_log(logs, "存在无法自动补充的缺词，请在 spanish/custom.dict 中手动补充后重试。"))
                return
            added = _append_dictionary_entries(generated_dictionary_path, custom_dictionary_path)
            yield _busy(_log(logs, f"已写入 spanish/custom.dict: 生成 {generated_count} 条，新增 {added} 条发音"))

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
        corpus_dir, audio_name = create_mfa_corpus(corpus_dir, audio_path, blocks)

        progress(0.3, desc="MFA 对齐中（可能需要几分钟）...")
        yield _busy(_log(logs, "运行 MFA 对齐..."))
        used_retry = False
        for attempt, (beam, retry_beam) in enumerate(((40, 100), (400, 1600))):
            attempt_output = os.path.join(
                temp_dir, "output_retry_wide" if attempt else "output"
            )
            attempt_temp = os.path.join(
                temp_dir, "mfa_temp_retry_wide" if attempt else "mfa_temp"
            )
            align_cmd = _mfa_align_command(
                corpus_dir,
                dictionary_to_use,
                model_path,
                attempt_output,
                temp_dir=attempt_temp,
                beam=beam,
                retry_beam=retry_beam,
                num_jobs=4,
            )
            try:
                for log_text in _stream_command(
                    align_cmd, logs, "MFA 对齐", mfa_root=attempt_temp
                ):
                    yield _busy(log_text)
            except MFACommandError as error:
                if attempt == 0 and error.no_alignments:
                    used_retry = True
                    yield _busy(_log(
                        logs,
                        "首轮未找到对齐结果，自动扩大搜索范围重试一次"
                        "（beam 400 / retry_beam 1600）；原始字幕保持不变。",
                    ))
                    continue
                raise
            output_dir = attempt_output
            break

        progress(0.8, desc="合并结果...")
        yield _busy(_log(logs, "合并 TextGrid 到原始字幕..."))
        textgrid_path = os.path.join(output_dir, f"{audio_name}.TextGrid")

        # 搜索TextGrid（可能在子目录中）
        if not os.path.exists(textgrid_path):
            for root, _, files in os.walk(output_dir):
                for f in files:
                    if f.endswith('.TextGrid'):
                        textgrid_path = os.path.join(root, f)
                        break

        if not os.path.exists(textgrid_path):
            yield _ready(_log(logs, "MFA未能生成TextGrid文件"))
            return

        words = parse_textgrid_words(textgrid_path)
        if not words:
            raise RuntimeError("MFA结果没有有效单词，未生成对齐字幕。")
        new_blocks = merge_alignment_to_blocks(words, blocks)




        # 输出文件
        filename = os.path.splitext(os.path.basename(video_file))[0]
        output_srt_path = os.path.join(temp_dir, f"{filename}_aligned.srt")
        write_srt(new_blocks, output_srt_path)

        if used_retry:
            review_message = (
                "本次通过扩大搜索范围完成对齐，请人工复核停顿及音文不一致位置"
                "的字幕时间；运行成功不代表全部字幕精度已通过验收。"
            )
            print(review_message)
            yield _busy(_log(logs, review_message))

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
