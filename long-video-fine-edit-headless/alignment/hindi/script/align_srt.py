import os
import subprocess
import shutil
import argparse
import re
from pathlib import Path

from tempfile import TemporaryDirectory

MODEL = Path(__file__).resolve().parents[1] / "model" / "Hindi_All_Acoustic.zip"


def check_dependencies():
    """Check if ffmpeg and mfa are available."""
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg not found in PATH. Please install ffmpeg.")
    if not shutil.which("mfa"):
        raise RuntimeError("mfa not found in PATH. Please install Montreal Forced Aligner.")

def extract_audio(video_path, audio_output_path):
    """Extract audio from video to WAV (16kHz, mono)."""
    print(f"Extracting audio from {video_path}...")
    subprocess.check_call([
        "ffmpeg", "-y", "-i", video_path,
        "-ac", "1", "-ar", "16000",
        audio_output_path
    ], stderr=subprocess.DEVNULL)



def parse_srt_to_segments(srt_path):
    """
    解析 SRT 文件并返回片段列表。
    保留原始的多行格式（例如印地语在第一行，中文翻译在第二行）。
    """
    with open(srt_path, 'r', encoding='utf-8-sig') as f:
        content = f.read()

    # Split by double newline (standard SRT block separator)
    blocks = re.split(r'\n\s*\n', content.strip())

    segments = []

    for block in blocks:
        if not block.strip():
            continue
        lines = block.strip().split('\n')
        if len(lines) < 3 or not lines[0].isdigit() or "-->" not in lines[1]:
            raise ValueError(f"无效字幕块: {lines[0]}")

        # Preserve original lines for output formatting (e.g. Hindi \n Chinese)
        text_lines = lines[2:]
        original_text_block = "\n".join(text_lines)

        # Join for processing (finding chars)
        text_joined = " ".join(text_lines)

        # Remove HTML tags if any
        text_no_tags = re.sub(r'<[^>]+>', '', text_joined)

        clean_text_chars = []
        for char in text_no_tags:
            # Check for Devanagari range
            if '\u0900' <= char <= '\u097F':
                clean_text_chars.append(char)

        if not clean_text_chars:
            raise ValueError(f"第 {lines[0]} 条缺少天城文")
        segments.append({
            "index": lines[0],
            "original_text": original_text_block,
            "chars": clean_text_chars,
            "char_count": len(clean_text_chars),
        })
    if not segments:
        raise ValueError("字幕为空")
    return segments


def run_mfa_align(corpus_dir, dict_path, model_path, output_dir):
    """运行 MFA 对齐"""
    print("正在运行 MFA 对齐...这可能需要一点时间。")

    # We use a temporary output dir for MFA results
    mfa_output = os.path.join(output_dir, "mfa_output")

    cmd = [
        "mfa", "align",
        corpus_dir,
        dict_path,
        model_path,
        mfa_output,
        "--clean",
        "--phone_set", "UNKNOWN", # IndicMFA instructions
        "--textgrid_cleanup", "False", # Keep all aligned phones/words
        "-j", "4" # Use some cores
    ]

    try:
        subprocess.check_call(cmd)
    except subprocess.CalledProcessError as e:
        print("MFA 对齐失败！")
        raise e

    return mfa_output

