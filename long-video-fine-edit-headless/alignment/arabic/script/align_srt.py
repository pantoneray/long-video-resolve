#!/usr/bin/env python3
"""Run CPU CTC alignment and atomically publish a display-ready _aligned SRT."""
from __future__ import annotations
import argparse
import json
from pathlib import Path
import tempfile
import os
import re
import shutil
import subprocess
import sys

import srt
from display_srt import display_boundaries, display_audit, validate_intervals

DEFAULT_MODEL = Path(__file__).resolve().parents[1] / 'models/wav2vec2-large-xlsr-53-arabic'
TIMESTAMP_LINE = re.compile(r'(?m)^(\d{2,}:\d{2}:\d{2},\d{3})([ \t]*-->[ \t]*)(\d{2,}:\d{2}:\d{2},\d{3})')


def default_output(input_srt):
    path = Path(input_srt)
    return path.with_name(path.stem + '_aligned.srt')


def render_timestamps(source, cues):
    """Replace only timestamp tokens; retain numbering, whitespace and line endings."""
    matches = list(TIMESTAMP_LINE.finditer(source))
    if len(matches) != len(cues):
        raise ValueError('字幕时间行数量不匹配，未保存结果')
    pieces, end = [], 0
    for match, cue in zip(matches, cues):
        pieces.extend([source[end:match.start()], srt.timedelta_to_srt_timestamp(cue.start),
                       match.group(2), srt.timedelta_to_srt_timestamp(cue.end)])
        end = match.end()
    pieces.append(source[end:])
    return ''.join(pieces)


def run_alignment(media, input_srt, output=None, *, model=DEFAULT_MODEL, ffmpeg='ffmpeg',
                  threads=8, alignment_mode='auto', traceback_memory_mib=128, progress=None, work_dir=None,
                  ctc_runner=None):
    media, input_srt = Path(media).resolve(), Path(input_srt).resolve()
    output = Path(output or default_output(input_srt)).resolve()
    if output in {input_srt, media} or (output.exists() and any(output.samefile(p) for p in (input_srt, media) if p.exists())):
        raise ValueError('输出必须是独立文件，不能覆盖原字幕或音视频')
    if not media.is_file() or not input_srt.is_file():
        raise ValueError('音视频或字幕文件不存在')
    if threads < 1 or traceback_memory_mib < 1:
        raise ValueError('线程数和内存预算必须为正数')
    with input_srt.open(encoding='utf-8-sig', newline='') as handle:
        source = handle.read()
    original = list(srt.parse(source))
    if not original:
        raise ValueError('字幕为空')
    output.parent.mkdir(parents=True, exist_ok=True)
    # Fail on an unwritable destination before expensive inference starts.
    with tempfile.TemporaryFile(dir=output.parent):
        pass
    if ctc_runner is None:
        from ctc_align import main as ctc_runner
    with tempfile.TemporaryDirectory(prefix='arabic-ctc-', dir=work_dir) as directory:
        raw_path = Path(directory) / 'raw.srt'
        ctc_runner(['--media', str(media), '--srt', str(input_srt), '--output', str(raw_path),
                  '--model', str(model), '--ffmpeg', str(ffmpeg), '--threads', str(threads),
                  '--alignment-mode', alignment_mode,
                  '--traceback-memory-mib', str(traceback_memory_mib)], progress=progress)
        raw = list(srt.parse(raw_path.read_text(encoding='utf-8-sig')))
        audit = json.loads(raw_path.with_suffix('.audit.json').read_text(encoding='utf-8'))
        final = display_boundaries(raw, duration=audit['audio_seconds'])
        if not all(c.start < c.end for c in final) or not all(a.end <= b.start for a,b in zip(final,final[1:])):
            raise ValueError('字幕时间区间无效，未保存结果')
        validate_intervals(final, audit['audio_seconds'])
        content = render_timestamps(source, final)
        check = list(srt.parse(content))
        if [(c.index,c.content,c.proprietary) for c in check] != [(c.index,c.content,c.proprietary) for c in original]:
            raise ValueError('字幕文字发生变化，未保存结果')
        if progress:
            progress('保存字幕', 0.98)
        staged_path = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8-sig', newline='',
                                             dir=output.parent, suffix='.srt', delete=False) as staged:
                staged_path = Path(staged.name)
                staged.write(content)
                staged.flush()
                os.fsync(staged.fileno())
            os.replace(staged_path, output)
        finally:
            if staged_path is not None:
                staged_path.unlink(missing_ok=True)
    if progress:
        progress('完成', 1.0)
    return output


def main(argv=None, *, ctc_script=None, language="arabic"):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--media", type=Path, required=True)
    parser.add_argument("--srt", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--model", type=Path)
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--alignment-mode", choices=["auto", "global"], default="auto")
    parser.add_argument("--traceback-memory-mib", type=int, default=128)
    parser.add_argument("--audit-output", type=Path, help="Optional persistent JSON audit")
    args = parser.parse_args(argv)
    args.output = args.output or default_output(args.srt)
    if args.output.resolve() in {args.srt.resolve(), args.media.resolve()}:
        parser.error("Output must be a separate file")
    if args.audit_output and args.audit_output.resolve() in {args.output.resolve(), args.srt.resolve(), args.media.resolve()}:
        parser.error("Audit output must be a separate file")
    # Raw SRT, audit metadata and extracted audio are temporary. Only the
    # final display SRT is published to the requested destination.
    with tempfile.TemporaryDirectory(prefix=f"{language}-ctc-") as directory:
        raw_path = Path(directory) / "raw.srt"
        command = [sys.executable, str(ctc_script or Path(__file__).with_name("ctc_align.py")),
                        "--media", str(args.media.resolve()), "--srt", str(args.srt.resolve()),
                        "--output", str(raw_path), "--threads", str(args.threads),
                        "--alignment-mode", args.alignment_mode,
                        "--traceback-memory-mib", str(args.traceback_memory_mib)]
        command += ["--ffmpeg", args.ffmpeg]
        if args.model:
            command += ["--model", str(args.model)]
        try:
            subprocess.run(command, check=True)
        except subprocess.CalledProcessError:
            failure_audit = raw_path.with_suffix(".audit.json")
            if args.audit_output and failure_audit.exists():
                args.audit_output.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(failure_audit, args.audit_output)
            raise
        raw = list(srt.parse(raw_path.read_text(encoding="utf-8-sig")))
        audit = json.loads(raw_path.with_suffix(".audit.json").read_text(encoding="utf-8"))
        final = display_boundaries(raw, duration=audit["audio_seconds"])
        validate_intervals(final, audit["audio_seconds"])
        content = srt.compose(final, reindex=False, strict=False)
        check = list(srt.parse(content))
        validate_intervals(check, audit["audio_seconds"])
        if [(c.index,c.content,c.proprietary) for c in check] != [(c.index,c.content,c.proprietary) for c in raw]:
            raise ValueError("Final subtitle text was changed")
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8-sig",
                                         dir=args.output.parent, suffix=".srt", delete=False) as staged:
            staged.write(content)
            staged_path = Path(staged.name)
        try:
            os.replace(staged_path, args.output)
        finally:
            staged_path.unlink(missing_ok=True)
        if args.audit_output:
            audit = display_audit(audit, raw, check)
            audit["output_srt"] = str(args.output.resolve())
            audit["runtime_note"] = "seconds/RTF describe CTC inference and alignment, excluding display processing"
            args.audit_output.parent.mkdir(parents=True, exist_ok=True)
            args.audit_output.write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Final display SRT: {args.output}")


if __name__ == "__main__":
    main()
