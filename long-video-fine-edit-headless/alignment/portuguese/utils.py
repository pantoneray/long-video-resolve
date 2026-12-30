import os
import re
import subprocess
import shutil
import sys
import wave
import math
from array import array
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
        for token in tokenize_for_alignment(block.get("portuguese", "")):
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
    葡萄牙语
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
            'portuguese': lines[2].strip(),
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

    # 创建lab文件：拼接并归一化所有葡萄牙语文本
    full_text = normalize_text_for_alignment(" ".join([b['portuguese'] for b in blocks]))
    dest_lab = os.path.join(corpus_dir, f"{filename}.lab")
    with open(dest_lab, 'w', encoding='utf-8') as f:
        f.write(full_text)

    return corpus_dir, filename

def _group_blocks_for_alignment(blocks, target_duration=20.0, max_gap=4.0):
    """Group timestamped subtitle blocks into short, sequential MFA utterances."""
    if not blocks:
        return []

    groups = []
    current = []
    group_start = None
    previous_end = None

    for block in blocks:
        start = float(block['start'])
        end = max(start, float(block['end']))
        should_split = bool(
            current and (
                end - group_start > target_duration or
                start - previous_end > max_gap
            )
        )
        if should_split:
            groups.append(current)
            current = []
            group_start = None

        if not current:
            group_start = start
        current.append(block)
        previous_end = end

    if current:
        groups.append(current)
    return groups

def create_chunked_mfa_corpus(
    corpus_dir,
    wav_path,
    blocks,
    target_duration=20.0,
    max_gap=4.0,
    padding=1.5,
    audio_start=0.0,
    audio_end=None,
):
    """
    Create several short WAV/LAB utterances from timestamped subtitle blocks.

    Long single-utterance decoding can take tens of minutes under amd64
    emulation. Short utterances allow MFA to distribute work across jobs. The
    returned metadata records each WAV's global time offset so TextGrid word
    times can be restored after alignment.
    """
    groups = _group_blocks_for_alignment(blocks, target_duration, max_gap)
    if not groups:
        raise ValueError("没有可用于对齐的字幕块")

    os.makedirs(corpus_dir, exist_ok=True)
    segments = []

    with wave.open(str(wav_path), 'rb') as source:
        channels = source.getnchannels()
        sample_width = source.getsampwidth()
        sample_rate = source.getframerate()
        compression_type = source.getcomptype()
        compression_name = source.getcompname()
        total_frames = source.getnframes()
        if total_frames <= 0 or sample_rate <= 0:
            raise ValueError("提取的音频为空，无法创建 MFA 语料")
        audio_duration = total_frames / sample_rate
        effective_audio_start = min(audio_duration, max(0.0, float(audio_start)))
        effective_audio_end = (
            audio_duration
            if audio_end is None
            else min(audio_duration, max(effective_audio_start, float(audio_end)))
        )
        effective_audio_duration = effective_audio_end - effective_audio_start
        subtitle_end = max(float(block['end']) for block in blocks)
        timeline_scale = (
            effective_audio_duration / subtitle_end
            if subtitle_end > effective_audio_duration and subtitle_end > 0
            else 1.0
        )

        block_cursor = 0
        for index, group in enumerate(groups, start=1):
            requested_start = max(
                effective_audio_start,
                effective_audio_start + float(group[0]['start']) * timeline_scale - padding,
            )
            requested_end = min(
                effective_audio_end,
                effective_audio_start
                + max(float(block['end']) for block in group) * timeline_scale
                + padding,
            )
            start_frame = min(
                total_frames - 1,
                max(0, round(requested_start * sample_rate)),
            )
            end_frame = min(
                total_frames,
                max(start_frame + 1, round(requested_end * sample_rate)),
            )
            frame_count = end_frame - start_frame
            filename = f"segment_{index:04d}"
            wav_output = os.path.join(corpus_dir, f"{filename}.wav")
            lab_output = os.path.join(corpus_dir, f"{filename}.lab")

            source.setpos(start_frame)
            frames = source.readframes(frame_count)
            with wave.open(wav_output, 'wb') as target:
                target.setnchannels(channels)
                target.setsampwidth(sample_width)
                target.setframerate(sample_rate)
                target.setcomptype(compression_type, compression_name)
                target.writeframes(frames)

            text = normalize_text_for_alignment(
                " ".join(block['portuguese'] for block in group)
            )
            with open(lab_output, 'w', encoding='utf-8') as lab_file:
                lab_file.write(text)

            segments.append({
                'filename': filename,
                'offset': start_frame / sample_rate,
                'start': start_frame / sample_rate,
                'end': end_frame / sample_rate,
                'core_start': (
                    effective_audio_start
                    + float(group[0]['start']) * timeline_scale
                ),
                'core_end': (
                    effective_audio_start
                    + max(float(block['end']) for block in group) * timeline_scale
                ),
                'block_count': len(group),
                'block_start': block_cursor,
                'block_end': block_cursor + len(group),
                'timeline_scale': timeline_scale,
                'strategy': 'timestamp',
                'context_padding': padding,
                'ignored_trailing_silence': audio_duration - effective_audio_end,
            })
            block_cursor += len(group)

    return corpus_dir, segments

