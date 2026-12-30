#!/usr/bin/env python3
from __future__ import annotations

import argparse
import difflib
import hashlib
import html
import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional


BASE_DIR = Path(__file__).resolve().parent
CACHE = Path(os.environ.get("ALIGNMENT_YUE_ROOT", Path.home() / ".cache" / "resolve-fine" / "yue"))
RESOURCE_DIR = CACHE / "resources" / "HKCantonese_models"
WORK_ROOT = CACHE / "work" / "hkcantonese_mfa"
REPO_RAW_BASE = "https://raw.githubusercontent.com/chenchenzi/HKCantonese_models/main"
ASR_REPO = "Qwen/Qwen3-ASR-0.6B"
ALIGNER_REPO = "Qwen/Qwen3-ForcedAligner-0.6B"
MAX_ALIGN_SECONDS = 280.0
COARSE_CACHE_VERSION = "aligntext_v3"
Progress = Callable[[str, float], None]
CancelCheck = Callable[[], None]


def env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


MAX_MFA_SPLIT_DEPTH = max(0, env_int("MFA_MAX_SPLIT_DEPTH", 4))


class AlignmentCancelled(RuntimeError):
    pass

MODEL_FILES = {
    "v1": {
        "acoustic": "pretrained_models/acoustic_model_cv19_v1.zip",
        "lexicon": "cv19_val_lexicon_v1.dict",
    },
    "v2": {
        "acoustic": "pretrained_models/acoustic_model_cv19_v2.zip",
        "lexicon": "cv19_val_lexicon_v2.dict",
    },
    "v3": {
        "acoustic": "pretrained_models/acoustic_model_cv19_v3.zip",
        "lexicon": "cv19_val_lexicon_v3.dict",
    },
}
YUE_TSV = "mfa_tutorial_scripts/yue.tsv"

PUNCT_TRANSLATION = str.maketrans({
    "\u3000": " ",
    "\ufeff": "",
})
EMPTY_INTERVAL_LABELS = {"", "<eps>", "<epsilon>", "sil", "sp", "<sil>"}
FORCE_SPN_TOKENS = {"毗"}
TRADITIONAL_TO_SIMPLIFIED = str.maketrans(
    {
        "係": "系",
        "個": "个",
        "當": "当",
        "話": "话",
        "種": "种",
        "眾": "众",
        "經": "经",
        "對": "对",
        "過": "过",
        "開": "开",
        "實": "实",
        "諗": "念",
        "發": "发",
        "會": "会",
        "學": "学",
        "習": "习",
        "應": "应",
        "該": "该",
        "傳": "传",
        "點": "点",
        "聽": "听",
        "較": "较",
        "關": "关",
        "許": "许",
        "無": "无",
        "願": "愿",
        "來": "来",
        "題": "题",
        "雖": "虽",
        "邊": "边",
        "陣": "阵",
        "斷": "断",
        "屬": "属",
        "環": "环",
        "隨": "随",
        "並": "并",
        "動": "动",
        "記": "记",
        "禮": "礼",
        "義": "义",
        "齊": "齐",
        "嚴": "严",
        "壓": "压",
        "條": "条",
        "慮": "虑",
        "擇": "择",
        "認": "认",
        "際": "际",
        "離": "离",
        "變": "变",
        "淨": "净",
        "惡": "恶",
        "惱": "恼",
        "憐": "怜",
        "終": "终",
        "機": "机",
        "聞": "闻",
        "課": "课",
        "導": "导",
        "盡": "尽",
        "丟": "丢",
        "閱": "阅",
        "簡": "简",
        "輪": "轮",
        "迴": "回",
        "細": "细",
        "業": "业",
        "體": "体",
        "歲": "岁",
        "強": "强",
        "辦": "办",
        "穩": "稳",
        "顯": "显",
        "續": "续",
        "寫": "写",
        "書": "书",
        "聲": "声",
        "極": "极",
        "腸": "肠",
        "設": "设",
        "計": "计",
        "寬": "宽",
        "諒": "谅",
        "車": "车",
        "釋": "释",
        "萬": "万",
        "請": "请",
        "勝": "胜",
        "鮮": "鲜",
        "歷": "历",
        "響": "响",
        "將": "将",
        "壞": "坏",
        "猶": "犹",
        "轉": "转",
        "曉": "晓",
        "諸": "诸",
        "寶": "宝",
        "決": "决",
        "夢": "梦",
        "須": "须",
        "嘔": "呕",
        "優": "优",
        "統": "统",
        "團": "团",
        "數": "数",
        "讚": "赞",
        "歎": "叹",
        "資": "资",
        "訊": "讯",
        "煥": "焕",
        "談": "谈",
        "傾": "倾",
        "興": "兴",
        "語": "语",
        "幫": "帮",
        "頭": "头",
        "搖": "摇",
        "懷": "怀",
        "遠": "远",
        "觀": "观",
        "慘": "惨",
        "異": "异",
        "網": "网",
        "捨": "舍",
        "產": "产",
        "獸": "兽",
        "歡": "欢",
        "調": "调",
        "緣": "缘",
        "獵": "猎",
        "貪": "贪",
        "癡": "痴",
        "劇": "剧",
        "絕": "绝",
        "華": "华",
        "證": "证",
        "隻": "只",
        "醫": "医",
        "適": "适",
        "爺": "爷",
        "結": "结",
        "構": "构",
        "驚": "惊",
        "訝": "讶",
        "蠻": "蛮",
        "領": "领",
        "說": "说",
        "錢": "钱",
        "鍾": "钟",
        "價": "价",
        "換": "换",
        "滿": "满",
        "樣": "样",
        "癲": "癫",
        "莊": "庄",
        "輸": "输",
        "撈": "捞",
        "魚": "鱼",
        "飛": "飞",
        "禱": "祷",
        "慚": "惭",
        "責": "责",
        "臉": "脸",
        "謙": "谦",
        "虛": "虚",
        "懼": "惧",
        "暫": "暂",
    }
)


@dataclass
class Subtitle:
    index: int
    start: float
    end: float
    text: str
    align_text: str
    token_start: int = 0
    token_end: int = 0
    coarse_start: float | None = None
    coarse_end: float | None = None
    aligned_start: float | None = None
    aligned_end: float | None = None


@dataclass(frozen=True)
class Interval:
    start: float
    end: float
    label: str


@dataclass(frozen=True)
class TimedToken:
    text: str
    start: float
    end: float


@dataclass(frozen=True)
class AlignmentChunk:
    index: int
    subtitle_start: int
    subtitle_end: int
    token_start: int
    token_end: int
    audio_start: float
    audio_end: float
    wav_path: Path
    lab_path: Path
    textgrid_path: Path


