import os
import re
import subprocess
import shutil
import sys
from difflib import SequenceMatcher
from pathlib import Path

def _env_with_python_bin():
    env = os.environ.copy()
    env_bin = os.path.dirname(sys.executable)
    env["PATH"] = env_bin + os.pathsep + env.get("PATH", "")
    return env

def _mfa_command():
    env_mfa = os.path.join(os.path.dirname(sys.executable), "mfa")
    if os.path.exists(env_mfa):
        return env_mfa
    return shutil.which("mfa") or "mfa"

def time_to_seconds(time_str):
    """将SRT时间字符串(00:00:00,000)转换为秒(float)"""
    h, m, s = time_str.split(':')
    s, ms = s.split(',')
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0

def seconds_to_time(seconds):
    """将秒(float)转换为SRT时间字符串(00:00:00,000)"""
    seconds = max(0, seconds)
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    ms = int(round((seconds - int(seconds)) * 1000))
    if ms >= 1000:
        s += 1
        ms -= 1000
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

def normalize_text_for_alignment(text):
    """Normalize text to improve token matching for alignment."""
    text = text.lower().replace("_", " ")
    text = re.sub(r"[^\w\s]+", " ", text, flags=re.UNICODE)
    text = re.sub(r"\s+", " ", text).strip()
    return text

def tokenize_for_alignment(text):
    """Tokenize text using the same normalization as MFA alignment."""
    normalized = normalize_text_for_alignment(text)
    return normalized.split() if normalized else []

def load_dictionary_words(dictionary_paths):
    """Load dictionary word forms for OOV detection."""
    words = set()
    for path in dictionary_paths:
        if not path or not os.path.exists(path):
            continue
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or line.startswith(";"):
                    continue
                head = line.split(maxsplit=1)[0]
                for token in tokenize_for_alignment(head):
                    words.add(token)
    return words

def compute_oov_counts(blocks, dictionary_words):
    """Compute OOV counts and total tokens from subtitle blocks."""
    counts = {}
    total = 0
    for block in blocks:
        for token in tokenize_for_alignment(block.get("spanish", "")):
            if token.isdigit():
                continue
            total += 1
            if token in dictionary_words:
                continue
            counts[token] = counts.get(token, 0) + 1
    return counts, total

def merge_dictionary_files(base_dictionary_path, extra_dictionary_path, merged_dictionary_path):
    """Merge base + extra dictionaries, letting extra override base for duplicate words."""
    extra_words = set()
    extra_lines = []
    with open(extra_dictionary_path, "r", encoding="utf-8") as f:
        for line in f:
            raw = line.rstrip("\n")
            stripped = raw.strip()
            if not stripped or stripped.startswith("#") or stripped.startswith(";"):
                extra_lines.append(raw)
                continue
            head = stripped.split(maxsplit=1)[0]
            tokens = tokenize_for_alignment(head)
            if tokens:
                extra_words.add(tokens[0])
            extra_lines.append(raw)

    merged_lines = []
    with open(base_dictionary_path, "r", encoding="utf-8") as f:
        for line in f:
            raw = line.rstrip("\n")
            stripped = raw.strip()
            if not stripped or stripped.startswith("#") or stripped.startswith(";"):
                merged_lines.append(raw)
                continue
            head = stripped.split(maxsplit=1)[0]
            tokens = tokenize_for_alignment(head)
            if tokens and tokens[0] in extra_words:
                continue
            merged_lines.append(raw)

    with open(merged_dictionary_path, "w", encoding="utf-8") as out:
        for line in merged_lines:
            out.write(line + "\n")
        out.write("\n")
        for line in extra_lines:
            out.write(line + "\n")

def extract_audio(video_path, output_wav_path):
    """从视频中提取音频为WAV格式(16kHz单声道，MFA推荐)"""
    cmd = [
        'ffmpeg', '-y',
        '-i', video_path,
        '-ac', '1',
        '-ar', '16000',
        '-vn',
        output_wav_path
    ]
    print(f"Running: {' '.join(cmd)}")
    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return output_wav_path