def detect_long_silences(
    wav_path,
    min_duration=4.0,
    frame_duration=0.03,
    silence_db=-45.0,
):
    """Detect long near-silent ranges in a PCM WAV file."""
    silences = []
    with wave.open(str(wav_path), 'rb') as source:
        sample_width = source.getsampwidth()
        sample_rate = source.getframerate()
        channels = source.getnchannels()
        if sample_width != 2 or sample_rate <= 0 or channels <= 0:
            return silences

        frame_count = max(1, round(sample_rate * frame_duration))
        full_scale = float(2 ** (sample_width * 8 - 1))
        silence_threshold = full_scale * (10.0 ** (silence_db / 20.0))
        silence_start = None

        while True:
            start_frame = source.tell()
            raw = source.readframes(frame_count)
            if not raw:
                break
            samples = array('h')
            samples.frombytes(raw)
            if sys.byteorder != 'little':
                samples.byteswap()
            if not samples:
                continue
            rms = math.sqrt(sum(sample * sample for sample in samples) / len(samples))
            is_silent = rms <= silence_threshold
            if is_silent and silence_start is None:
                silence_start = start_frame / sample_rate
            elif not is_silent and silence_start is not None:
                silence_end = start_frame / sample_rate
                if silence_end - silence_start >= min_duration:
                    silences.append((silence_start, silence_end))
                silence_start = None

        if silence_start is not None:
            silence_end = source.getnframes() / sample_rate
            if silence_end - silence_start >= min_duration:
                silences.append((silence_start, silence_end))
    return silences


def compact_internal_long_silences(
    wav_path,
    output_path,
    min_duration=10.0,
    retained_duration=0.25,
):
    """Remove editing gaps while preserving the final silent tail.

    Very long internal silence is usually an editing placeholder rather than
    a speaking pause.  MFA otherwise treats it as available timeline and can
    force the next transcript segment onto unrelated later speech.
    """
    silences = detect_long_silences(wav_path, min_duration=min_duration)
    with wave.open(str(wav_path), 'rb') as source:
        sample_rate = source.getframerate()
        total_frames = source.getnframes()
        audio_duration = total_frames / sample_rate if sample_rate else 0.0
        internal_silences = [
            (start, end)
            for start, end in silences
            if end < audio_duration - 0.1
        ]
        if not internal_silences:
            return {
                'count': 0,
                'removed_duration': 0.0,
                'silences': [],
                'time_mapping': [],
                'output_path': wav_path,
            }

        channels = source.getnchannels()
        sample_width = source.getsampwidth()
        compression_type = source.getcomptype()
        compression_name = source.getcompname()
        kept_frames = []
        time_mapping = []
        cursor_frame = 0
        removed_duration = 0.0
        retained_duration = max(0.0, float(retained_duration))
        for silence_start, silence_end in internal_silences:
            silence_duration = silence_end - silence_start
            keep = min(retained_duration, silence_duration)
            copy_end = round((silence_start + keep / 2.0) * sample_rate)
            resume_frame = round((silence_end - keep / 2.0) * sample_rate)
            copy_end = min(total_frames, max(cursor_frame, copy_end))
            source.setpos(cursor_frame)
            kept_frames.append(source.readframes(copy_end - cursor_frame))
            cursor_frame = min(total_frames, max(copy_end, resume_frame))
            removed_here = max(0.0, silence_duration - keep)
            time_mapping.append({
                'compacted_boundary': (
                    silence_start + keep / 2.0 - removed_duration
                ),
                'removed_duration': removed_here,
                'original_silence_start': silence_start,
                'original_silence_end': silence_end,
            })
            removed_duration += removed_here

        source.setpos(cursor_frame)
        kept_frames.append(source.readframes(total_frames - cursor_frame))

    with wave.open(str(output_path), 'wb') as target:
        target.setnchannels(channels)
        target.setsampwidth(sample_width)
        target.setframerate(sample_rate)
        target.setcomptype(compression_type, compression_name)
        for frames in kept_frames:
            target.writeframes(frames)

    return {
        'count': len(internal_silences),
        'removed_duration': removed_duration,
        'silences': internal_silences,
        'time_mapping': time_mapping,
        'output_path': str(output_path),
    }


def restore_compacted_timeline(blocks, compaction):
    """Map compacted times back without stretching cues across removed silence.

    A cue can straddle a splice when its transcript contains speech on both
    sides of an editing gap.  Mapping its two endpoints independently would
    make the cue cover the whole removed silence.  Keep the larger acoustic
    portion instead and flag it for review; a single SRT cue cannot represent
    two disjoint time ranges.
    """
    mapping = sorted(
        (compaction or {}).get('time_mapping') or [],
        key=lambda item: float(item['compacted_boundary']),
    )
    if not blocks or not mapping:
        return blocks

    def restore_time(value):
        compacted_time = float(value)
        restored_time = compacted_time
        for item in mapping:
            if compacted_time < float(item['compacted_boundary']):
                break
            restored_time += float(item['removed_duration'])
        return restored_time

    boundaries = [float(item['compacted_boundary']) for item in mapping]
    cumulative_removed = [0.0]
    for item in mapping:
        cumulative_removed.append(
            cumulative_removed[-1] + float(item['removed_duration'])
        )

    restored = []
    for block in blocks:
        new_block = block.copy()
        compacted_start = float(block['start'])
        compacted_end = max(compacted_start, float(block['end']))
        crossed = [
            index
            for index, boundary in enumerate(boundaries)
            if compacted_start < boundary < compacted_end
        ]
        if not crossed:
            new_block['start'] = restore_time(compacted_start)
            new_block['end'] = max(
                new_block['start'],
                restore_time(compacted_end),
            )
            restored.append(new_block)
            continue

        # Pick the longest continuous piece of the cue.  This normally keeps
        # the sentence before the edit while discarding only a short boundary
        # word from the next scene.
        cut_points = [compacted_start]
        cut_points.extend(boundaries[index] for index in crossed)
        cut_points.append(compacted_end)
        piece_index = max(
            range(len(cut_points) - 1),
            key=lambda index: cut_points[index + 1] - cut_points[index],
        )
        piece_start = cut_points[piece_index]
        piece_end = cut_points[piece_index + 1]
        region_index = sum(boundary <= piece_start for boundary in boundaries)
        offset = cumulative_removed[region_index]

        if piece_index > 0:
            lower_mapping = mapping[crossed[piece_index - 1]]
            restored_start = float(lower_mapping['original_silence_end'])
        else:
            restored_start = piece_start + offset
        if piece_index < len(cut_points) - 2:
            upper_mapping = mapping[crossed[piece_index]]
            restored_end = float(upper_mapping['original_silence_start'])
        else:
            restored_end = piece_end + offset

        new_block['start'] = restored_start
        new_block['end'] = max(restored_start, restored_end)
        new_block['_alignment_matched'] = False
        new_block['_alignment_rejected_reason'] = 'long_silence_boundary'
        restored.append(new_block)
    return restored