@dataclass(frozen=True)
class PreparedJob:
    subtitles: list[Subtitle]
    tokens: list[str]
    wav_path: Path
    lab_path: Path
    dictionary_path: Path
    config_path: Path
    acoustic_model_path: Path
    textgrid_path: Path
    work_dir: Path
    duration: float
    unknown_tokens: set[str]
    chunks: list[AlignmentChunk]


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.emit_qwen_coarse:
        return emit_qwen_coarse(args)

    if args.check_deps:
        return check_deps()

    if args.batch:
        return run_batch(args)

    if not args.srt or not args.media:
        print("error: INPUT.srt and INPUT media are required unless --batch or --check-deps is used", file=sys.stderr)
        return 2

    output = Path(args.output).expanduser() if args.output else default_output_path(Path(args.srt).expanduser())
    return run_one(
        srt_path=Path(args.srt).expanduser(),
        media_path=Path(args.media).expanduser(),
        output_path=output,
        model_version=args.model_version,
        prepare_only=args.prepare_only,
        clean=args.clean,
        chunk_seconds=args.chunk_seconds,
        qwen_device=args.qwen_device,
        qwen_python=args.qwen_python,
        qwen_asr_chunk_seconds=args.qwen_asr_chunk_seconds,
        coarse_padding=args.coarse_padding,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Align Cantonese SRT subtitles with chenchenzi/HKCantonese_models and Montreal Forced Aligner.",
    )
    parser.add_argument("srt", nargs="?", help="Input .srt file")
    parser.add_argument("media", nargs="?", help="Input .mp3/.wav media file")
    parser.add_argument("-o", "--output", help="Output .srt path. Defaults to <input>_aligned.srt")
    parser.add_argument("--batch", help="Align all paired .srt + .mp3/.wav files in a directory")
    parser.add_argument("--model-version", choices=sorted(MODEL_FILES), default="v1")
    parser.add_argument("--chunk-seconds", type=float, default=30.0, help="Approximate MFA chunk length in seconds")
    parser.add_argument("--qwen-device", default="cpu", help="Device for Qwen coarse timing: auto, cpu, mps, cuda")
    parser.add_argument("--qwen-python", help="Python executable for Qwen coarse timing if the current env lacks Qwen deps")
    parser.add_argument(
        "--qwen-asr-chunk-seconds",
        type=float,
        default=80.0,
        help="Qwen ASR chunk length for coarse timing. Shorter chunks are slower but reduce false text matches.",
    )
    parser.add_argument("--coarse-padding", type=float, default=1.5, help="Seconds to pad Qwen coarse windows")
    parser.add_argument("--prepare-only", action="store_true", help="Prepare corpus/dictionary/work files without running MFA")
    parser.add_argument("--check-deps", action="store_true", help="Check required command-line tools")
    parser.add_argument("--clean", action="store_true", help="Remove per-job work directory after a successful alignment")
    parser.add_argument("--emit-qwen-coarse", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--coarse-srt", help=argparse.SUPPRESS)
    parser.add_argument("--coarse-wav", help=argparse.SUPPRESS)
    parser.add_argument("--coarse-output", help=argparse.SUPPRESS)
    return parser


def check_deps() -> int:
    required = ["ffmpeg", "ffprobe", "mfa"]
    missing = [name for name in required if shutil.which(name) is None]
    if missing:
        print("Missing required command(s): " + ", ".join(missing), file=sys.stderr)
        if "mfa" in missing:
            print(
                "Install MFA with: conda create -n hkcantonese-mfa -c conda-forge montreal-forced-aligner python=3.11",
                file=sys.stderr,
            )
        return 1

    try:
        ensure_mfa_usable()
    except RuntimeError as exc:
        print(f"MFA command is not usable: {exc}", file=sys.stderr)
        return 1

    print("All required commands are available: " + ", ".join(required))
    return 0


def run_batch(args: argparse.Namespace) -> int:
    batch_dir = Path(args.batch).expanduser()
    if not batch_dir.is_dir():
        print(f"error: batch path is not a directory: {batch_dir}", file=sys.stderr)
        return 2

    failures = 0
    pairs = list(find_batch_pairs(batch_dir))
    if not pairs:
        print(f"No .srt + .mp3/.wav pairs found in {batch_dir}")
        return 0

    for srt_path, media_path in pairs:
        output_path = default_output_path(srt_path)
        if output_path.exists():
            print(f"skip existing: {output_path}")
            continue
        print(f"\n==> {srt_path.name} + {media_path.name}")
        result = run_one(
            srt_path=srt_path,
            media_path=media_path,
            output_path=output_path,
            model_version=args.model_version,
            prepare_only=args.prepare_only,
            clean=args.clean,
            chunk_seconds=args.chunk_seconds,
            qwen_device=args.qwen_device,
            qwen_python=args.qwen_python,
            qwen_asr_chunk_seconds=args.qwen_asr_chunk_seconds,
            coarse_padding=args.coarse_padding,
        )
        if result != 0:
            failures += 1

    return 1 if failures else 0


def find_batch_pairs(directory: Path) -> Iterable[tuple[Path, Path]]:
    media_extensions = [".mp3", ".wav"]
    for srt_path in sorted(directory.glob("*.srt")):
        if srt_path.stem.endswith("_aligned"):
            continue
        for ext in media_extensions:
            media_path = srt_path.with_suffix(ext)
            if media_path.exists():
                yield srt_path, media_path
                break


def run_one(
    srt_path: Path,
    media_path: Path,
    output_path: Path,
    model_version: str,
    prepare_only: bool,
    clean: bool,
    chunk_seconds: float,
    qwen_device: str,
    qwen_python: str | None,
    qwen_asr_chunk_seconds: float,
    coarse_padding: float,
    cancel_check: CancelCheck | None = None,
    work_dir_override: Path | None = None,
) -> int:
    try:
        check_cancelled(cancel_check)
        prepared = prepare_job(
            srt_path,
            media_path,
            model_version,
            chunk_seconds,
            qwen_device,
            qwen_python,
            qwen_asr_chunk_seconds,
            coarse_padding,
            cancel_check,
            work_dir_override,
        )
    except AlignmentCancelled:
        raise
    except Exception as exc:
        print(f"prepare failed: {exc}", file=sys.stderr)
        return 1

    print(f"subtitles: {len(prepared.subtitles)}")
    print(f"tokens: {len(prepared.tokens)}")
    print(f"duration: {format_duration(prepared.duration)}")
    print(f"work dir: {prepared.work_dir}")
    print(f"lab: {prepared.lab_path}")
    print(f"dictionary: {prepared.dictionary_path}")
    print(f"chunks: {len(prepared.chunks)}")
    if prepared.unknown_tokens:
        preview = " ".join(sorted(prepared.unknown_tokens)[:40])
        print(f"unknown tokens mapped to spn: {len(prepared.unknown_tokens)} ({preview})")

    if prepare_only:
        check_cancelled(cancel_check)
        validate_prepared_job(prepared)
        print("prepare-only complete")
        return 0

    mfa_path = shutil.which("mfa")
    if mfa_path is None:
        print("error: mfa command not found. Run --check-deps for installation guidance.", file=sys.stderr)
        return 1
    try:
        ensure_mfa_usable()
    except RuntimeError as exc:
        print(f"error: mfa command is not usable: {exc}", file=sys.stderr)
        return 1

    try:
        check_cancelled(cancel_check)
        intervals = run_mfa_chunks(prepared, cancel_check)
        check_cancelled(cancel_check)
        apply_intervals(prepared.subtitles, prepared.tokens, intervals, prepared.duration)
        enforce_monotonic(prepared.subtitles, prepared.duration)

        output_path.parent.mkdir(parents=True, exist_ok=True)
        write_srt(prepared.subtitles, output_path)
    except AlignmentCancelled:
        raise
    except Exception as exc:
        print(f"alignment failed: {exc}", file=sys.stderr)
        return 1

    print(f"wrote: {output_path}")
    if clean:
        shutil.rmtree(prepared.work_dir, ignore_errors=True)
    return 0


def prepare_job(
    srt_path: Path,
    media_path: Path,
    model_version: str,
    chunk_seconds: float,
    qwen_device: str,
    qwen_python: str | None,
    qwen_asr_chunk_seconds: float,
    coarse_padding: float,
    cancel_check: CancelCheck | None = None,
    work_dir_override: Path | None = None,
) -> PreparedJob:
    check_cancelled(cancel_check)
    require_file(srt_path, ".srt")
    if not media_path.exists():
        raise FileNotFoundError(media_path)
    if media_path.suffix.lower() not in {".mp3", ".wav"}:
        raise ValueError("media must be .mp3 or .wav")
    require_binary("ffmpeg")
    require_binary("ffprobe")

    subtitles = parse_srt(srt_path)
    if not subtitles:
        raise ValueError("SRT contains no usable subtitle entries")

    tokens: list[str] = []
    for subtitle in subtitles:
        subtitle_tokens = tokenize_text(subtitle.align_text)
        if not subtitle_tokens:
            raise ValueError(f"subtitle {subtitle.index} has no alignable text")
        subtitle.token_start = len(tokens)
        tokens.extend(subtitle_tokens)
        subtitle.token_end = len(tokens)

    work_dir = work_dir_override if work_dir_override is not None else job_work_dir(srt_path, media_path, model_version)
    work_dir.mkdir(parents=True, exist_ok=True)
    coarse_srt_path = work_dir / "input.srt"
    wav_path = work_dir / "audio_16k_mono.wav"
    lab_path = work_dir / "transcript.lab"
    dictionary_path = work_dir / "dictionary.dict"
    config_path = work_dir / "mfa_align_config.yaml"
    textgrid_path = work_dir / "aligned.TextGrid"

    if not coarse_srt_path.exists() or coarse_srt_path.read_bytes() != srt_path.read_bytes():
        shutil.copyfile(srt_path, coarse_srt_path)
    convert_to_wav(media_path, wav_path, cancel_check)
    check_cancelled(cancel_check)
    duration = probe_duration(wav_path)
    if duration <= 0:
        raise ValueError("could not determine media duration")

    coarse_cache_path = work_dir / f"qwen_coarse_subtitles_{COARSE_CACHE_VERSION}_{cache_key_seconds(qwen_asr_chunk_seconds)}.json"
    if coarse_cache_path.exists() and qwen_timed_cache_needs_refresh(work_dir, qwen_asr_chunk_seconds):
        print("qwen cached timings contain out-of-order tokens; refreshing coarse cache")
        coarse_cache_path.unlink()
    if coarse_cache_path.exists():
        try:
            apply_qwen_coarse_json(subtitles, coarse_cache_path, duration)
            validate_qwen_coarse_times(subtitles, duration)
            known = sum(1 for subtitle in subtitles if subtitle.coarse_start is not None and subtitle.coarse_end is not None)
            print(f"qwen coarse timings loaded from cache: {known}/{len(subtitles)} subtitles")
        except Exception as exc:
            print(f"qwen coarse cache is invalid; regenerating: {exc}")
            clear_qwen_coarse_times(subtitles)
            coarse_cache_path.unlink(missing_ok=True)
    if not coarse_cache_path.exists():
        try:
            assign_qwen_coarse_times(
                subtitles,
                wav_path,
                work_dir,
                duration,
                qwen_device,
                qwen_asr_chunk_seconds,
                cancel_check,
            )
            validate_qwen_coarse_times(subtitles, duration)
            write_qwen_coarse_json(subtitles, coarse_cache_path)
            known = sum(1 for subtitle in subtitles if subtitle.coarse_start is not None and subtitle.coarse_end is not None)
            print(f"qwen coarse timings: {known}/{len(subtitles)} subtitles")
        except AlignmentCancelled:
            raise
        except Exception as exc:
            print(f"qwen coarse timing in current env failed: {exc}")
            assign_qwen_coarse_times_external(
                subtitles,
                coarse_srt_path,
                wav_path,
                work_dir,
                duration,
                qwen_device,
                qwen_python,
                qwen_asr_chunk_seconds,
                coarse_cache_path,
                cancel_check,
            )
            validate_qwen_coarse_times(subtitles, duration)
            known = sum(1 for subtitle in subtitles if subtitle.coarse_start is not None and subtitle.coarse_end is not None)
            print(f"qwen coarse timings: {known}/{len(subtitles)} subtitles")

    check_cancelled(cancel_check)
    print("mfa prepare: writing transcript and config", flush=True)
    lab_path.write_text(" ".join(tokens) + "\n", encoding="utf-8")
    write_mfa_config(config_path)
    print("mfa prepare: loading acoustic model and lexicons", flush=True)
    acoustic_model_path, source_lexicon_path, yue_tsv_path = ensure_resources(model_version)
    official_words = read_lexicon_words(source_lexicon_path)
    required_yue_words = {
        token.lower()
        for token in tokens
        if token.lower() not in official_words and token.lower() not in FORCE_SPN_TOKENS
    }
    print(
        f"mfa prepare: resolving pronunciations for {len(required_yue_words)} words not in the official lexicon",
        flush=True,
    )
    yue_prons = read_yue_tsv(yue_tsv_path, required_yue_words)
    print(f"mfa prepare: found pronunciations for {len(yue_prons)} words", flush=True)
    print("mfa prepare: writing job dictionary", flush=True)
    unknown_tokens = write_job_dictionary(tokens, source_lexicon_path, official_words, yue_prons, dictionary_path)
    chunks = build_chunks(subtitles, tokens, duration, work_dir, chunk_seconds, coarse_padding)
    print(f"mfa prepare: extracting {len(chunks)} audio chunks", flush=True)
    for position, chunk in enumerate(chunks, start=1):
        check_cancelled(cancel_check)
        print(f"mfa prepare: audio chunk {position}/{len(chunks)}", flush=True)
        write_chunk_files(chunk, tokens, wav_path, cancel_check)
    print("mfa prepare: complete", flush=True)

    return PreparedJob(
        subtitles=subtitles,
        tokens=tokens,
        wav_path=wav_path,
        lab_path=lab_path,
        dictionary_path=dictionary_path,
        config_path=config_path,
        acoustic_model_path=acoustic_model_path,
        textgrid_path=textgrid_path,
        work_dir=work_dir,
        duration=duration,
        unknown_tokens=unknown_tokens,
        chunks=chunks,
    )


def validate_prepared_job(job: PreparedJob) -> None:
    for subtitle in job.subtitles:
        if subtitle.token_start >= subtitle.token_end:
            raise ValueError(f"subtitle {subtitle.index} has an empty token span")
    for path in (job.wav_path, job.lab_path, job.dictionary_path, job.config_path, job.acoustic_model_path):
        if not path.exists():
            raise FileNotFoundError(path)
    if not job.chunks:
        raise ValueError("no alignment chunks generated")
    for chunk in job.chunks:
        for path in (chunk.wav_path, chunk.lab_path):
            if not path.exists():
                raise FileNotFoundError(path)


def require_file(path: Path, suffix: str) -> None:
    if not path.exists():
        raise FileNotFoundError(path)
    if path.suffix.lower() != suffix:
        raise ValueError(f"expected {suffix}: {path}")


def require_binary(name: str) -> None:
    if shutil.which(name) is None:
        raise FileNotFoundError(f"required command not found: {name}")


def ensure_mfa_usable() -> None:
    if shutil.which("mfa") is None:
        raise RuntimeError("mfa executable was not found")
    try:
        version = importlib.metadata.version("montreal-forced-aligner")
    except importlib.metadata.PackageNotFoundError as exc:
        raise RuntimeError("montreal-forced-aligner package metadata was not found") from exc
    print(f"mfa ready: {version}", flush=True)


def check_cancelled(cancel_check: CancelCheck | None) -> None:
    if cancel_check is not None:
        cancel_check()


def terminate_process(process: subprocess.Popen[object]) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def run_cancellable_command(
    command: list[str],
    cancel_check: CancelCheck | None = None,
    progress_label: str | None = None,
) -> None:
    check_cancelled(cancel_check)
    process: subprocess.Popen[object] = subprocess.Popen(command)
    started = time.monotonic()
    next_progress = started + 30.0
    try:
        while True:
            returncode = process.poll()
            if returncode is not None:
                if returncode != 0:
                    raise subprocess.CalledProcessError(returncode, command)
                return
            check_cancelled(cancel_check)
            now = time.monotonic()
            if progress_label is not None and now >= next_progress:
                print(f"{progress_label}: still running ({now - started:.0f}s)", flush=True)
                next_progress = now + 30.0
            time.sleep(0.5)
    except AlignmentCancelled:
        terminate_process(process)
        raise


def parse_srt(path: Path) -> list[Subtitle]:
    raw = path.read_text(encoding="utf-8-sig")
    raw = raw.replace("\r\n", "\n").replace("\r", "\n")
    blocks = [block for block in re.split(r"\n{2,}", raw) if block.strip()]
    subtitles: list[Subtitle] = []

    for fallback_index, block in enumerate(blocks, start=1):
        lines = block.strip("\n").split("\n")
        if len(lines) < 2:
            continue

        index = fallback_index
        time_line_pos = 0
        if re.fullmatch(r"\d+", lines[0].strip()) and len(lines) >= 3:
            index = int(lines[0].strip())
            time_line_pos = 1

        if "-->" not in lines[time_line_pos]:
            continue

        start_text, end_text = [part.strip() for part in lines[time_line_pos].split("-->", 1)]
        text = "\n".join(lines[time_line_pos + 1 :]).strip("\n")
        align_text = next((line.strip() for line in text.split("\n") if line.strip()), "")
        subtitles.append(
            Subtitle(
                index=index,
                start=parse_srt_time(start_text),
                end=parse_srt_time(end_text),
                text=text,
                align_text=align_text,
            )
        )

    return subtitles


def parse_srt_time(value: str) -> float:
    match = re.match(r"(\d{2,}):(\d{2}):(\d{2})[,.](\d{3})", value)
    if not match:
        raise ValueError(f"invalid SRT timestamp: {value}")
    hours, minutes, seconds, millis = (int(part) for part in match.groups())
    return hours * 3600 + minutes * 60 + seconds + millis / 1000.0


def format_srt_time(seconds: float) -> str:
    millis_total = max(0, int(round(seconds * 1000)))
    hours, rem = divmod(millis_total, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def write_srt(subtitles: list[Subtitle], path: Path) -> None:
    lines: list[str] = []
    for output_index, subtitle in enumerate(subtitles, start=1):
        start = subtitle.aligned_start if subtitle.aligned_start is not None else subtitle.start
        end = subtitle.aligned_end if subtitle.aligned_end is not None else subtitle.end
        lines.append(str(output_index))
        lines.append(f"{format_srt_time(start)} --> {format_srt_time(end)}")
        lines.extend(subtitle.text.split("\n"))
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def tokenize_text(text: str) -> list[str]:
    text = html.unescape(text).translate(PUNCT_TRANSLATION)
    tokens: list[str] = []
    buffer: list[str] = []

    def flush_buffer() -> None:
        if buffer:
            tokens.append("".join(buffer).lower())
            buffer.clear()

    for char in text:
        if is_cjk(char):
            flush_buffer()
            tokens.append(char)
        elif char.isascii() and (char.isalpha() or char.isdigit()):
            buffer.append(char)
        elif char in {"'", "-", "_"} and buffer:
            buffer.append(char)
        else:
            flush_buffer()

    flush_buffer()
    return tokens


def is_cjk(char: str) -> bool:
    if not char.strip():
        return False
    codepoint = ord(char)
    if 0x3400 <= codepoint <= 0x9FFF:
        return True
    if 0x20000 <= codepoint <= 0x2EBEF:
        return True
    return "CJK UNIFIED IDEOGRAPH" in unicodedata.name(char, "")


def convert_to_wav(input_path: Path, output_path: Path, cancel_check: CancelCheck | None = None) -> None:
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(input_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-f",
        "wav",
        str(output_path),
    ]
    run_cancellable_command(command, cancel_check)


def extract_audio_segment(
    input_path: Path,
    output_path: Path,
    start: float,
    end: float,
    cancel_check: CancelCheck | None = None,
) -> None:
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-ss",
        f"{start:.3f}",
        "-to",
        f"{end:.3f}",
        "-i",
        str(input_path),
        "-ac",
        "1",
        "-ar",
        "16000",
        "-f",
        "wav",
        str(output_path),
    ]
    run_cancellable_command(command, cancel_check)


def probe_duration(path: Path) -> float:
    command = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=nw=1:nk=1",
        str(path),
    ]
    result = subprocess.run(command, check=True, capture_output=True, text=True)
    return float(result.stdout.strip())