def parse_bilingual_srt(srt_path):
    """
    解析双语SRT文件，格式：
    序号
    开始 --> 结束
    西班牙语
    中文
    """
    with open(srt_path, 'r', encoding='utf-8') as f:
        content = f.read()

    content = content.replace('\r\n', '\n').replace('\r', '\n')
    blocks_raw = re.split(r'\n\n+', content.strip())

    parsed_blocks = []

    for block in blocks_raw:
        lines = block.strip().split('\n')
        if len(lines) < 3:
            continue

        timestamp_line = lines[1]
        time_match = re.match(r'(\d{2}:\d{2}:\d{2},\d{3}) --> (\d{2}:\d{2}:\d{2},\d{3})', timestamp_line)
        if not time_match:
            continue

        start_str, end_str = time_match.groups()

        parsed_blocks.append({
            'index': lines[0],
            'start': time_to_seconds(start_str),
            'end': time_to_seconds(end_str),
            'spanish': lines[2].strip(),
            'chinese': "\n".join(lines[3:]) if len(lines) > 3 else ""
        })

    return parsed_blocks

def create_mfa_corpus(corpus_dir, wav_path, blocks):
    """
    准备MFA语料库：整个音频 + 完整文本的lab文件。
    全局对齐，让MFA做整体的Viterbi路径优化。
    """
    os.makedirs(corpus_dir, exist_ok=True)

    filename = Path(wav_path).stem

    # 复制WAV
    dest_wav = os.path.join(corpus_dir, f"{filename}.wav")
    if not os.path.exists(dest_wav):
        shutil.copy2(wav_path, dest_wav)

    # 创建lab文件：拼接并归一化所有西班牙语文本
    full_text = normalize_text_for_alignment(" ".join([b['spanish'] for b in blocks]))
    dest_lab = os.path.join(corpus_dir, f"{filename}.lab")
    with open(dest_lab, 'w', encoding='utf-8') as f:
        f.write(full_text)

    return corpus_dir, filename

def run_mfa_align(
    corpus_dir,
    dictionary_path,
    model_path,
    output_dir,
    temp_dir=None,
    beam=40,
    retry_beam=100,
    num_jobs=None,
    log_callback=None,
):
    """运行MFA对齐"""
    cmd = [
        _mfa_command(), 'align',
        corpus_dir,
        dictionary_path,
        model_path,
        output_dir,
        '--clean',
        '--single_speaker',
        '--beam', str(beam),
        '--retry_beam', str(retry_beam)
    ]

    if num_jobs is not None:
        cmd.extend(['--num_jobs', str(int(num_jobs))])

    if temp_dir:
        cmd.extend(['--temp_directory', temp_dir])

    print(f"Running MFA: {' '.join(cmd)}")
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=_env_with_python_bin())
    if log_callback:
        if result.stdout.strip():
            log_callback(result.stdout.strip())
        if result.stderr.strip():
            log_callback(result.stderr.strip())
    if result.returncode != 0:
        raise RuntimeError(f"MFA Failed:\n{result.stderr}\n{result.stdout}")

    return output_dir

def parse_textgrid_words(textgrid_path):
    """解析TextGrid文件，提取words tier的所有单词及时间"""
    with open(textgrid_path, 'r', encoding='utf-8') as f:
        content = f.read()

    words = []

    # 查找 words tier
    words_tier_match = re.search(r'name = "words"(.*?)(item \[\d+\]|$)', content, re.DOTALL)
    if not words_tier_match:
        return words

    tier_content = words_tier_match.group(1)
    intervals = re.findall(r'xmin = ([\d\.]+)\s+xmax = ([\d\.]+)\s+text = "([^"]*)"', tier_content)
    for start, end, text in intervals:
        if text not in ('', '<eps>', 'sil', 'sp'):
            words.append({
                'start': float(start),
                'end': float(end),
                'text': text
            })

    return words

def _expand_aligned_word_tokens(words):
    """Expand aligned word entries into normalized tokens with timings."""
    expanded = []
    for word in words:
        tokens = tokenize_for_alignment(word['text'])
        for token in tokens:
            expanded.append({
                'text': token,
                'start': word['start'],
                'end': word['end']
            })
    return expanded