def reconstruct_srt(mfa_output_dir, segments, output_srt_path, read_grid, *, raw=False):
    """读取 TextGrid 并映射回 SRT"""

    textgrid_path = os.path.join(mfa_output_dir, "audio.TextGrid")
    if not os.path.exists(textgrid_path):
        raise FileNotFoundError(f"TextGrid not found at {textgrid_path}")

    tg = read_grid(textgrid_path)

    # We look for the "words" tier (which contains our chars because of G2G)
    words_tier = tg.get_tier_by_name("words")

    # Filter out empty intervals or silences if MFA uses <eps> or similar
    # In G2G dict with cleanup=False, we might get silences.
    intervals = [i for i in words_tier.intervals if i.text not in ["", "<eps>", "sil", "sp"]]

    # Map back
    current_interval_idx = 0
    new_segments = []

    if sum(seg["char_count"] for seg in segments) != len(intervals):
        raise ValueError("MFA 返回的字符数与字幕不一致")
    for seg in segments:
        char_count = seg["char_count"]
        seg_intervals = intervals[current_interval_idx : current_interval_idx + char_count]
        current_interval_idx += char_count

        if not seg_intervals:
            continue

        start_time = seg_intervals[0].start_time
        end_time = seg_intervals[-1].end_time

        new_segments.append({
            'index': seg['index'],
            'start': start_time,
            'end': end_time,
            'text': seg['original_text']
        })

    if raw:
        write_srt(new_segments, output_srt_path)
        return

    # Post-processing: Extend duration if gap is small (< 2s)
    for i in range(len(new_segments) - 1):
        current_seg = new_segments[i]
        next_seg = new_segments[i+1]

        # Check gap
        gap = next_seg['start'] - current_seg['end']
        if 0 < gap < 2.0:
            current_seg['end'] = next_seg['start']

    # Write SRT
    write_srt(new_segments, output_srt_path)
    print(f"已生成对齐字幕: {output_srt_path}")

def format_timestamp(seconds):
    """Convert seconds to SRT timestamp format HH:MM:SS,mmm"""
    total, millis = divmod(round(float(seconds) * 1000), 1000)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"

def write_srt(segments, path):
    with open(path, 'x', encoding='utf-8') as f:
        for seg in segments:
            start = format_timestamp(seg['start'])
            end = format_timestamp(seg['end'])
            f.write(f"{seg['index']}\n")
            f.write(f"{start} --> {end}\n")
            f.write(f"{seg['text']}\n\n")

def main():
    parser = argparse.ArgumentParser(description="Align Hindi video/SRT using IndicMFA approach.")
    parser.add_argument("--media", "--video", "-v", required=True)
    parser.add_argument("--srt", "-s", type=Path, required=True)
    parser.add_argument("--model", type=Path, default=MODEL)
    parser.add_argument("--dictionary", type=Path, help="G2G 字典，省略时按字幕生成")
    parser.add_argument("--raw", action="store_true", help="保留原始边界，供精剪生成显示时间")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    output = args.output or args.srt.with_name(args.srt.stem + "_process.srt")
    if output.exists():
        parser.error(f"文件已存在，请更换输出路径: {output}")
    for path in (Path(args.media), args.srt, args.model, args.dictionary):
        if path and not path.is_file():
            parser.error(f"找不到文件: {path}")
    segments = parse_srt_to_segments(args.srt)
    check_dependencies()
    import tgt

    with TemporaryDirectory(prefix="hindi_") as temp_dir:
        audio_path = os.path.join(temp_dir, "corpus", "audio.wav")
        os.makedirs(os.path.dirname(audio_path))
        extract_audio(args.media, audio_path)
        corpus_dir = os.path.join(temp_dir, "corpus")

        # Generate the space-separated transcript (G2G format)
        all_chars = []
        for seg in segments:
            all_chars.extend(seg['chars'])

        full_text_g2g = " ".join(all_chars)
        lab_path = os.path.join(corpus_dir, "audio.lab")
        with open(lab_path, 'w', encoding='utf-8') as f:
            f.write(full_text_g2g)

        # Handle Dictionary
        if args.dictionary:
            dict_path = args.dictionary
            print(f"使用提供的字典: {dict_path}")
        else:
            # Generate Dictionary from text
            dict_path = os.path.join(temp_dir, "dict.txt")
            unique_chars = sorted(list(set(all_chars)))
            with open(dict_path, 'w', encoding='utf-8') as f:
                for char in unique_chars:
                    f.write(f"{char} {char}\n")
            print(f"已生成临时字典: {dict_path}")

        # 3. Align
        mfa_output_dir = run_mfa_align(corpus_dir, dict_path, args.model, temp_dir)

        # 4. Reconstruct
        reconstruct_srt(mfa_output_dir, segments, output, tgt.io.read_textgrid, raw=args.raw)


if __name__ == "__main__":
    main()