def _speech_regions_from_silences(audio_duration, silences, min_region_duration=0.25):
    regions = []
    cursor = 0.0
    for silence_start, silence_end in silences:
        if silence_start - cursor >= min_region_duration:
            regions.append((cursor, silence_start))
        cursor = max(cursor, silence_end)
    if audio_duration - cursor >= min_region_duration:
        regions.append((cursor, audio_duration))
    return regions

def _block_text_weights(blocks):
    """Estimate speaking time without depending on dictionary pronunciations."""
    weights = []
    for block in blocks:
        normalized = normalize_text_for_alignment(block['portuguese'])
        weights.append(max(1, sum(char.isalpha() for char in normalized)))
    return weights


def timestamps_are_uniform(blocks, tolerance=0.05):
    """Return whether every cue carries the same placeholder time range."""
    if len(blocks) < 2:
        return False
    try:
        starts = [float(block['start']) for block in blocks]
        ends = [float(block['end']) for block in blocks]
    except (KeyError, TypeError, ValueError):
        return False
    return bool(
        max(starts) - min(starts) <= tolerance
        and max(ends) - min(ends) <= tolerance
    )


def _source_gap_boundary_hint(blocks, block_end, maximum_gap=5.0):
    """Return a bounded structural hint, excluding edit-placeholder gaps."""
    try:
        gap = max(
            0.0,
            float(blocks[block_end]['start'])
            - float(blocks[block_end - 1]['end']),
        )
    except (IndexError, KeyError, TypeError, ValueError):
        return 0.0
    if gap <= 0.0 or gap > maximum_gap:
        return 0.0
    return math.log1p(gap)

def partition_blocks_by_speech_regions(
    blocks,
    speech_regions,
    dictionary_path,
    sentence_boundary_penalty=0.05,
    source_gap_boundary_reward=1.5,
    maximum_source_gap_hint=5.0,
):
    """Partition ordered subtitle blocks across speech regions with dynamic programming.

    Text weight estimates speaking time, while a positive gap in the source
    SRT is a weak structural hint that two cues belong to different scenes.
    The hint is logarithmic so it can resolve a one-cue ambiguity without
    treating source timestamps from another edit as authoritative timing.
    """
    region_count = len(speech_regions)
    block_count = len(blocks)
    if region_count < 1 or region_count > block_count:
        return []

    # Character length is deliberately used instead of dictionary phone count.
    # Generated OOV entries are approximate and must not move segmentation
    # boundaries when custom.dict changes.
    weights = _block_text_weights(blocks)
    durations = [max(end - start, 0.001) for start, end in speech_regions]
    global_rate = sum(weights) / sum(durations)
    prefix = [0]
    for weight in weights:
        prefix.append(prefix[-1] + weight)

    infinity = float('inf')
    costs = [[infinity] * (block_count + 1) for _ in range(region_count + 1)]
    previous = [[None] * (block_count + 1) for _ in range(region_count + 1)]
    costs[0][0] = 0.0

    for region_index in range(1, region_count + 1):
        max_end = block_count - (region_count - region_index)
        for block_end in range(region_index, max_end + 1):
            for block_start in range(region_index - 1, block_end):
                prior_cost = costs[region_index - 1][block_start]
                if prior_cost == infinity:
                    continue
                text_weight = prefix[block_end] - prefix[block_start]
                predicted_duration = text_weight / global_rate
                duration = durations[region_index - 1]
                cost = ((predicted_duration - duration) ** 2) / duration
                if region_index < region_count:
                    text = blocks[block_end - 1]['portuguese'].strip()
                    if not re.search(r'[.!?][\"\'”’)]*$', text):
                        cost += sentence_boundary_penalty
                    cost -= (
                        source_gap_boundary_reward
                        * _source_gap_boundary_hint(
                            blocks,
                            block_end,
                            maximum_gap=maximum_source_gap_hint,
                        )
                    )
                candidate = prior_cost + cost
                if candidate < costs[region_index][block_end]:
                    costs[region_index][block_end] = candidate
                    previous[region_index][block_end] = block_start

    if previous[region_count][block_count] is None:
        return []

    boundaries = []
    block_end = block_count
    for region_index in range(region_count, 0, -1):
        boundaries.append(block_end)
        block_end = previous[region_index][block_end]
    boundaries.reverse()

    groups = []
    block_start = 0
    for block_end in boundaries:
        groups.append(blocks[block_start:block_end])
        block_start = block_end
    return groups

def _subdivide_group_for_region(group, region, target_duration=35.0):
    """Split a long speech region by text weight instead of drifting timestamps."""
    region_start, region_end = region
    region_duration = max(0.0, region_end - region_start)
    if not group or region_duration <= target_duration or len(group) == 1:
        return [(region_start, region_end, group)]

    part_count = min(
        len(group),
        max(1, math.ceil(region_duration / target_duration)),
    )
    if part_count == 1:
        return [(region_start, region_end, group)]

    weights = _block_text_weights(group)
    prefix = [0]
    for weight in weights:
        prefix.append(prefix[-1] + weight)
    total_weight = prefix[-1]

    boundaries = []
    previous_boundary = 0
    for part_index in range(1, part_count):
        target_weight = total_weight * part_index / part_count
        minimum = previous_boundary + 1
        maximum = len(group) - (part_count - part_index)
        boundary = min(
            range(minimum, maximum + 1),
            key=lambda index: abs(prefix[index] - target_weight),
        )
        boundaries.append(boundary)
        previous_boundary = boundary
    boundaries.append(len(group))

    mapped = []
    block_start = 0
    part_start = region_start
    for boundary in boundaries:
        part_end = (
            region_end
            if boundary == len(group)
            else region_start + region_duration * prefix[boundary] / total_weight
        )
        mapped.append((part_start, part_end, group[block_start:boundary]))
        block_start = boundary
        part_start = part_end
    return mapped