def _match_block_in_window(tokens, aligned_tokens, cursor, search_window):
    """Find a dense forward match for one subtitle block."""
    window_end = min(len(aligned_tokens), cursor + search_window)
    if cursor >= window_end:
        return None

    window_texts = [token['text'] for token in aligned_tokens[cursor:window_end]]
    matcher = SequenceMatcher(None, tokens, window_texts, autojunk=False)
    equal_ops = [
        (i1, i2, j1, j2)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes()
        if tag == 'equal' and i2 > i1
    ]
    if not equal_ops:
        return None

    matched_count = sum(i2 - i1 for i1, i2, _, _ in equal_ops)
    first_i = min(i1 for i1, _, _, _ in equal_ops)
    last_i = max(i2 for _, i2, _, _ in equal_ops)
    first_j = min(j1 for _, _, j1, _ in equal_ops)
    last_j = max(j2 for _, _, _, j2 in equal_ops)
    aligned_span_count = max(1, last_j - first_j)

    return {
        'matched_count': matched_count,
        'coverage': matched_count / len(tokens),
        'density': matched_count / aligned_span_count,
        'first_i': first_i,
        'last_i': last_i,
        'first_j': first_j,
        'last_j': last_j,
        'aligned_span_count': aligned_span_count,
    }

def _build_block_from_matched_span(block, match, aligned_tokens, first, last, token_count):
    """Project a matched aligned span back to one subtitle block."""
    new_block = block.copy()
    aligned_start = aligned_tokens[first]['start']
    aligned_end = aligned_tokens[last]['end']
    aligned_duration = max(aligned_end - aligned_start, 0.0)
    avg_token_duration = aligned_duration / match['aligned_span_count'] if match['aligned_span_count'] else 0.0
    prefix_tokens = match['first_i']
    suffix_tokens = token_count - match['last_i']
    new_start = max(0.0, aligned_start - avg_token_duration * prefix_tokens)
    new_end = aligned_end + avg_token_duration * suffix_tokens
    new_block['start'] = new_start
    new_block['end'] = max(new_end, new_start)
    return new_block, avg_token_duration

def _append_buffered_blocks(updated_blocks, buffered_blocks, anchor_end=None):
    """Place unresolved blocks after the last anchor, optionally fitting them into a target span."""
    if not buffered_blocks:
        return

    if updated_blocks:
        anchor_start = updated_blocks[-1]['end']
    else:
        anchor_start = buffered_blocks[0]['start']

    weights = [max(block['end'] - block['start'], 0.0) for block in buffered_blocks]
    if not any(weights):
        weights = [1.0] * len(buffered_blocks)

    total_weight = sum(weights)
    if anchor_end is not None:
        anchor_end = max(anchor_end, anchor_start)
        span = anchor_end - anchor_start
        durations = [span * (weight / total_weight) for weight in weights]
    else:
        durations = weights

    cursor = anchor_start
    for idx, block in enumerate(buffered_blocks):
        new_block = block.copy()
        new_block['start'] = cursor
        if idx == len(buffered_blocks) - 1 and anchor_end is not None:
            new_block['end'] = anchor_end
        else:
            new_block['end'] = cursor + durations[idx]
        updated_blocks.append(new_block)
        cursor = new_block['end']

    buffered_blocks.clear()

