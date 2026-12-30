#!/usr/bin/env python3
"""Apply a documented subtitle display policy to completed CTC timestamps.

No reference is read. Positive gaps strictly shorter than 2 seconds are shared
at their midpoint. Longer gaps and the final end are unchanged by default.
This is a display policy, not another acoustic alignment.
"""
import argparse
from copy import deepcopy
from datetime import timedelta
import json
from pathlib import Path
import time

import srt


def display_boundaries(cues, max_gap=2.0, hold=0.0, duration=None):
    if max_gap < 0 or hold < 0:
        raise ValueError("Gap and hold must be nonnegative")
    out = deepcopy(cues)
    for i, cue in enumerate(out):
        original_end = cues[i].end
        next_start = cues[i+1].start if i+1 < len(cues) else None
        gap = (next_start - original_end).total_seconds() if next_start is not None else None
        if gap is not None and 0 < gap < max_gap:
            # Use the unmodified input intervals and floor to whole ms.
            midpoint = (original_end + next_start) // 2
            midpoint = timedelta(milliseconds=midpoint // timedelta(milliseconds=1))
            cue.end = out[i + 1].start = midpoint
        else:
            cue.end = original_end + timedelta(seconds=hold)
            if next_start is not None:
                cue.end = min(cue.end, next_start)
        if duration is not None:
            cue.end = min(cue.end, timedelta(seconds=duration))
    return out


def validate_intervals(cues, duration=None):
    if not all(timedelta(0) <= c.start < c.end and
               (duration is None or c.end <= timedelta(seconds=duration)) for c in cues):
        raise ValueError("Invalid final intervals")
    if not all(a.end <= b.start for a, b in zip(cues, cues[1:])):
        raise ValueError("Overlapping final intervals")


def display_audit(source, raw, final, *, max_gap=2.0, hold=0.0):
    audit = deepcopy(source)
    audit["display_policy"] = {"strategy": "gap-midpoint", "max_fill_gap_seconds": max_gap,
                               "hold_seconds": hold, "gap_comparison": "0 < gap < max_fill_gap_seconds",
                               "reference_used": False,
                               "note": "Display adjustment only; does not measure phonetic boundary accuracy"}
    audit["timing_policy"] = f"gap-midpoint; 0 < gap < {max_gap}s; long-gap/final hold {hold}s"
    old_rows = {r["index"]: r for r in source.get("cues", [])}
    rows = []
    for i, (original, cue) in enumerate(zip(raw, final)):
        before = (original.start - raw[i - 1].end).total_seconds() if i else None
        after = (raw[i + 1].start - original.end).total_seconds() if i + 1 < len(raw) else None
        row = deepcopy(old_rows.get(original.index, {}))
        row.update(index=original.index, raw_start=original.start.total_seconds(),
                   raw_end=original.end.total_seconds(), start=cue.start.total_seconds(),
                   end=cue.end.total_seconds(), gap_before_ms=None if before is None else round(before * 1000),
                   gap_after_ms=None if after is None else round(after * 1000),
                   start_adjustment_reason="gap-midpoint" if cue.start != original.start else "unchanged",
                   end_adjustment_reason=("gap-midpoint" if after is not None and 0 < after < max_gap
                                          else "hold-or-duration" if cue.end != original.end else "unchanged"))
        rows.append(row)
    audit["cues"] = rows
    audit["valid_intervals"] = True
    audit["no_overlaps"] = True
    return audit


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--input", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--max-gap", type=float, default=2.0, help="Fill gaps strictly below this threshold")
    p.add_argument("--hold", type=float, default=0.0, help="Optional extra hold; default leaves long gaps/final end unchanged")
    args = p.parse_args()
    if args.input.resolve() == args.output.resolve() or args.max_gap < 0 or args.hold < 0:
        p.error("Use a separate output path and nonnegative durations")
    start = time.perf_counter()
    cues = list(srt.parse(args.input.read_text(encoding="utf-8-sig")))
    source_audit = args.input.with_suffix(".audit.json")
    # Ordinary SRTs do not have a CTC audit sidecar. It only provides optional
    # duration and model diagnostics; it is not needed to fill subtitle gaps.
    audit = json.loads(source_audit.read_text(encoding="utf-8")) if source_audit.exists() else None
    duration = audit.get("audio_seconds") if audit else None
    out = display_boundaries(cues, args.max_gap, args.hold, duration)
    validate_intervals(out, duration)
    content = srt.compose(out, reindex=False, strict=False)
    check = list(srt.parse(content))
    validate_intervals(check, duration)
    if [(c.index,c.content,c.proprietary) for c in cues] != [(c.index,c.content,c.proprietary) for c in check]:
        raise ValueError("Display processing changed original text")
    if audit is not None and args.output.with_suffix(".audit.json").resolve() in {args.input.resolve(), source_audit.resolve(), args.output.resolve()}:
        p.error("Output audit must not overwrite the input, source audit, or output SRT")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(content, encoding="utf-8-sig")
    if audit is None:
        print(f"Wrote {args.output}")
        print("Display gaps adjusted only; no acoustic alignment was run.")
        return
    audit = display_audit(audit, cues, check, max_gap=args.max_gap, hold=args.hold)
    audit["output_srt"] = str(args.output.resolve())
    audit["raw_ctc_srt"] = str(args.input.resolve())
    audit["display_processing_seconds"] = time.perf_counter() - start
    audit["runtime_note"] = "seconds/RTF describe the source raw CTC run; display processing is separate"
    args.output.with_suffix(".audit.json").write_text(json.dumps(audit,ensure_ascii=False,indent=2),encoding="utf-8")
    print(f"Wrote {args.output}")


if __name__ == "__main__":
    main()