def assign_qwen_coarse_times(
    subtitles: list[Subtitle],
    wav_path: Path,
    work_dir: Path,
    duration: float,
    requested_device: str,
    asr_chunk_seconds: float,
    cancel_check: CancelCheck | None = None,
) -> None:
    check_cancelled(cancel_check)
    models_dir = qwen_models_dir()

    def progress(message: str, value: float) -> None:
        print(f"qwen coarse: {message}")

    asr_model_path = ensure_qwen_model(ASR_REPO, models_dir, progress, 0.0, 0.1)
    aligner_model_path = ensure_qwen_model(ALIGNER_REPO, models_dir, progress, 0.1, 0.2)
    device, dtype = select_qwen_device(requested_device)
    print(f"qwen coarse device: {device}; dtype: {dtype}")
    timed_tokens_cache = work_dir / f"qwen_timed_tokens_{cache_key_seconds(asr_chunk_seconds)}.json"
    if timed_tokens_cache.exists():
        timed_tokens = read_qwen_timed_tokens(timed_tokens_cache)
        if qwen_timed_tokens_are_monotonic(timed_tokens):
            timed_tokens = clean_qwen_timed_tokens(timed_tokens, duration)
            print(f"qwen timed tokens loaded from cache: {len(timed_tokens)}")
        else:
            print("qwen timed token cache is out of order; regenerating")
            timed_tokens_cache.unlink()
            timed_tokens = []
    else:
        timed_tokens = []
    if not timed_tokens:
        timed_tokens = run_qwen_asr_with_timestamps(
            wav_path=wav_path,
            asr_model_path=asr_model_path,
            aligner_model_path=aligner_model_path,
            language="Cantonese",
            device=device,
            dtype=dtype,
            work_dir=work_dir,
            duration=duration,
            chunk_seconds=asr_chunk_seconds,
            progress=progress,
            cancel_check=cancel_check,
        )
        timed_tokens = clean_qwen_timed_tokens(timed_tokens, duration)
        write_qwen_timed_tokens(timed_tokens, timed_tokens_cache)
    if not timed_tokens:
        raise RuntimeError("Qwen ASR returned no timed tokens")
    assign_qwen_coarse_times_from_tokens_window(subtitles, timed_tokens, duration)