def create_silence_aware_mfa_corpus(
    corpus_dir,
    wav_path,
    blocks,
    dictionary_path,
    min_silence_duration=4.0,
    silence_padding=0.25,
    adaptive_min_silence_duration=0.75,
    adaptive_silence_padding=5.0,
    target_segment_duration=35.0,
    segment_padding=5.0,
    text_weight_padding=30.0,
    text_weight_context_blocks=2,
):
    """Use audio silences as reliable boundaries, including short-pause fallback."""
    with wave.open(str(wav_path), 'rb') as source:
        sample_rate = source.getframerate()
        total_frames = source.getnframes()
        audio_duration = total_frames / sample_rate if sample_rate else 0.0

    silences = detect_long_silences(
        wav_path,
        min_duration=min_silence_duration,
    )
    alignment_audio_end = audio_duration
    ignored_trailing_silence = 0.0
    if silences:
        trailing_start, trailing_end = silences[-1]
        if trailing_end >= audio_duration - 0.1:
            ignored_trailing_silence = trailing_end - trailing_start
            alignment_audio_end = trailing_start
            silences = silences[:-1]

    adaptive_silences = False
    uniform_timestamps = timestamps_are_uniform(blocks)
    speech_regions = _speech_regions_from_silences(alignment_audio_end, silences)
    groups = partition_blocks_by_speech_regions(
        blocks,
        speech_regions,
        dictionary_path,
    )
    text_weight_fallback = bool(
        uniform_timestamps
        or (
            len(blocks) >= 4
            and (
                len(groups) < 2
                and ignored_trailing_silence >= min_silence_duration
                and alignment_audio_end > target_segment_duration * 2
            )
        )
    )
    if text_weight_fallback:
        # Once editing gaps and the silent tail are removed, the remaining
        # audio is one continuous program.  Character-weighted windows with
        # generous overlap avoid trusting the badly drifted source timeline.
        silences = []
        speech_regions = [(0.0, alignment_audio_end)]
        groups = [blocks]
    elif len(groups) < 2 and ignored_trailing_silence >= min_silence_duration:
        # A long silent tail makes the physical file duration unsuitable for
        # timeline scaling.  Once removed, the source subtitle timestamps are
        # a stronger local prior than sparse short pauses.
        return create_chunked_mfa_corpus(
            corpus_dir,
            wav_path,
            blocks,
            audio_end=alignment_audio_end,
        )
    if (
        not text_weight_fallback
        and len(groups) < 2
        and adaptive_min_silence_duration < min_silence_duration
    ):
        silences = detect_long_silences(
            wav_path,
            min_duration=adaptive_min_silence_duration,
        )
        silences = [
            (silence_start, min(silence_end, alignment_audio_end))
            for silence_start, silence_end in silences
            if silence_start < alignment_audio_end
        ]
        adaptive_silences = bool(silences)
        speech_regions = _speech_regions_from_silences(alignment_audio_end, silences)
        groups = partition_blocks_by_speech_regions(
            blocks,
            speech_regions,
            dictionary_path,
        )
    if not text_weight_fallback and len(groups) < 2:
        return create_chunked_mfa_corpus(
            corpus_dir,
            wav_path,
            blocks,
            audio_end=alignment_audio_end,
        )

    effective_padding = (
        text_weight_padding
        if text_weight_fallback
        else adaptive_silence_padding
        if adaptive_silences
        else silence_padding
    )
    effective_silence_duration = (
        adaptive_min_silence_duration
        if adaptive_silences
        else min_silence_duration
    )

    os.makedirs(corpus_dir, exist_ok=True)
    segments = []
    with wave.open(str(wav_path), 'rb') as source:
        channels = source.getnchannels()
        sample_width = source.getsampwidth()
        sample_rate = source.getframerate()
        compression_type = source.getcomptype()
        compression_name = source.getcompname()
        total_frames = source.getnframes()

        segment_index = 0
        block_cursor = 0
        for region, group in zip(speech_regions, groups):
            region_parts = _subdivide_group_for_region(
                group,
                region,
                target_duration=target_segment_duration,
            )
            for part_index, (part_start, part_end, subgroup) in enumerate(region_parts):
                segment_index += 1
                if text_weight_fallback:
                    # Text-weight cores are estimates, not acoustic anchors.
                    # Give every artificial chunk the full search context so
                    # real pauses and uneven speaking rates cannot pin its
                    # transcript to a cut edge.
                    start_padding = effective_padding
                    end_padding = effective_padding
                else:
                    start_padding = (
                        effective_padding
                        if part_index == 0
                        else segment_padding
                    )
                    end_padding = (
                        effective_padding
                        if part_index == len(region_parts) - 1
                        else segment_padding
                    )
                requested_start = max(0.0, part_start - start_padding)
                requested_end = min(alignment_audio_end, part_end + end_padding)
                start_frame = min(total_frames - 1, max(0, round(requested_start * sample_rate)))
                end_frame = min(total_frames, max(start_frame + 1, round(requested_end * sample_rate)))
                filename = f"speech_{segment_index:04d}"
                wav_output = os.path.join(corpus_dir, f"{filename}.wav")
                lab_output = os.path.join(corpus_dir, f"{filename}.lab")

                source.setpos(start_frame)
                frames = source.readframes(end_frame - start_frame)
                with wave.open(wav_output, 'wb') as target:
                    target.setnchannels(channels)
                    target.setsampwidth(sample_width)
                    target.setframerate(sample_rate)
                    target.setcomptype(compression_type, compression_name)
                    target.writeframes(frames)

                core_block_start = block_cursor
                core_block_end = block_cursor + len(subgroup)
                lab_block_start = core_block_start
                lab_block_end = core_block_end
                lab_group = subgroup
                add_context_before = bool(
                    text_weight_fallback or part_index > 0
                )
                add_context_after = bool(
                    text_weight_fallback
                    or part_index < len(region_parts) - 1
                )
                if add_context_before:
                    lab_block_start = max(
                        0,
                        core_block_start - text_weight_context_blocks,
                    )
                if add_context_after:
                    lab_block_end = min(
                        len(blocks),
                        core_block_end + text_weight_context_blocks,
                    )
                if lab_block_start != core_block_start or lab_block_end != core_block_end:
                    # Audio overlap alone does not constrain sentences next to
                    # an artificial cut. Neighboring transcript blocks anchor
                    # those edges; true silence-region boundaries remain clean.
                    lab_group = blocks[lab_block_start:lab_block_end]

                text = normalize_text_for_alignment(
                    " ".join(block['portuguese'] for block in lab_group)
                )
                lab_tokens = tokenize_for_alignment(text)
                core_token_start = sum(
                    len(tokenize_for_alignment(block['portuguese']))
                    for block in blocks[lab_block_start:core_block_start]
                )
                core_token_end = core_token_start + sum(
                    len(tokenize_for_alignment(block['portuguese']))
                    for block in subgroup
                )
                with open(lab_output, 'w', encoding='utf-8') as lab_file:
                    lab_file.write(text)

                segments.append({
                    'filename': filename,
                    'offset': start_frame / sample_rate,
                    'start': start_frame / sample_rate,
                    'end': end_frame / sample_rate,
                    'core_start': part_start,
                    'core_end': part_end,
                    'block_count': len(subgroup),
                    'block_start': core_block_start,
                    'block_end': core_block_end,
                    'lab_block_start': lab_block_start,
                    'lab_block_end': lab_block_end,
                    'lab_tokens': lab_tokens,
                    'core_token_start': core_token_start,
                    'core_token_end': core_token_end,
                    'timeline_scale': 1.0,
                    'strategy': (
                        'text_weight'
                        if text_weight_fallback
                        else 'silence'
                    ),
                    'timestamp_prior_ignored': uniform_timestamps,
                    'text_weight_reason': (
                        'uniform_timestamps'
                        if uniform_timestamps
                        else 'long_continuous_program'
                        if text_weight_fallback
                        else None
                    ),
                    'silence_count': len(silences),
                    'silence_duration_threshold': effective_silence_duration,
                    'silence_padding': max(effective_padding, segment_padding),
                    'text_context_blocks': (
                        max(
                            core_block_start - lab_block_start,
                            lab_block_end - core_block_end,
                        )
                    ),
                    'text_context_before': core_block_start - lab_block_start,
                    'text_context_after': lab_block_end - core_block_end,
                    'ignored_trailing_silence': ignored_trailing_silence,
                })
                block_cursor += len(subgroup)

    return corpus_dir, segments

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
        cmd.extend(['--temporary_directory', temp_dir])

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