def merge_alignment_to_blocks(
    words,
    blocks,
    min_coverage=0.6,
    min_density=0.6,
    lookahead_factor=8,
    min_window=32,
    short_block_tokens=2,
):
    """
    将MFA对齐的单词序列映射回原始字幕块。
    按字幕顺序做前向窗口匹配，避免重复词把多个块吸附到同一时间段。
    """
    if not words or not blocks:
        return blocks

    aligned_tokens = _expand_aligned_word_tokens(words)
    if not aligned_tokens:
        return blocks

    updated_blocks = []
    aligned_cursor = 0
    buffered_blocks = []
    block_tokens = [tokenize_for_alignment(block['spanish']) for block in blocks]
    block_idx = 0

    while block_idx < len(blocks):
        block = blocks[block_idx]
        tokens = block_tokens[block_idx]
        if not tokens:
            buffered_blocks.append(block)
            block_idx += 1
            continue

        if aligned_cursor >= len(aligned_tokens):
            buffered_blocks.append(block)
            block_idx += 1
            continue

        search_window = max(len(tokens) * lookahead_factor, min_window)
        match = _match_block_in_window(tokens, aligned_tokens, aligned_cursor, search_window)
        min_hits = 1 if len(tokens) == 1 else 2
        required_coverage = 1.0 if len(tokens) == 1 else min_coverage
        match_ok = bool(
            match and
            match['matched_count'] >= min_hits and
            match['coverage'] >= required_coverage and
            match['density'] >= min_density
        )
        if match_ok:
            first = aligned_cursor + match['first_j']
            last = aligned_cursor + match['last_j'] - 1
            new_block, _ = _build_block_from_matched_span(block, match, aligned_tokens, first, last, len(tokens))
            _append_buffered_blocks(updated_blocks, buffered_blocks, anchor_end=new_block['start'])
            updated_blocks.append(new_block)
            aligned_cursor = last + 1
            block_idx += 1
            continue

        next_idx = block_idx + 1
        if len(tokens) <= short_block_tokens and next_idx < len(blocks):
            next_tokens = block_tokens[next_idx]
            if next_tokens:
                combined_tokens = tokens + next_tokens
                combined_window = max(len(combined_tokens) * lookahead_factor, min_window)
                combined_match = _match_block_in_window(
                    combined_tokens,
                    aligned_tokens,
                    aligned_cursor,
                    combined_window,
                )
                combined_ok = bool(
                    combined_match and
                    combined_match['matched_count'] >= max(2, len(tokens)) and
                    combined_match['coverage'] >= min_coverage and
                    combined_match['density'] >= min_density
                )
                if combined_ok:
                    first = aligned_cursor + combined_match['first_j']
                    last = aligned_cursor + combined_match['last_j'] - 1
                    combined_block = block.copy()
                    combined_block['spanish'] = f"{block['spanish']} {blocks[next_idx]['spanish']}".strip()
                    combined_projection, avg_token_duration = _build_block_from_matched_span(
                        combined_block,
                        combined_match,
                        aligned_tokens,
                        first,
                        last,
                        len(combined_tokens),
                    )
                    boundary = combined_projection['start'] + avg_token_duration * len(tokens)

                    first_block = block.copy()
                    first_block['start'] = combined_projection['start']
                    first_block['end'] = max(boundary, first_block['start'])
                    _append_buffered_blocks(updated_blocks, buffered_blocks, anchor_end=first_block['start'])
                    updated_blocks.append(first_block)

                    second_block = blocks[next_idx].copy()
                    second_block['start'] = first_block['end']
                    second_block['end'] = max(combined_projection['end'], second_block['start'])
                    updated_blocks.append(second_block)

                    aligned_cursor = last + 1
                    block_idx += 2
                    continue

        buffered_blocks.append(block)
        block_idx += 1

    _append_buffered_blocks(updated_blocks, buffered_blocks)

    return updated_blocks

def fill_subtitle_gaps(blocks, max_gap=2.0, min_duration=0.0):
    """填充字幕间隙：修复重叠，并在间隔小于max_gap时延长前一条字幕"""
    if not blocks:
        return blocks

    first = blocks[0]
    if min_duration > 0 and first['end'] - first['start'] < min_duration:
        first['end'] = first['start'] + min_duration

    # 先解决重叠
    for i in range(1, len(blocks)):
        prev = blocks[i - 1]
        curr = blocks[i]
        duration = max(curr['end'] - curr['start'], min_duration)

        if curr['start'] < prev['end']:
            curr['start'] = prev['end']
            curr['end'] = curr['start'] + duration
            continue

        if min_duration > 0 and curr['end'] - curr['start'] < min_duration:
            curr['end'] = curr['start'] + min_duration

    for i in range(len(blocks) - 1):
        gap = blocks[i+1]['start'] - blocks[i]['end']
        if 0 < gap < max_gap:
            blocks[i]['end'] = blocks[i+1]['start']

    return blocks

def write_srt(blocks, output_path):
    """将blocks写入SRT文件"""
    with open(output_path, 'w', encoding='utf-8') as f:
        for i, block in enumerate(blocks):
            f.write(f"{i + 1}\n")
            f.write(f"{seconds_to_time(block['start'])} --> {seconds_to_time(block['end'])}\n")
            f.write(f"{block['spanish']}\n")
            if block['chinese']:
                f.write(f"{block['chinese']}\n")
            f.write("\n")