def qwen_models_dir() -> Path:
    configured = os.environ.get("QWEN_MODELS_ROOT") or os.environ.get("QWEN_HELPER_MODELS_ROOT")
    if configured:
        return Path(configured).expanduser()
    return CACHE / "models"


def assign_qwen_coarse_times_external(
    subtitles: list[Subtitle],
    srt_path: Path,
    wav_path: Path,
    work_dir: Path,
    duration: float,
    qwen_device: str,
    qwen_python: str | None,
    qwen_asr_chunk_seconds: float,
    output_path: Path,
    cancel_check: CancelCheck | None = None,
) -> None:
    python_path = find_qwen_python(qwen_python)
    command = [
        python_path,
        str(Path(__file__).resolve()),
        "--emit-qwen-coarse",
        "--coarse-srt",
        str(srt_path),
        "--coarse-wav",
        str(wav_path),
        "--coarse-output",
        str(output_path),
        "--qwen-device",
        qwen_device,
        "--qwen-asr-chunk-seconds",
        str(qwen_asr_chunk_seconds),
    ]
    print("run qwen coarse helper: " + " ".join(command))
    run_cancellable_command(command, cancel_check)
    apply_qwen_coarse_json(subtitles, output_path, duration)


def emit_qwen_coarse(args: argparse.Namespace) -> int:
    if not args.coarse_srt or not args.coarse_wav or not args.coarse_output:
        print("error: --emit-qwen-coarse requires --coarse-srt, --coarse-wav and --coarse-output", file=sys.stderr)
        return 2

    srt_path = Path(args.coarse_srt).expanduser()
    wav_path = Path(args.coarse_wav).expanduser()
    output_path = Path(args.coarse_output).expanduser()
    subtitles = parse_srt(srt_path)
    if not subtitles:
        print(f"error: no subtitles found in {srt_path}", file=sys.stderr)
        return 2
    duration = probe_duration(wav_path)
    work_dir = output_path.parent
    work_dir.mkdir(parents=True, exist_ok=True)
    assign_qwen_coarse_times(subtitles, wav_path, work_dir, duration, args.qwen_device, args.qwen_asr_chunk_seconds)
    write_qwen_coarse_json(subtitles, output_path)
    return 0