def textgrid_segment_names(output_dir):
    """Return segment stems for every exported TextGrid under an MFA output."""
    names = set()
    if not os.path.isdir(output_dir):
        return names
    for root, _, files in os.walk(output_dir):
        for filename in files:
            if filename.endswith('.TextGrid'):
                names.add(os.path.splitext(filename)[0])
    return names

def missing_textgrid_segment_names(output_dir, segments):
    """Return ordered segment names that MFA did not export."""
    exported = textgrid_segment_names(output_dir)
    return [
        segment['filename']
        for segment in segments
        if segment['filename'] not in exported
    ]

def left_edge_constrained_segment_names(
    output_dir,
    segments,
    tolerance=0.12,
):
    """Return segments whose first aligned word touches the WAV's left edge."""
    textgrid_paths = {}
    if os.path.isdir(output_dir):
        for root, _, files in os.walk(output_dir):
            for filename in files:
                if filename.endswith('.TextGrid'):
                    textgrid_paths[os.path.splitext(filename)[0]] = os.path.join(
                        root,
                        filename,
                    )

    constrained = []
    for segment in segments:
        if float(segment.get('start', 0.0)) <= 0.0:
            continue
        textgrid_path = textgrid_paths.get(segment['filename'])
        if not textgrid_path:
            continue
        words = parse_textgrid_words(textgrid_path)
        if words and words[0]['start'] <= tolerance:
            constrained.append(segment['filename'])
    return constrained

def select_left_edge_recovery_names(
    segment_names,
    segments,
    aligned_blocks,
    minimum_gap=3.0,
):
    """Keep edge-constrained segments preceded by an implausible subtitle gap."""
    metadata = {segment['filename']: segment for segment in segments}
    selected = []
    for name in segment_names:
        segment = metadata.get(name)
        if not segment:
            continue
        block_start = segment.get('block_start')
        if block_start is None or block_start <= 0:
            continue
        if block_start >= len(aligned_blocks):
            continue
        gap = (
            float(aligned_blocks[block_start]['start'])
            - float(aligned_blocks[block_start - 1]['end'])
        )
        if gap >= minimum_gap:
            selected.append(name)
    return selected

