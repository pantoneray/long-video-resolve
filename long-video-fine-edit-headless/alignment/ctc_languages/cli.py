"""Command-line forced alignment with the shared CTC search and display rules."""
import argparse
import json
import os
from datetime import timedelta
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unicodedata

import numpy as np
import srt

from .models import AcousticModel, SAMPLE_RATE, model_files
from .transcript import LANGUAGES, UNKNOWN, prepare, selected_lines

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "arabic" / "script"))
from align_srt import default_output, render_timestamps
from ctc_align import extract_audio
from display_srt import display_audit, display_boundaries, validate_intervals
from long_ctc import align_long


HOLD_TO_NEXT_LANGUAGES = {"german", "portuguese", "swedish"}
MAX_HOLD_GAP = 3.0
GERMAN_VOWEL_LEAD_MS = 50
GERMAN_VOWELS = "aeiouäöü"
MILLISECOND = timedelta(milliseconds=1)


def atomic_write(path, text, encoding="utf-8"):
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, encoding=encoding, newline="",
                                         delete=False) as handle:
            staged = Path(handle.name)
            handle.write(text)
        os.replace(staged, path)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def check_paths(media, source, output, audit):
    paths = [path.resolve() for path in (media, source, output, audit) if path is not None]
    for position, path in enumerate(paths):
        for other in paths[:position]:
            if path == other or (path.exists() and other.exists() and path.samefile(other)):
                raise ValueError("音视频、输入字幕、输出字幕与审计必须是不同文件")
    if not media.is_file() or not source.is_file():
        raise ValueError("找不到音视频或输入字幕")


def prepare_all(cues, language, acoustic):
    sequence, ranges, numeric, errors = [], [], [], []
    for cue in cues:
        try:
            ids, items = prepare(cue.content, language, acoustic)
        except ValueError as error:
            errors.append(f"字幕 {cue.index}: {error}")
            continue
        if sequence:
            sequence.append(acoustic.delimiter)
        begin = len(sequence)
        sequence.extend(ids)
        ranges.append((begin, len(sequence)))
        numeric.append({"index": cue.index, "numbers": items})
    return sequence, ranges, numeric, errors


def check_numbers(numeric, spans, times, spacing):
    errors = []
    for item in numeric["numbers"]:
        if item["action"] != "unknown":
            continue
        start, end, _ = spans[item["token"]]
        left, right = item["left"], item["right"]
        left_score = float(np.mean([span[2] for span in spans[slice(*left)]]))
        right_score = float(np.mean([span[2] for span in spans[slice(*right)]]))
        duration = (end - start + 1) * spacing
        item.update(start=float(times[start] - spacing / 2), end=float(times[end] + spacing / 2),
                    duration_seconds=duration, left_score=left_score, right_score=right_score)
        if duration > 5 + 1e-9 or min(left_score, right_score) < -2:
            errors.append(f"字幕 {numeric['index']}: {item['original']!r} 的数字区间超过 5 秒或文字定位分数过低")
    return errors


def signature(cues):
    return [(cue.index, cue.content, cue.proprietary) for cue in cues]


def german_vowel_initial(cue):
    first_line, _ = selected_lines(cue.content, LANGUAGES["german"])[0]
    first = re.search(r"[^\W_]", unicodedata.normalize("NFC", first_line))
    return first is not None and first[0].lower() in GERMAN_VOWELS