def write_qwen_coarse_json(subtitles: list[Subtitle], path: Path) -> None:
    payload = [
        {
            "index": subtitle.index,
            "start": subtitle.coarse_start,
            "end": subtitle.coarse_end,
        }
        for subtitle in subtitles
    ]
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def apply_qwen_coarse_json(subtitles: list[Subtitle], path: Path, duration: float) -> None:
    if not path.exists():
        raise FileNotFoundError(f"Qwen coarse helper did not write {path}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, list) or len(payload) != len(subtitles):
        raise ValueError(f"Qwen coarse helper returned {len(payload) if isinstance(payload, list) else 'invalid'} entries")

    for subtitle, item in zip(subtitles, payload):
        if not isinstance(item, dict):
            raise ValueError("Qwen coarse helper returned invalid entry")
        start = item.get("start")
        end = item.get("end")
        if start is None or end is None:
            continue
        subtitle.coarse_start = clamp(float(start), 0.0, duration)
        subtitle.coarse_end = clamp(float(end), subtitle.coarse_start, duration)
    repair_coarse_times(subtitles, duration)


def clear_qwen_coarse_times(subtitles: list[Subtitle]) -> None:
    for subtitle in subtitles:
        subtitle.coarse_start = None
        subtitle.coarse_end = None


def validate_qwen_coarse_times(subtitles: list[Subtitle], duration: float) -> None:
    if not subtitles:
        raise RuntimeError("Qwen coarse timing returned no subtitles")

    missing = [subtitle.index for subtitle in subtitles if subtitle.coarse_start is None or subtitle.coarse_end is None]
    if missing:
        sample = ", ".join(str(index) for index in missing[:8])
        raise RuntimeError(f"Qwen coarse timing missed {len(missing)} subtitles: {sample}")

    previous_end = 0.0
    overlaps = 0
    for subtitle in subtitles:
        start = float(subtitle.coarse_start or 0.0)
        end = float(subtitle.coarse_end or start)
        if start < -0.001 or end > duration + 0.001 or end + 0.001 < start:
            raise RuntimeError(f"Qwen coarse timing is out of media bounds at subtitle {subtitle.index}")
        if start + 0.25 < previous_end:
            overlaps += 1
        previous_end = max(previous_end, end)
    if overlaps > max(3, len(subtitles) // 25):
        raise RuntimeError(f"Qwen coarse timing is not monotonic enough: {overlaps} subtitle overlaps")

    window_size = min(20, len(subtitles))
    if window_size < 4:
        return
    for offset in range(0, len(subtitles) - window_size + 1):
        window = subtitles[offset : offset + window_size]
        start = float(window[0].coarse_start or 0.0)
        end = float(window[-1].coarse_end or start)
        span = max(0.001, end - start)
        chars = sum(max(1, len(normalize_for_match(subtitle.align_text))) for subtitle in window)
        if chars / span > 35.0:
            first = window[0].index
            last = window[-1].index
            raise RuntimeError(
                f"Qwen coarse timing is implausibly dense at subtitles {first}-{last}: "
                f"{chars} text chars in {span:.2f}s"
            )


def find_qwen_python(requested: str | None) -> str:
    candidates: list[str] = []
    if requested:
        candidates.append(str(Path(requested).expanduser()))
    candidates.extend(
        [
            "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3",
            "/opt/homebrew/bin/python3",
            "/usr/local/bin/python3",
            shutil.which("python3") or "",
            sys.executable,
        ]
    )

    seen: set[str] = set()
    failures: list[str] = []
    for candidate in candidates:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        if not Path(candidate).exists():
            failures.append(f"{candidate}: not found")
            continue
        check = subprocess.run(
            [candidate, "-c", "import torch, qwen_asr, modelscope; print('ok')"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if check.returncode == 0:
            return candidate
        detail = (check.stderr or check.stdout).strip().splitlines()
        failures.append(f"{candidate}: {detail[-1] if detail else 'import check failed'}")

    raise RuntimeError("no Python with Qwen dependencies found; tried " + "; ".join(failures))


def ensure_qwen_model(
    repo_id: str,
    models_dir: Path,
    progress: Progress,
    start_progress: float,
    end_progress: float,
) -> Path:
    target = models_dir / repo_id.split("/")[-1]
    if (target / "config.json").exists():
        progress(f"模型已存在：{target.name}", start_progress)
        return target

    if os.environ.get("ALIGNMENT_PREPARE") != "1":
        raise FileNotFoundError(f"先准备粤语模型 {repo_id}")
    models_dir.mkdir(parents=True, exist_ok=True)
    progress(f"ModelScope 下载 {repo_id}", start_progress)
    try:
        from modelscope import snapshot_download
    except ImportError as exc:
        raise RuntimeError("缺少 modelscope。请运行 pip install -r requirements.txt。") from exc

    snapshot_download(repo_id, local_dir=str(target))
    if not (target / "config.json").exists():
        raise RuntimeError(f"模型不完整 {target.name}")
    progress(f"模型已下载到 {target}", end_progress)
    return target


def select_qwen_device(requested: str) -> tuple[str, object]:
    try:
        import torch
    except ImportError as exc:
        raise RuntimeError("缺少 torch。请运行 pip install -r requirements.txt。") from exc
    configure_torch_for_cpu_qemu(torch)

    wanted = requested.lower().strip()
    if wanted == "auto":
        if torch.cuda.is_available():
            wanted = "cuda"
        elif getattr(torch.backends, "mps", None) is not None and torch.backends.mps.is_available():
            wanted = "mps"
        else:
            wanted = "cpu"

    if wanted.startswith("cuda"):
        return ("cuda:0" if wanted == "cuda" else wanted, torch.bfloat16)
    if wanted == "mps":
        return "mps", torch.float16
    if wanted == "cpu":
        return "cpu", torch.float32
    raise ValueError(f"Unsupported device: {requested}")


def configure_torch_for_cpu_qemu(torch_module: object) -> None:
    try:
        torch_module.set_num_threads(1)
    except Exception:
        pass
    try:
        torch_module.set_num_interop_threads(1)
    except Exception:
        pass
    try:
        torch_module.backends.mkldnn.enabled = False
    except Exception:
        pass


def model_kwargs_for_qwen_device(device: str, dtype: object) -> dict:
    if device.startswith("cuda"):
        return {"dtype": dtype, "device_map": device}
    return {"dtype": dtype}


def move_qwen_wrapper_to_device(wrapper: object, device: str) -> None:
    if device == "cpu" or device.startswith("cuda"):
        return
    model = getattr(wrapper, "model", None)
    if model is not None and hasattr(model, "to"):
        model.to(device)


def run_qwen_asr_with_timestamps(
    wav_path: Path,
    asr_model_path: Path,
    aligner_model_path: Path,
    language: str,
    device: str,
    dtype: object,
    work_dir: Path,
    duration: float,
    chunk_seconds: float,
    progress: Progress,
    cancel_check: CancelCheck | None = None,
) -> list[TimedToken]:
    check_cancelled(cancel_check)
    try:
        import torch

        configure_torch_for_cpu_qemu(torch)
    except ImportError:
        pass
    try:
        from qwen_asr import Qwen3ASRModel
    except ImportError as exc:
        raise RuntimeError("缺少 qwen-asr。请运行 pip install -r requirements.txt。") from exc

    kwargs = model_kwargs_for_qwen_device(device, dtype)
    forced_kwargs = {"dtype": dtype, "device_map": device} if device.startswith("cuda") else {"dtype": dtype}
    progress("加载 ASR 模型", 0.34)
    model = Qwen3ASRModel.from_pretrained(
        str(asr_model_path),
        max_inference_batch_size=1,
        max_new_tokens=4096,
        forced_aligner=str(aligner_model_path),
        forced_aligner_kwargs=forced_kwargs,
        **kwargs,
    )
    move_qwen_wrapper_to_device(model, device)
    progress("ASR 模型加载完成", 0.345)

    ranges = qwen_asr_chunk_ranges(duration, chunk_seconds)
    tokens: list[TimedToken] = []
    qwen_work_dir = work_dir / "qwen_asr"
    qwen_work_dir.mkdir(parents=True, exist_ok=True)
    for index, (start, end) in enumerate(ranges, start=1):
        check_cancelled(cancel_check)
        chunk_progress = 0.35 + 0.04 * ((index - 1) / max(1, len(ranges)))
        progress(f"ASR 第 {index}/{len(ranges)} 段：{format_duration(start)} - {format_duration(end)}", chunk_progress)
        audio_input = str(wav_path)
        if len(ranges) > 1:
            chunk_path = qwen_work_dir / f"asr_chunk_{index:04d}.wav"
            extract_audio_segment(wav_path, chunk_path, start, end, cancel_check)
            audio_input = str(chunk_path)

        check_cancelled(cancel_check)
        results = model.transcribe(audio=audio_input, language=language, return_time_stamps=True)
        check_cancelled(cancel_check)
        progress(
            f"ASR 第 {index}/{len(ranges)} 段返回：{summarize_qwen_asr_results(results)}",
            min(0.389, chunk_progress + 0.02),
        )
        if results:
            chunk_tokens = extract_qwen_timed_tokens(results[0])
            tokens.extend(offset_and_trim_timed_tokens(chunk_tokens, start, end))
            progress(
                f"ASR 第 {index}/{len(ranges)} 段完成：{len(chunk_tokens)} 个 token",
                0.35 + 0.04 * (index / max(1, len(ranges))),
            )
        else:
            progress(f"ASR 第 {index}/{len(ranges)} 段没有返回结果", 0.35 + 0.04 * (index / max(1, len(ranges))))
    return tokens


def qwen_asr_chunk_ranges(duration: float, chunk_seconds: float) -> list[tuple[float, float]]:
    max_seconds = clamp(chunk_seconds, 30.0, MAX_ALIGN_SECONDS)
    if duration <= max_seconds:
        return [(0.0, duration)]
    ranges: list[tuple[float, float]] = []
    cursor = 0.0
    while cursor < duration:
        end = min(duration, cursor + max_seconds)
        ranges.append((cursor, end))
        cursor = end
    return ranges


def summarize_qwen_asr_results(results: object) -> str:
    if not results:
        return "空结果"
    try:
        first = results[0]
    except (TypeError, IndexError, KeyError):
        first = results
    parts = [type(first).__name__]
    if isinstance(first, dict):
        parts.append("keys=" + ",".join(str(key) for key in list(first.keys())[:8]))
    else:
        attrs = [
            name
            for name in ("text", "time_stamps", "timestamps", "segments", "words")
            if getattr(first, name, None) is not None
        ]
        if attrs:
            parts.append("attrs=" + ",".join(attrs))
    return "；".join(parts)


def offset_and_trim_timed_tokens(tokens: list[TimedToken], offset: float, chunk_end: float) -> list[TimedToken]:
    chunk_duration = max(0.0, chunk_end - offset)
    trimmed: list[TimedToken] = []
    for token in tokens:
        if not token.text:
            continue
        local_start = float(token.start)
        local_end = max(float(token.end), local_start + 0.001)
        if local_end <= -0.05 or local_start >= chunk_duration - 0.001:
            continue
        start = clamp(offset + local_start, offset, chunk_end)
        end = clamp(offset + local_end, start + 0.001, chunk_end)
        trimmed.append(TimedToken(token.text, start, end))
    return trimmed


def clean_qwen_timed_tokens(tokens: list[TimedToken], duration: float) -> list[TimedToken]:
    cleaned: list[TimedToken] = []
    for token in sorted(tokens, key=lambda item: (item.start, item.end, item.text)):
        if not token.text:
            continue
        start = clamp(float(token.start), 0.0, duration)
        end = clamp(max(float(token.end), start + 0.001), start + 0.001, duration)
        if cleaned:
            previous = cleaned[-1]
            if token.text == previous.text and abs(start - previous.start) < 0.01 and abs(end - previous.end) < 0.01:
                continue
        cleaned.append(TimedToken(token.text, start, end))
    return cleaned


def qwen_timed_tokens_are_monotonic(tokens: list[TimedToken]) -> bool:
    previous_start = -1.0
    for token in tokens:
        if token.start + 0.001 < previous_start:
            return False
        previous_start = max(previous_start, token.start)
    return True


def qwen_timed_cache_needs_refresh(work_dir: Path, asr_chunk_seconds: float) -> bool:
    timed_tokens_cache = work_dir / f"qwen_timed_tokens_{cache_key_seconds(asr_chunk_seconds)}.json"
    if not timed_tokens_cache.exists():
        return False
    try:
        return not qwen_timed_tokens_are_monotonic(read_qwen_timed_tokens(timed_tokens_cache))
    except Exception:
        return True


def extract_qwen_timed_tokens(result: object) -> list[TimedToken]:
    candidates = []
    for attr in ("time_stamps", "timestamps", "segments", "words"):
        value = getattr(result, attr, None)
        if value:
            candidates.append(value)
    if isinstance(result, dict):
        for key in ("time_stamps", "timestamps", "segments", "words"):
            if result.get(key):
                candidates.append(result[key])

    tokens: list[TimedToken] = []
    for candidate in candidates:
        tokens.extend(tokens_from_unknown(candidate))
        if tokens:
            return tokens
    return []


def tokens_from_unknown(value: object) -> list[TimedToken]:
    if isinstance(value, str):
        return []
    if isinstance(value, dict):
        maybe = token_from_mapping(value)
        if maybe:
            return [maybe]
        out: list[TimedToken] = []
        for nested in value.values():
            out.extend(tokens_from_unknown(nested))
        return out
    if isinstance(value, Iterable):
        out = []
        for item in value:
            out.extend(tokens_from_unknown(item))
        return out
    maybe = token_from_object(value)
    if maybe:
        return [maybe]
    return []


def token_from_mapping(data: dict) -> Optional[TimedToken]:
    text = data.get("text") or data.get("word") or data.get("token")
    start = data.get("start_time", data.get("start", data.get("begin")))
    end = data.get("end_time", data.get("end", data.get("finish")))
    if text is None or start is None or end is None:
        return None
    try:
        return TimedToken(str(text), float(start), float(end))
    except (TypeError, ValueError):
        return None


def token_from_object(value: object) -> Optional[TimedToken]:
    text = getattr(value, "text", None)
    start = getattr(value, "start_time", None)
    end = getattr(value, "end_time", None)
    if text is None or start is None or end is None:
        return None
    try:
        return TimedToken(str(text), float(start), float(end))
    except (TypeError, ValueError):
        return None


def assign_qwen_coarse_times_from_tokens_window(
    subtitles: list[Subtitle],
    timed_tokens: list[TimedToken],
    duration: float,
) -> None:
    stream, spans = timed_token_char_stream(timed_tokens)
    cursor = 0
    for subtitle in subtitles:
        norm = normalize_for_match(subtitle.align_text)
        if not norm:
            continue
        match = find_text_span(stream, norm, cursor)
        if match is None:
            continue
        start_pos, end_pos = match
        subtitle.coarse_start = clamp(spans[start_pos][0], 0.0, duration)
        subtitle.coarse_end = clamp(spans[end_pos - 1][1], 0.0, duration)
        cursor = max(cursor + 1, end_pos)

    repair_coarse_times(subtitles, duration)


def normalize_for_match(text: str) -> str:
    chars: list[str] = []
    for char in text.translate(TRADITIONAL_TO_SIMPLIFIED).lower():
        if char == "'":
            chars.append(char)
            continue
        code = ord(char)
        if 0x3400 <= code <= 0x9FFF or 0xF900 <= code <= 0xFAFF or char.isalnum():
            chars.append(char)
    return "".join(chars)


def timed_token_char_stream(tokens: list[TimedToken]) -> tuple[str, list[tuple[float, float]]]:
    text_parts: list[str] = []
    spans: list[tuple[float, float]] = []
    for token in tokens:
        norm = normalize_for_match(token.text)
        if not norm:
            continue
        token_len = len(norm)
        token_duration = max(0.001, token.end - token.start)
        for i, char in enumerate(norm):
            char_start = token.start + token_duration * (i / token_len)
            char_end = token.start + token_duration * ((i + 1) / token_len)
            text_parts.append(char)
            spans.append((char_start, char_end))
    return "".join(text_parts), spans


def repair_coarse_times(subtitles: list[Subtitle], duration: float) -> None:
    known = [i for i, sub in enumerate(subtitles) if sub.coarse_start is not None and sub.coarse_end is not None]
    if not known:
        raise RuntimeError("Qwen coarse timing matched no subtitles")

    if known[0] > 0:
        fill_coarse_span(subtitles, 0, known[0], 0.0, subtitles[known[0]].coarse_start or 0.0)
    for left, right in zip(known, known[1:]):
        if right > left + 1:
            fill_coarse_span(
                subtitles,
                left + 1,
                right,
                subtitles[left].coarse_end or 0.0,
                subtitles[right].coarse_start or subtitles[left].coarse_end or 0.0,
            )
    if known[-1] < len(subtitles) - 1:
        fill_coarse_span(subtitles, known[-1] + 1, len(subtitles), subtitles[known[-1]].coarse_end or 0.0, duration)

    previous_end = 0.0
    for subtitle in subtitles:
        raw_start = subtitle.coarse_start if subtitle.coarse_start is not None else previous_end
        raw_end = subtitle.coarse_end if subtitle.coarse_end is not None else raw_start + 0.5
        start = clamp(max(raw_start, previous_end), 0.0, duration)
        end = clamp(max(raw_end, start + 0.03), start + 0.03, duration)
        subtitle.coarse_start = start
        subtitle.coarse_end = end
        previous_end = end


def fill_coarse_span(subtitles: list[Subtitle], start_index: int, end_index: int, start_time: float, end_time: float) -> None:
    if start_index >= end_index:
        return
    weights = [max(1, len(normalize_for_match(subtitle.align_text))) for subtitle in subtitles[start_index:end_index]]
    total = sum(weights)
    cursor = start_time
    span = max(0.03 * len(weights), end_time - start_time)
    for subtitle, weight in zip(subtitles[start_index:end_index], weights):
        segment = span * (weight / max(1, total))
        subtitle.coarse_start = cursor
        subtitle.coarse_end = cursor + segment
        cursor = subtitle.coarse_end


def find_text_span(stream: str, needle: str, cursor: int) -> tuple[int, int] | None:
    if not stream or not needle:
        return None

    window_size = max(len(needle) * 12, 240)
    window_start = max(0, cursor - min(12, len(needle)))
    window_end = min(len(stream), cursor + window_size)
    window = stream[window_start:window_end]
    if not window:
        return None

    exact_pos = window.find(needle, max(0, cursor - window_start))
    if exact_pos != -1:
        return window_start + exact_pos, window_start + exact_pos + len(needle)

    matcher = difflib.SequenceMatcher(None, needle, window, autojunk=False)
    blocks = [block for block in matcher.get_matching_blocks() if block.size > 0]
    if not blocks:
        return None
    matched = sum(block.size for block in blocks)
    coverage = matched / max(1, len(needle))
    span_start = min(block.b for block in blocks)
    span_end = max(block.b + block.size for block in blocks)
    density = matched / max(1, span_end - span_start)

    if len(needle) <= 3:
        if coverage < 0.8:
            return None
    elif len(needle) <= 5:
        if coverage < 0.75 or density < 0.6:
            return None
    elif coverage < 0.45 or density < 0.35:
        return None

    return window_start + span_start, window_start + span_end


def write_qwen_timed_tokens(timed_tokens: list[TimedToken], path: Path) -> None:
    payload = [
        {
            "text": getattr(token, "text"),
            "start": getattr(token, "start"),
            "end": getattr(token, "end"),
        }
        for token in timed_tokens
    ]
    path.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")


def read_qwen_timed_tokens(path: Path) -> list[TimedToken]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    return [TimedToken(str(item["text"]), float(item["start"]), float(item["end"])) for item in payload]


def build_chunks(
    subtitles: list[Subtitle],
    tokens: list[str],
    duration: float,
    work_dir: Path,
    chunk_seconds: float,
    coarse_padding: float,
) -> list[AlignmentChunk]:
    target_seconds = clamp(chunk_seconds, 20.0, 300.0)
    if not coarse_times_are_available(subtitles):
        raise RuntimeError("Qwen coarse timings are required for MFA chunking")
    return build_coarse_chunks(subtitles, duration, work_dir, target_seconds, coarse_padding)


def coarse_times_are_available(subtitles: list[Subtitle]) -> bool:
    return bool(subtitles) and all(
        subtitle.coarse_start is not None and subtitle.coarse_end is not None
        for subtitle in subtitles
    )


def build_coarse_chunks(
    subtitles: list[Subtitle],
    duration: float,
    work_dir: Path,
    target_seconds: float,
    coarse_padding: float,
) -> list[AlignmentChunk]:
    chunks_dir = work_dir / "chunks"
    chunks_dir.mkdir(parents=True, exist_ok=True)
    padding = clamp(coarse_padding, 0.0, 10.0)

    chunks: list[AlignmentChunk] = []
    subtitle_start = 0
    while subtitle_start < len(subtitles):
        first = subtitles[subtitle_start]
        subtitle_end = subtitle_start + 1
        chunk_start = float(first.coarse_start or 0.0)
        chunk_end = float(first.coarse_end or chunk_start)

        while subtitle_end < len(subtitles):
            candidate = subtitles[subtitle_end]
            candidate_end = float(candidate.coarse_end or chunk_end)
            if candidate_end - chunk_start > target_seconds and subtitle_end > subtitle_start:
                break
            chunk_end = max(chunk_end, candidate_end)
            subtitle_end += 1

        last = subtitles[subtitle_end - 1]
        audio_start = clamp(chunk_start - padding, 0.0, duration)
        audio_end = clamp(chunk_end + padding, audio_start + 0.5, duration)
        chunk_index = len(chunks) + 1
        chunks.append(
            AlignmentChunk(
                index=chunk_index,
                subtitle_start=subtitle_start,
                subtitle_end=subtitle_end,
                token_start=first.token_start,
                token_end=last.token_end,
                audio_start=audio_start,
                audio_end=audio_end,
                wav_path=chunks_dir / f"chunk_{chunk_index:04d}.wav",
                lab_path=chunks_dir / f"chunk_{chunk_index:04d}.lab",
                textgrid_path=chunks_dir / f"chunk_{chunk_index:04d}.TextGrid",
            )
        )
        subtitle_start = subtitle_end

    return chunks


def write_chunk_files(
    chunk: AlignmentChunk,
    tokens: list[str],
    source_wav_path: Path,
    cancel_check: CancelCheck | None = None,
) -> None:
    chunk.lab_path.write_text(" ".join(tokens[chunk.token_start : chunk.token_end]) + "\n", encoding="utf-8")
    extract_audio_segment(source_wav_path, chunk.wav_path, chunk.audio_start, chunk.audio_end, cancel_check)


def write_mfa_config(path: Path) -> None:
    path.write_text(
        "beam: 100\n"
        "retry_beam: 400\n",
        encoding="utf-8",
    )


def ensure_resources(model_version: str) -> tuple[Path, Path, Path]:
    if model_version not in MODEL_FILES:
        raise ValueError(f"unknown model version: {model_version}")

    model_info = MODEL_FILES[model_version]
    acoustic = download_resource(model_info["acoustic"])
    lexicon = download_resource(model_info["lexicon"])
    yue_tsv = download_resource(YUE_TSV)
    return acoustic, lexicon, yue_tsv


def download_resource(relative_path: str) -> Path:
    for attempt in range(3):
        try:
            return _resource(relative_path)
        except OSError as exc:
            print(json.dumps({"stage": "yue-resource", "attempt": attempt + 1, "error": str(exc)}), file=sys.stderr)
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def _resource(relative_path: str) -> Path:
    destination = RESOURCE_DIR / relative_path
    if destination.exists() and destination.stat().st_size > 0:
        return destination

    try:
        import requests
        from tqdm import tqdm
    except ImportError as exc:
        raise RuntimeError("missing Python dependencies. Run: python -m pip install -r requirements.txt") from exc

    if os.environ.get("ALIGNMENT_PREPARE") != "1":
        raise FileNotFoundError(f"先准备粤语词典及模型 {relative_path}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    url = f"{REPO_RAW_BASE}/{relative_path}"
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    print(f"download: {url}")
    with requests.get(url, stream=True, timeout=30) as response:
        response.raise_for_status()
        total = int(response.headers.get("content-length", "0") or "0")
        with temporary.open("wb") as handle:
            progress = tqdm(total=total or None, unit="B", unit_scale=True, desc=destination.name)
            try:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        handle.write(chunk)
                        progress.update(len(chunk))
            finally:
                progress.close()
    temporary.replace(destination)
    return destination


def read_lexicon_words(path: Path) -> set[str]:
    words: set[str] = set()
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            words.add(line.split(maxsplit=1)[0].lower())
    return words


def read_yue_tsv(path: Path, required_words: set[str] | None = None) -> dict[str, list[str]]:
    required = {word.lower() for word in required_words} if required_words is not None else None
    if required is not None and not required:
        return {}

    result: dict[str, list[str]] = {}
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line or "\t" not in line:
                continue
            word, ipa = line.split("\t", 1)
            word = word.lower()
            if required is not None and word not in required:
                continue
            pronunciations = []
            for candidate in ipa.split(","):
                phones = ipa_to_mfa_phones(candidate)
                if phones:
                    pronunciations.append(phones)
            if pronunciations:
                result.setdefault(word, []).extend(pronunciations)
                result[word] = sorted(set(result[word]))
    return result


def ipa_to_mfa_phones(value: str) -> str:
    syllables = [syllable for syllable in re.split(r"[\u02E5-\u02E9]+", value.strip()) if syllable]
    if not syllables:
        return ""
    return " ".join(filter(None, (fallback_ipa_tokenize(syllable) for syllable in syllables)))


def normalize_mfa_phone_tokens(tokens: Iterable[str]) -> list[str]:
    raw = [token.strip() for token in tokens if token.strip()]
    normalized: list[str] = []
    index = 0
    affricates = {
        ("t", "s"): "ts",
        ("t", "sʰ"): "tsʰ",
        ("t", "ʃ"): "tʃ",
        ("t", "ʃʰ"): "tʃʰ",
        ("k", "w"): "kʷ",
        ("k", "wʰ"): "kʷʰ",
    }
    phone_aliases = {
        "kw": "kʷ",
        "kwʰ": "kʷʰ",
        "kʰw": "kʷʰ",
        "m̩:": "m̩",
        "ŋ̩:": "ŋ̩",
    }
    while index < len(raw):
        if index + 1 < len(raw):
            combined = affricates.get((raw[index], raw[index + 1]))
            if combined:
                normalized.append(combined)
                index += 2
                continue
        normalized.append(phone_aliases.get(raw[index], raw[index]))
        index += 1
    return normalized


def fallback_ipa_tokenize(value: str) -> str:
    phones: list[str] = []
    index = 0
    multi_char_phones = [
        "a:a:",
        "m̩:",
        "ŋ̩:",
        "kʷʰ",
        "kwʰ",
        "kʰw",
        "tsʰ",
        "tʃʰ",
        "a:i",
        "a:k",
        "a:p",
        "a:t",
        "a:u",
        "i:a",
        "i:p",
        "i:t",
        "i:u",
        "u:i",
        "u:t",
        "y:t",
        "œ:k",
        "ɐk",
        "ɐp",
        "ɐt",
        "ɔ:i",
        "ɔ:k",
        "ɔ:t",
        "ɛ:k",
        "ɛ:p",
        "ɛ:t",
        "ɪk",
        "ɵt",
        "ɵy",
        "ʊk",
        "pʰ",
        "tʰ",
        "kʰ",
        "ɛ:",
        "i:",
        "ɔ:",
        "y:",
        "a:",
        "u:",
        "œ:",
        "aɪ",
        "aʊ",
        "oɪ",
        "eɪ",
        "ɛ:u",
        "ɐi",
        "ɐu",
        "ɔ:y",
        "kʷ",
        "kw",
        "ts",
        "tʃ",
        "dʒ",
        "ou",
        "ei",
        "m̩",
        "ŋ̩",
    ]
    while index < len(value):
        if value[index].isspace():
            index += 1
            continue
        matched = None
        for phone in multi_char_phones:
            if value.startswith(phone, index):
                matched = phone
                break
        if matched:
            phones.append(matched)
            index += len(matched)
        else:
            phones.append(value[index])
            index += 1
    return " ".join(normalize_mfa_phone_tokens(phones))


def write_job_dictionary(
    tokens: list[str],
    source_lexicon_path: Path,
    official_words: set[str],
    yue_prons: dict[str, list[str]],
    destination: Path,
) -> set[str]:
    token_set = {token.lower() for token in tokens}
    unknown_tokens: set[str] = set()
    added: set[str] = set()

    with source_lexicon_path.open("r", encoding="utf-8") as source, destination.open("w", encoding="utf-8") as out:
        for line in source:
            if line.strip():
                out.write(line.rstrip("\n") + "\n")

        for token in sorted(token_set):
            if token in official_words:
                continue
            if token in FORCE_SPN_TOKENS:
                out.write(f"{token}\tspn\n")
                unknown_tokens.add(token)
                continue
            pronunciations = yue_prons.get(token)
            if pronunciations:
                for phones in pronunciations:
                    key = f"{token}\t{phones}"
                    if key not in added:
                        out.write(key + "\n")
                        added.add(key)
            else:
                out.write(f"{token}\tspn\n")
                unknown_tokens.add(token)

    return unknown_tokens


def run_mfa_chunks(job: PreparedJob, cancel_check: CancelCheck | None = None) -> list[Interval]:
    all_intervals: list[Interval] = []
    for chunk in job.chunks:
        check_cancelled(cancel_check)
        chunk_intervals = align_chunk(job, chunk, len(job.chunks), depth=0, cancel_check=cancel_check)
        expected_count = chunk.token_end - chunk.token_start
        all_intervals.extend(fit_chunk_intervals(chunk_intervals, job.tokens[chunk.token_start : chunk.token_end], chunk, expected_count))

    return all_intervals


def fit_chunk_intervals(
    intervals: list[Interval],
    tokens: list[str],
    chunk: AlignmentChunk,
    expected_count: int,
) -> list[Interval]:
    if len(intervals) == expected_count:
        return intervals
    raise RuntimeError(f"MFA 区间数量不符，须复核第 {chunk.index} 段，禁止补造时间")


def align_chunk(
    job: PreparedJob,
    chunk: AlignmentChunk,
    total_chunks: int,
    depth: int,
    cancel_check: CancelCheck | None = None,
) -> list[Interval]:
    check_cancelled(cancel_check)
    if chunk.textgrid_path.exists():
        chunk.textgrid_path.unlink()
    print(
        f"chunk {chunk.index}/{total_chunks}: subtitles "
        f"{job.subtitles[chunk.subtitle_start].index}-{job.subtitles[chunk.subtitle_end - 1].index}, "
        f"{format_duration(chunk.audio_start)}-{format_duration(chunk.audio_end)}"
    )
    try:
        run_mfa_command(
            wav_path=chunk.wav_path,
            lab_path=chunk.lab_path,
            dictionary_path=job.dictionary_path,
            acoustic_model_path=job.acoustic_model_path,
            textgrid_path=chunk.textgrid_path,
            config_path=job.config_path,
            cancel_check=cancel_check,
        )
        check_cancelled(cancel_check)
        chunk_tokens = job.tokens[chunk.token_start : chunk.token_end]
        chunk_intervals = parse_textgrid_words(chunk.textgrid_path, chunk_tokens)
        return [
            Interval(
                start=interval.start + chunk.audio_start,
                end=interval.end + chunk.audio_start,
                label=interval.label,
            )
            for interval in chunk_intervals
        ]
    except subprocess.CalledProcessError as exc:
        print(f"chunk {chunk.index} failed: {exc}")
        if chunk.subtitle_end - chunk.subtitle_start > 1 and depth < MAX_MFA_SPLIT_DEPTH:
            left, right = split_chunk(job, chunk, cancel_check)
            return align_chunk(job, left, total_chunks, depth + 1, cancel_check) + align_chunk(
                job,
                right,
                total_chunks,
                depth + 1,
                cancel_check,
            )
        raise RuntimeError(
            f"MFA chunk {chunk.index} failed after recursive splitting; refusing proportional fallback"
        ) from exc


def split_chunk(
    job: PreparedJob,
    chunk: AlignmentChunk,
    cancel_check: CancelCheck | None = None,
) -> tuple[AlignmentChunk, AlignmentChunk]:
    midpoint = (chunk.subtitle_start + chunk.subtitle_end) // 2
    if midpoint <= chunk.subtitle_start:
        midpoint = chunk.subtitle_start + 1
    if midpoint >= chunk.subtitle_end:
        midpoint = chunk.subtitle_end - 1

    left = make_subchunk(job, chunk, chunk.subtitle_start, midpoint, "a", cancel_check)
    right = make_subchunk(job, chunk, midpoint, chunk.subtitle_end, "b", cancel_check)
    return left, right


def make_subchunk(
    job: PreparedJob,
    parent: AlignmentChunk,
    subtitle_start: int,
    subtitle_end: int,
    suffix: str,
    cancel_check: CancelCheck | None = None,
) -> AlignmentChunk:
    first = job.subtitles[subtitle_start]
    last = job.subtitles[subtitle_end - 1]
    token_start = first.token_start
    token_end = last.token_end
    parent_token_span = max(1, parent.token_end - parent.token_start)
    parent_audio_span = max(0.5, parent.audio_end - parent.audio_start)
    audio_start = parent.audio_start + parent_audio_span * (token_start - parent.token_start) / parent_token_span
    audio_end = parent.audio_start + parent_audio_span * (token_end - parent.token_start) / parent_token_span
    audio_start = clamp(audio_start - 0.5, parent.audio_start, parent.audio_end)
    audio_end = clamp(audio_end + 0.5, audio_start + 0.2, parent.audio_end)

    stem = f"chunk_{parent.index:04d}_{suffix}_{subtitle_start + 1}_{subtitle_end}"
    subchunk = AlignmentChunk(
        index=parent.index,
        subtitle_start=subtitle_start,
        subtitle_end=subtitle_end,
        token_start=token_start,
        token_end=token_end,
        audio_start=audio_start,
        audio_end=audio_end,
        wav_path=parent.wav_path.parent / f"{stem}.wav",
        lab_path=parent.lab_path.parent / f"{stem}.lab",
        textgrid_path=parent.textgrid_path.parent / f"{stem}.TextGrid",
    )
    write_chunk_files(subchunk, job.tokens, job.wav_path, cancel_check)
    return subchunk


def run_mfa_command(
    wav_path: Path,
    lab_path: Path,
    dictionary_path: Path,
    acoustic_model_path: Path,
    textgrid_path: Path,
    config_path: Path,
    cancel_check: CancelCheck | None = None,
) -> None:
    command = [
        sys.executable,
        str(BASE_DIR / "scripts" / "mfa_align_one.py"),
        str(wav_path),
        str(lab_path),
        str(dictionary_path),
        str(acoustic_model_path),
        str(textgrid_path),
        "--no_tokenization",
        "--output_format",
        "long_textgrid",
        "--clean",
        "--overwrite",
        "--single_speaker",
        "--no_use_mp",
        "-c",
        str(config_path),
    ]
    print("run: " + " ".join(command))
    run_cancellable_command(command, cancel_check, progress_label="mfa align_one")
    if not textgrid_path.exists():
        raise FileNotFoundError(f"MFA did not produce TextGrid: {textgrid_path}")


def parse_textgrid_words(path: Path, expected_tokens: list[str]) -> list[Interval]:
    raw = path.read_text(encoding="utf-8")
    tiers = parse_interval_tiers(raw)
    if not tiers:
        raise ValueError(f"no interval tiers found in TextGrid: {path}")

    expected = {token.lower() for token in expected_tokens}
    best_name = ""
    best_intervals: list[Interval] = []
    best_score = -1
    for name, intervals in tiers:
        non_empty = [interval for interval in intervals if normalize_label(interval.label) not in EMPTY_INTERVAL_LABELS]
        score = sum(1 for interval in non_empty if normalize_label(interval.label) in expected)
        if name.lower() in {"word", "words"}:
            score += 1_000_000
        if score > best_score:
            best_name = name
            best_intervals = non_empty
            best_score = score

    if not best_intervals:
        raise ValueError(f"word tier is empty in TextGrid: {path}")
    print(f"textgrid tier: {best_name}; intervals: {len(best_intervals)}")
    return best_intervals


def parse_interval_tiers(raw: str) -> list[tuple[str, list[Interval]]]:
    tiers: list[tuple[str, list[Interval]]] = []
    tier_blocks = re.split(r"\n\s*item \[\d+\]:", raw)
    for block in tier_blocks[1:]:
        class_match = re.search(r'class = "([^"]+)"', block)
        if not class_match or class_match.group(1) != "IntervalTier":
            continue
        name_match = re.search(r'name = "([^"]*)"', block)
        name = name_match.group(1) if name_match else ""
        intervals = []
        pattern = re.compile(
            r"intervals \[\d+\]:\s*"
            r"xmin = ([0-9.eE+-]+)\s*"
            r"xmax = ([0-9.eE+-]+)\s*"
            r'text = "(.*?)"',
            re.DOTALL,
        )
        for match in pattern.finditer(block):
            label = match.group(3).replace('""', '"')
            intervals.append(Interval(float(match.group(1)), float(match.group(2)), label))
        tiers.append((name, intervals))
    return tiers


def apply_intervals(subtitles: list[Subtitle], tokens: list[str], intervals: list[Interval], duration: float) -> None:
    if len(intervals) < max(1, int(len(tokens) * 0.5)):
        raise ValueError(f"too few TextGrid intervals for transcript: {len(intervals)} intervals, {len(tokens)} tokens")

    usable_count = min(len(tokens), len(intervals))
    for subtitle in subtitles:
        start_index = min(subtitle.token_start, usable_count - 1)
        end_index = min(max(subtitle.token_end - 1, start_index), usable_count - 1)
        subtitle.aligned_start = clamp(intervals[start_index].start, 0.0, duration)
        subtitle.aligned_end = clamp(subtitle_interval_end(intervals, start_index, end_index), 0.0, duration)


def subtitle_interval_end(intervals: list[Interval], start_index: int, end_index: int) -> float:
    if end_index <= start_index:
        return intervals[end_index].end

    last = intervals[end_index]
    previous = intervals[end_index - 1]
    trailing_gap = last.start - previous.end
    subtitle_duration = last.end - intervals[start_index].start
    if trailing_gap > 0.65 and subtitle_duration > 2.0 and len(normalize_label(last.label)) <= 1:
        return previous.end

    return last.end


def enforce_monotonic(subtitles: list[Subtitle], duration: float) -> None:
    previous_end = 0.0
    min_duration = 0.03
    for subtitle in subtitles:
        start = subtitle.aligned_start if subtitle.aligned_start is not None else subtitle.start
        end = subtitle.aligned_end if subtitle.aligned_end is not None else subtitle.end
        start = clamp(max(start, previous_end), 0.0, duration)
        end = clamp(max(end, start + min_duration), 0.0, duration)
        if end < start:
            end = start
        subtitle.aligned_start = start
        subtitle.aligned_end = end
        previous_end = end


def fill_subtitle_gaps(subtitles: list[Subtitle], duration: float, max_gap: float = 2.0) -> None:
    for current, next_subtitle in zip(subtitles, subtitles[1:]):
        current_end = current.aligned_end if current.aligned_end is not None else current.end
        next_start = next_subtitle.aligned_start if next_subtitle.aligned_start is not None else next_subtitle.start
        gap = next_start - current_end
        if 0 < gap < max_gap:
            boundary = next_start
            if next_subtitle.coarse_start is not None and current_end < next_subtitle.coarse_start < next_start:
                boundary = next_subtitle.coarse_start
                next_subtitle.aligned_start = clamp(boundary, 0.0, duration)
            current.aligned_end = clamp(boundary, 0.0, duration)


def normalize_label(label: str) -> str:
    return label.strip().lower()


def default_output_path(srt_path: Path) -> Path:
    return srt_path.with_name(f"{srt_path.stem}_aligned.srt")


def cache_key_seconds(seconds: float) -> str:
    clamped = clamp(seconds, 30.0, 280.0)
    if abs(clamped - round(clamped)) < 0.001:
        return f"{int(round(clamped))}s"
    return f"{clamped:.3f}s".replace(".", "p")


def job_work_dir(srt_path: Path, media_path: Path, model_version: str) -> Path:
    identity = "|".join(
        [
            str(srt_path.resolve()),
            str(media_path.resolve()),
            model_version,
            str(srt_path.stat().st_mtime_ns),
            str(media_path.stat().st_mtime_ns),
        ]
    )
    digest = hashlib.sha1(identity.encode("utf-8")).hexdigest()[:12]
    return WORK_ROOT / f"{srt_path.stem}_{digest}"


def format_duration(seconds: float) -> str:
    seconds = max(0.0, seconds)
    minutes, secs = divmod(int(round(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def clamp(value: float, minimum: float, maximum: float) -> float:
    return max(minimum, min(maximum, value))


if __name__ == "__main__":
    raise SystemExit(main())