def create_retry_mfa_corpus(
    retry_corpus_dir,
    wav_path,
    source_corpus_dir,
    segments,
    segment_names,
    padding=12.0,
    padding_before=None,
    padding_after=None,
):
    """Recreate failed utterances with wider audio context for local retry."""
    if padding_before is None:
        padding_before = padding
    if padding_after is None:
        padding_after = padding
    padding_before = max(0.0, float(padding_before))
    padding_after = max(0.0, float(padding_after))
    selected_names = set(segment_names)
    selected_segments = [
        segment for segment in segments
        if segment['filename'] in selected_names
    ]
    if not selected_segments:
        return []

    os.makedirs(retry_corpus_dir, exist_ok=True)
    recovered_segments = []
    with wave.open(str(wav_path), 'rb') as source:
        channels = source.getnchannels()
        sample_width = source.getsampwidth()
        sample_rate = source.getframerate()
        compression_type = source.getcomptype()
        compression_name = source.getcompname()
        total_frames = source.getnframes()
        if total_frames <= 0 or sample_rate <= 0:
            raise ValueError("提取的音频为空，无法创建局部重试语料")
        audio_duration = total_frames / sample_rate

        for segment in selected_segments:
            filename = segment['filename']
            requested_start = max(
                0.0,
                float(segment['start']) - padding_before,
            )
            requested_end = min(
                audio_duration,
                float(segment['end']) + padding_after,
            )
            start_frame = min(
                total_frames - 1,
                max(0, round(requested_start * sample_rate)),
            )
            end_frame = min(
                total_frames,
                max(start_frame + 1, round(requested_end * sample_rate)),
            )

            source.setpos(start_frame)
            frames = source.readframes(end_frame - start_frame)
            wav_output = os.path.join(retry_corpus_dir, f"{filename}.wav")
            with wave.open(wav_output, 'wb') as target:
                target.setnchannels(channels)
                target.setsampwidth(sample_width)
                target.setframerate(sample_rate)
                target.setcomptype(compression_type, compression_name)
                target.writeframes(frames)

            lab_source = os.path.join(source_corpus_dir, f"{filename}.lab")
            if not os.path.exists(lab_source):
                raise FileNotFoundError(f"找不到局部重试文本: {lab_source}")
            shutil.copy2(
                lab_source,
                os.path.join(retry_corpus_dir, f"{filename}.lab"),
            )

            recovered = dict(segment)
            recovered.update({
                'offset': start_frame / sample_rate,
                'start': start_frame / sample_rate,
                'end': end_frame / sample_rate,
                'recovery_padding': max(padding_before, padding_after),
                'recovery_padding_before': padding_before,
                'recovery_padding_after': padding_after,
            })
            recovered_segments.append(recovered)

    return recovered_segments

def install_recovered_textgrids(retry_output_dir, output_dir, segment_names):
    """Copy successfully recovered TextGrids into the primary MFA output."""
    selected_names = set(segment_names)
    installed = set()
    os.makedirs(output_dir, exist_ok=True)
    if not os.path.isdir(retry_output_dir):
        return installed
    for root, _, files in os.walk(retry_output_dir):
        for filename in files:
            if not filename.endswith('.TextGrid'):
                continue
            stem = os.path.splitext(filename)[0]
            if stem not in selected_names:
                continue
            shutil.copy2(os.path.join(root, filename), os.path.join(output_dir, filename))
            installed.add(stem)
    return installed

def collect_chunked_textgrid_words(output_dir, segments):
    """Collect TextGrid words in transcript-segment order.

    Segment WAVs deliberately overlap to provide acoustic context.  Sorting
    every word only by timestamp can therefore interleave two neighboring
    transcripts and corrupt the monotonic token sequence.  The LAB files are
    already ordered, so preserve that order and only sort words inside each
    TextGrid.
    """
    textgrid_paths = {}
    if os.path.isdir(output_dir):
        for root, _, files in os.walk(output_dir):
            for filename in files:
                if filename.endswith('.TextGrid'):
                    textgrid_paths[os.path.splitext(filename)[0]] = os.path.join(
                        root,
                        filename,
                    )

    words = []
    matched_segments = set()

    for segment_index, metadata in enumerate(segments):
        stem = metadata['filename']
        textgrid_path = textgrid_paths.get(stem)
        if not textgrid_path:
            continue
        offset = metadata['offset']
        matched_segments.add(stem)
        segment_words = []
        for word in parse_textgrid_words(textgrid_path):
            segment_words.append({
                'start': word['start'] + offset,
                'end': word['end'] + offset,
                'text': word['text'],
                'segment_index': segment_index,
                'segment_name': stem,
            })
        segment_words.sort(key=lambda word: (word['start'], word['end']))

        # Artificial chunk edges can include neighboring transcript blocks as
        # lexical anchors. Convert the TextGrid to normalized token intervals
        # and keep only this chunk's owned core; neighboring chunks contribute
        # their own cores exactly once.
        has_text_context = bool(
            metadata.get('lab_tokens')
            and (
                int(metadata.get('core_token_start', 0)) > 0
                or int(metadata.get('core_token_end', 0))
                < len(metadata.get('lab_tokens', []))
            )
        )
        if has_text_context:
            expected_tokens = metadata['lab_tokens']
            aligned_word_tokens = []
            for word in segment_words:
                for token in tokenize_for_alignment(word['text']):
                    aligned_word_tokens.append({
                        **word,
                        'text': token,
                    })
            aligned_texts = [word['text'] for word in aligned_word_tokens]
            matcher = SequenceMatcher(
                None,
                expected_tokens,
                aligned_texts,
                autojunk=False,
            )
            core_start = int(metadata.get('core_token_start', 0))
            core_end = int(metadata.get('core_token_end', len(expected_tokens)))
            core_aligned_indices = []
            for expected_start, aligned_start, size in matcher.get_matching_blocks():
                if not size:
                    continue
                overlap_start = max(expected_start, core_start)
                overlap_end = min(expected_start + size, core_end)
                if overlap_start >= overlap_end:
                    continue
                first_aligned = aligned_start + overlap_start - expected_start
                core_aligned_indices.extend(range(
                    first_aligned,
                    first_aligned + overlap_end - overlap_start,
                ))
            if core_aligned_indices:
                first_core = min(core_aligned_indices)
                last_core = max(core_aligned_indices) + 1
                segment_words = aligned_word_tokens[first_core:last_core]
            else:
                # Never leak duplicated context into the global transcript if
                # MFA produced an unusable TextGrid for this chunk.
                segment_words = []

        # Padding gives MFA enough acoustic context, but it can occasionally
        # force the final transcript token onto speech after the core region.
        # Only discard an isolated final token with a conspicuous pause;
        # ordinary sentence-final pauses (and leading overlap) are retained.
        if (
            metadata.get('strategy') == 'silence'
            and len(segment_words) >= 2
            and metadata.get('core_end') is not None
        ):
            final_word = segment_words[-1]
            previous_word = segment_words[-2]
            if (
                final_word['start'] >= metadata['core_end']
                and final_word['start'] - previous_word['end'] >= 1.25
            ):
                segment_words.pop()

        words.extend(segment_words)

    return words, len(matched_segments)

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
    new_block['_alignment_matched'] = True
    new_block['_alignment_coverage'] = match['coverage']
    return new_block, avg_token_duration