def apply_display_policy(raw, duration, language):
    if language not in HOLD_TO_NEXT_LANGUAGES:
        return display_boundaries(raw, duration=duration)

    final = display_boundaries(raw, max_gap=0, duration=duration)
    for i, (cue, next_cue) in enumerate(zip(final, final[1:])):
        gap = (raw[i + 1].start - raw[i].end).total_seconds()
        if 0 < gap <= MAX_HOLD_GAP:
            cue.end = next_cue.start

    if language != "german":
        return final

    lead = timedelta(milliseconds=GERMAN_VOWEL_LEAD_MS)
    for i, cue in enumerate(final):
        if not german_vowel_initial(cue):
            continue
        start = max(timedelta(0), cue.start - lead)
        if i:
            previous = final[i - 1]
            # Leave the previous cue at least one millisecond after SRT truncation.
            earliest = (previous.start // MILLISECOND + 1) * MILLISECOND
            start = min(cue.start, max(start, earliest))
            previous.end = min(previous.end, start)
        cue.start = start
    return final


def alignment_display_audit(source, raw, final, language):
    if language not in HOLD_TO_NEXT_LANGUAGES:
        return display_audit(source, raw, final)

    report = display_audit(source, raw, final, max_gap=MAX_HOLD_GAP)
    report["display_policy"].update(strategy="hold-to-next-start",
                                    gap_comparison="0 < gap <= max_fill_gap_seconds")
    report["timing_policy"] = f"hold-to-next-start; 0 < gap <= {MAX_HOLD_GAP:g}s"
    if language == "german":
        report["display_policy"].update(vowel_initial_letters=GERMAN_VOWELS.upper(),
                                        vowel_start_lead_ms=GERMAN_VOWEL_LEAD_MS)
        report["timing_policy"] += f"; vowel starts advanced up to {GERMAN_VOWEL_LEAD_MS}ms"
    for row, original, shown in zip(report["cues"], raw, final):
        advance_ms = original.start // MILLISECOND - shown.start // MILLISECOND
        end_changed = original.end // MILLISECOND != shown.end // MILLISECOND
        row.update(start_advance_ms=advance_ms,
                   start_adjustment_reason="vowel-start-lead" if advance_ms else "unchanged",
                   end_adjustment_reason="next-cue-start" if end_changed else "unchanged")
    return report


def run_alignment(args, language):
    output = args.output or default_output(args.srt)
    check_paths(args.media, args.srt, output, args.audit_output)
    with args.srt.open(encoding="utf-8-sig", newline="") as handle:
        source = handle.read()
    cues = list(srt.parse(source))
    if not cues:
        raise ValueError("字幕为空")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile(dir=output.parent):
        pass

    spec = language.model
    folder = model_files(spec, offline=args.offline)
    acoustic = AcousticModel(spec, folder)
    sequence, ranges, numeric, errors = prepare_all(cues, language, acoustic)
    report = {"language": args.language, "model_id": spec.repo, "model_revision": spec.revision,
              "blank_id": acoustic.blank, "input_timestamps_used": False,
              "reference_used": False, "numeric_preparation": numeric,
              "unknown_interval_policy": {"max_seconds": 5, "minimum_anchor_score": -2, "penalty": 0.5}}

    def reject(status, errors):
        if args.audit_output:
            report.update(status=status, errors=errors)
            atomic_write(args.audit_output, json.dumps(report, ensure_ascii=False, indent=2))
        raise ValueError("\n".join(errors))

    if errors:
        reject("precheck_failed", errors)
    labels = sorted((set(sequence) - {UNKNOWN}) | {acoustic.blank})
    compact = {label: index for index, label in enumerate(labels)}
    unknown = len(labels) if UNKNOWN in sequence else None
    if unknown is not None:
        compact[UNKNOWN] = unknown
    tokens = [compact[token] for token in sequence]
    with tempfile.TemporaryDirectory(prefix="subtitle-ctc-") as directory:
        audio, _ = extract_audio(args.media, Path(directory) / "audio_16k.wav", args.ffmpeg)
        duration = len(audio) / SAMPLE_RATE
        try:
            acoustic.load(folder, args.threads)
            scores, times, spacing, greedy = acoustic.emissions(audio, labels, unknown is not None)
        finally:
            del audio
    del acoustic
    spans, details = align_long(scores, tokens, compact[report["blank_id"]], ranges, spacing,
                                args.alignment_mode, args.traceback_memory_mib, unknown_id=unknown,
                                greedy_ids=greedy)
    raw, diagnostics = [], []
    for cue, (begin, end), items in zip(cues, ranges, numeric):
        cue_spans = spans[begin:end]
        errors.extend(check_numbers(items, cue_spans, times, spacing))
        start = max(0.0, float(times[cue_spans[0][0]]) - spacing / 2)
        stop = min(duration, float(times[cue_spans[-1][1]]) + spacing / 2)
        mean_score = float(np.mean([span[2] for span, token in zip(cue_spans, tokens[begin:end]) if token != unknown]))
        raw.append(srt.Subtitle(cue.index, timedelta(seconds=start), timedelta(seconds=stop),
                                cue.content, cue.proprietary))
        diagnostics.append({"index": cue.index, "start": start, "end": stop,
                            "mean_token_log_probability": mean_score,
                            "review_flags": ["low_token_score"] if mean_score < -2 else []})
    report.update(audio_seconds=duration, alignment=details, cues=diagnostics)
    if errors:
        reject("unknown_alignment_failed", errors)
    validate_intervals(raw, duration)
    final = apply_display_policy(raw, duration, args.language)
    content = render_timestamps(source, final)
    written = list(srt.parse(content))
    validate_intervals(written, duration)
    if signature(written) != signature(cues):
        raise ValueError("字幕结构或内容发生变化，未保存结果")
    if args.audit_output:
        report = alignment_display_audit(report, raw, written, args.language)
        report.update(status="aligned", output_srt=str(output.resolve()))
        atomic_write(args.audit_output, json.dumps(report, ensure_ascii=False, indent=2))
    atomic_write(output, content, "utf-8-sig")
    print(f"已保存 {output}")


def main(language_name, argv=None):
    parser = argparse.ArgumentParser(description=f"{language_name} CPU CTC 字幕对齐")
    parser.add_argument("--media", type=Path, required=True)
    parser.add_argument("--srt", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--audit-output", type=Path)
    parser.add_argument("--offline", action="store_true", help="只使用已经下载的模型")
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--alignment-mode", choices=("auto", "global"), default="auto")
    parser.add_argument("--traceback-memory-mib", type=int, default=128)
    args = parser.parse_args(argv)
    if args.threads < 1 or args.traceback_memory_mib < 1:
        parser.error("线程数和回溯内存预算必须为正数")
    args.language = language_name
    try:
        run_alignment(args, LANGUAGES[language_name])
    except (ValueError, OSError, srt.SRTParseError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{error}\n")