def _append_buffered_blocks(
    updated_blocks,
    buffered_blocks,
    anchor_end=None,
    fallback_scale=1.0,
    fallback_offset=0.0,
):
    """Place unresolved blocks after the last anchor, optionally fitting them into a target span."""
    if not buffered_blocks:
        return

    if updated_blocks:
        anchor_start = updated_blocks[-1]['end']
    else:
        anchor_start = (
            fallback_offset
            + float(buffered_blocks[0]['start']) * fallback_scale
        )

    weights = [max(block['end'] - block['start'], 0.0) for block in buffered_blocks]
    if not any(weights):
        weights = [1.0] * len(buffered_blocks)

    natural_durations = [weight * fallback_scale for weight in weights]
    total_natural_duration = sum(natural_durations)
    consume_anchor = False
    if anchor_end is not None:
        anchor_end = max(anchor_end, anchor_start)
        available_duration = anchor_end - anchor_start
        if available_duration < total_natural_duration:
            requested_compression = (
                available_duration / max(total_natural_duration, 0.001)
            )
            compression = max(0.85, requested_compression)
            consume_anchor = requested_compression >= 0.85
            durations = [duration * compression for duration in natural_durations]
        else:
            # A missing lexical match does not prove that all audio up to the
            # next anchor belongs to this subtitle.  Keep the source-duration
            # prior and leave the remaining interval as a real gap.  The old
            # behavior stretched e.g. a 4.8s sentence to 27.56s.
            durations = natural_durations
    else:
        durations = natural_durations

    cursor = anchor_start
    for idx, block in enumerate(buffered_blocks):
        new_block = block.copy()
        new_block['_alignment_matched'] = False
        new_block['start'] = cursor
        if idx == len(buffered_blocks) - 1 and consume_anchor:
            new_block['end'] = anchor_end
        else:
            new_block['end'] = cursor + durations[idx]
        updated_blocks.append(new_block)
        cursor = new_block['end']

    buffered_blocks.clear()

def merge_alignment_to_blocks(
    words,
    blocks,
    min_coverage=0.85,
    min_density=0.7,
    lookahead_factor=8,
    min_window=32,
    timeline_scale=1.0,
    audio_offset=0.0,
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
    block_tokens = [tokenize_for_alignment(block['portuguese']) for block in blocks]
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
        # A partial first clause must never define the timing of a complete
        # subtitle.  In particular, punctuation is removed before MFA, so the
        # lexical first and last tokens are the reliable boundary evidence.
        boundary_tokens_matched = bool(
            match
            and match['first_i'] == 0
            and match['last_i'] == len(tokens)
        )
        match_ok = bool(
            match and
            match['matched_count'] >= min_hits and
            match['coverage'] >= required_coverage and
            match['density'] >= min_density and
            boundary_tokens_matched
        )
        if match_ok:
            first = aligned_cursor + match['first_j']
            last = aligned_cursor + match['last_j'] - 1
            new_block, _ = _build_block_from_matched_span(block, match, aligned_tokens, first, last, len(tokens))
            acoustic_duration = new_block['end'] - new_block['start']
            expected_duration = max(
                0.05,
                (float(block['end']) - float(block['start'])) * timeline_scale,
            )
            if (
                acoustic_duration > expected_duration * 2.0
                and acoustic_duration / len(tokens) > 1.5
            ):
                # MFA can technically align every word while spanning a long
                # unrelated speech/translation interval.  Such paths are not
                # useful subtitle boundaries: keep the discovered start, cap
                # the duration to the source prior, and exclude the result as
                # acoustic boundary evidence for later calibration.
                new_block['end'] = new_block['start'] + expected_duration
                new_block['_alignment_matched'] = False
                new_block['_alignment_rejected_reason'] = 'implausible_duration'
            _append_buffered_blocks(
                updated_blocks,
                buffered_blocks,
                anchor_end=new_block['start'],
                fallback_scale=timeline_scale,
                fallback_offset=audio_offset,
            )
            updated_blocks.append(new_block)
            aligned_cursor = last + 1
            block_idx += 1
            continue

        buffered_blocks.append(block)
        block_idx += 1

    _append_buffered_blocks(
        updated_blocks,
        buffered_blocks,
        fallback_scale=timeline_scale,
        fallback_offset=audio_offset,
    )

    return updated_blocks

def stabilize_timestamp_alignment(
    aligned_blocks,
    original_blocks,
    timeline_scale,
    audio_offset=0.0,
    correction_window=None,
    audio_end=None,
    minimum_duration_ratio=0.85,
    maximum_duration_ratio=1.05,
):
    """Calibrate boundaries without independently clamping starts and ends.

    A complete, plausible word match contributes acoustic boundary evidence.
    The scaled source timeline remains the duration prior, while shared
    boundaries can move locally.  Constraining the duration as one interval
    prevents a start at +1.5s and an end at -1.5s from cutting a sentence in
    half, which was the failure mode of the old independent clamp.
    """
    if not aligned_blocks or len(aligned_blocks) != len(original_blocks):
        return aligned_blocks

    expected_times = []
    for original in original_blocks:
        expected_start = audio_offset + float(original['start']) * timeline_scale
        expected_end = audio_offset + float(original['end']) * timeline_scale
        expected_times.append((expected_start, max(expected_start, expected_end)))

    reliable = []
    acoustic_times = []
    for aligned, original, (expected_start, expected_end) in zip(
        aligned_blocks,
        original_blocks,
        expected_times,
    ):
        try:
            aligned_start = float(aligned['start'])
            aligned_end = float(aligned['end'])
        except (KeyError, TypeError, ValueError):
            aligned_start, aligned_end = expected_start, expected_end
        valid_numbers = bool(
            math.isfinite(aligned_start)
            and math.isfinite(aligned_end)
            and aligned_end > aligned_start
        )
        if not valid_numbers:
            aligned_start, aligned_end = expected_start, expected_end

        expected_duration = max(expected_end - expected_start, 0.05)
        acoustic_duration = max(aligned_end - aligned_start, 0.0)
        token_count = max(
            1,
            len(tokenize_for_alignment(original.get('portuguese', ''))),
        )
        duration_ratio = acoustic_duration / expected_duration
        center_correction = (
            (aligned_start + aligned_end)
            - (expected_start + expected_end)
        ) / 2.0
        reliable.append(bool(
            aligned.get('_alignment_matched')
            and valid_numbers
            and 0.6 <= duration_ratio <= 1.6
            and acoustic_duration / token_count >= 0.12
            and abs(center_correction) <= 5.0
        ))
        acoustic_times.append((aligned_start, aligned_end))

    calibrated = []
    for index, (aligned, original, expected) in enumerate(zip(
        aligned_blocks,
        original_blocks,
        expected_times,
    )):
        expected_start, expected_end = expected
        expected_duration = max(expected_end - expected_start, 0.05)

        contiguous_with_previous = bool(
            index > 0
            and abs(
                float(original['start'])
                - float(original_blocks[index - 1]['end'])
            ) <= 0.05
        )
        if contiguous_with_previous:
            start = calibrated[-1]['end']
        else:
            start_candidates = [expected_start]
            if reliable[index]:
                start_candidates.append(acoustic_times[index][0])
            target_start = sum(start_candidates) / len(start_candidates)
            start = max(
                calibrated[-1]['end'] if calibrated else 0.0,
                target_start,
            )

        end_candidates = [expected_end]
        if reliable[index]:
            end_candidates.append(acoustic_times[index][1])
        if index + 1 < len(aligned_blocks):
            next_is_contiguous = abs(
                float(original['end'])
                - float(original_blocks[index + 1]['start'])
            ) <= 0.05
            if next_is_contiguous and reliable[index + 1]:
                end_candidates.append(acoustic_times[index + 1][0])
        target_end = sorted(end_candidates)[len(end_candidates) // 2]
        target_duration = target_end - start
        duration = min(
            expected_duration * maximum_duration_ratio,
            max(expected_duration * minimum_duration_ratio, target_duration),
        )

        new_block = aligned.copy()
        new_block['start'] = max(0.0, start)
        new_block['end'] = new_block['start'] + max(0.05, duration)
        calibrated.append(new_block)

    if audio_end is not None:
        audio_end = max(0.0, float(audio_end))
        for index in range(len(calibrated) - 1, -1, -1):
            block = calibrated[index]
            expected_duration = max(
                expected_times[index][1] - expected_times[index][0],
                0.05,
            )
            upper_bound = (
                audio_end
                if index == len(calibrated) - 1
                else calibrated[index + 1]['start']
            )
            if block['end'] <= upper_bound:
                continue
            block['end'] = upper_bound
            block['start'] = min(
                block['start'],
                block['end'] - expected_duration * minimum_duration_ratio,
            )
            block['start'] = max(0.0, block['start'])

    return calibrated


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


def summarize_alignment_quality(blocks, low_confidence_threshold=0.9):
    """Summarize direct acoustic matches and lines that need review."""
    direct_indices = []
    estimated_indices = []
    low_confidence_indices = []
    rejected_indices = []

    for index, block in enumerate(blocks, start=1):
        if block.get('_alignment_matched'):
            direct_indices.append(index)
            coverage = float(block.get('_alignment_coverage', 1.0))
            if coverage < low_confidence_threshold:
                low_confidence_indices.append(index)
        else:
            estimated_indices.append(index)
        if block.get('_alignment_rejected_reason'):
            rejected_indices.append(index)

    review_indices = sorted(set(
        estimated_indices
        + low_confidence_indices
        + rejected_indices
    ))
    return {
        'total_count': len(blocks),
        'direct_count': len(direct_indices),
        'estimated_count': len(estimated_indices),
        'low_confidence_count': len(low_confidence_indices),
        'rejected_count': len(rejected_indices),
        'review_indices': review_indices,
    }

def write_srt(blocks, output_path):
    """将blocks写入SRT文件"""
    with open(output_path, 'w', encoding='utf-8') as f:
        for i, block in enumerate(blocks):
            f.write(f"{i + 1}\n")
            f.write(f"{seconds_to_time(block['start'])} --> {seconds_to_time(block['end'])}\n")
            f.write(f"{block['portuguese']}\n")
            if block['chinese']:
                f.write(f"{block['chinese']}\n")
            f.write("\n")
