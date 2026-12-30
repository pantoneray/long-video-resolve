"""Memory-bounded CTC traceback and conservative transcript anchor splitting."""
from collections import Counter
from pathlib import Path
import shutil
import tempfile
import time

import numpy as np


def checkpoint_viterbi(log_probs, tokens, blank_id=0, memory_mib=128):
    tokens = np.asarray(tokens, dtype=np.int64)
    frames = len(log_probs)
    if not len(tokens) or frames < len(tokens) + np.sum(tokens[1:] == tokens[:-1]):
        raise ValueError('Too little audio for the complete CTC token sequence')
    if np.any(tokens == blank_id):
        raise ValueError('Transcript contains blank')
    labels = np.full(2 * len(tokens) + 1, blank_id, dtype=np.int64)
    labels[1::2] = tokens
    states = len(labels)
    skip = np.zeros(states, dtype=bool)
    skip[2:] = (labels[2:] != blank_id) & (labels[2:] != labels[:-2])
    budget = int(memory_mib * 1024**2)
    # Reserve space for update vectors; checkpoints are disk backed.
    rows = min(frames, 2048, (budget - states * 64) // states)
    if rows < 1:
        raise ValueError('CTC state vectors exceed traceback memory budget')
    count = (frames + rows - 1) // rows
    def advance(score, emission):
        one = np.full_like(score, -np.inf)
        one[1:] = score[:-1]
        two = np.full_like(score, -np.inf)
        two[2:] = score[:-2]
        two[~skip] = -np.inf
        best = np.maximum(score, one)
        step = (one > score).astype(np.uint8)
        use_two = two > best
        best[use_two] = two[use_two]
        step[use_two] = 2
        costs = emission[labels].copy()
        costs[0] = costs[-1] = 0
        return best + costs, step
    path = np.empty(frames, dtype=np.int32)
    tick = time.monotonic()
    with tempfile.TemporaryDirectory(prefix='ctc-checkpoints-') as directory:
        needed = count * states * 4
        if shutil.disk_usage(directory).free < needed + 64 * 1024**2:
            raise ValueError(f'Insufficient temporary disk space: need {needed} checkpoint bytes')
        saved = np.memmap(Path(directory) / 'scores.bin', mode='w+', dtype=np.float32,
                          shape=(count, states))
        try:
            score = np.full(states, -np.inf, dtype=np.float32)
            score[0] = 0
            for t, emission in enumerate(log_probs):
                if t % rows == 0:
                    saved[t // rows] = score
                score, _ = advance(score, emission)
                if time.monotonic() - tick > 20:
                    print(f'CTC forward {t + 1}/{frames} frames', flush=True)
                    tick = time.monotonic()
            state = states - 1 if score[-1] > score[-2] else states - 2
            if not np.isfinite(score[state]):
                raise ValueError('No complete CTC alignment path')
            for block in range(count - 1, -1, -1):
                start, end = block * rows, min(frames, (block + 1) * rows)
                score = np.array(saved[block], copy=True)
                back = np.empty((end - start, states), dtype=np.uint8)
                for t in range(start, end):
                    score, back[t - start] = advance(score, log_probs[t])
                for t in range(end - 1, start - 1, -1):
                    path[t] = state
                    state -= int(back[t - start, state])
                del back
                if time.monotonic() - tick > 20:
                    print(f'CTC traceback {block}/{count} blocks remaining', flush=True)
                    tick = time.monotonic()
            if state != 0:
                raise ValueError('CTC traceback did not reach initial state')
        finally:
            saved._mmap.close()
    # Monotonic states make token runs contiguous: one path scan, not N scans.
    changes = np.r_[0, np.flatnonzero(path[1:] != path[:-1]) + 1, frames]
    spans = [None] * len(tokens)
    for a, b in zip(changes[:-1], changes[1:]):
        state = int(path[a])
        if state % 2:
            i = state // 2
            spans[i] = (int(a), int(b - 1), float(np.mean(log_probs[a:b, tokens[i]])))
    if any(span is None for span in spans):
        raise ValueError('Incomplete transcript path')
    return spans


def anchor_cuts(lp, tokens, blank_id, cue_ranges, spacing, minimum_seconds=120, unknown_id=None, greedy_ids=None):
    """Use unique exact 32-token greedy matches around cue boundaries only."""
    ids = np.argmax(lp, axis=1) if greedy_ids is None else greedy_ids
    edges = np.r_[0, np.flatnonzero(ids[1:] != ids[:-1]) + 1, len(ids)]
    runs = [(int(ids[a]), int(a), int(b - 1)) for a, b in zip(edges[:-1], edges[1:])
            if ids[a] != blank_id]
    greedy = [r[0] for r in runs]
    width, half = 32, 16
    text = list(tokens)
    text_counts = Counter(tuple(text[i:i + width]) for i in range(len(text) - width + 1))
    candidates = {}
    greedy_counts = Counter()
    for i in range(len(greedy) - width + 1):
        key = tuple(greedy[i:i + width])
        greedy_counts[key] += 1
        candidates[key] = i
    cuts = [(0, 0)]
    for token, _ in cue_ranges[1:]:
        if token < half or token + half > len(text):
            continue
        key = tuple(text[token - half:token + half])
        if unknown_id is not None and unknown_id in key:
            continue
        if text_counts[key] != 1 or greedy_counts[key] != 1:
            continue
        i = candidates[key]
        matched = runs[i:i + width]
        if (matched[-1][2] - matched[0][1]) * spacing > 20:
            continue
        confidence = np.mean([np.mean(lp[a:b + 1, label]) for label, a, b in matched])
        if confidence < -0.7:
            continue
        frame = (matched[half - 1][2] + matched[half][1] + 1) // 2
        if (frame - cuts[-1][1]) * spacing < minimum_seconds or len(lp) - frame < minimum_seconds / spacing:
            continue
        cuts.append((token, frame))
    cuts.append((len(text), len(lp)))
    return cuts


def align_long(lp, tokens, blank_id, cue_ranges, spacing, mode='auto', memory_mib=128, unknown_id=None, *, greedy_ids=None):
    cuts = (anchor_cuts(lp, tokens, blank_id, cue_ranges, spacing, unknown_id=unknown_id, greedy_ids=greedy_ids)
            if mode == 'auto' and len(lp) * spacing > 600 else [(0, 0), (len(tokens), len(lp))])
    # Bad local paths cause adjacent intervals to merge, up to exact global fallback.
    while True:
        spans, failed = [], None
        for i, ((ta, fa), (tb, fb)) in enumerate(zip(cuts[:-1], cuts[1:])):
            print(f'CTC interval {i + 1}/{len(cuts) - 1}: {fa * spacing:.1f}-{fb * spacing:.1f}s', flush=True)
            try:
                # Overlap both transcript and audio so a cut is not treated as
                # the end of speech. Publish only the central token interval.
                ca, cb = max(0, ta - 16), min(len(tokens), tb + 16)
                wa = max(0, fa - int(20 / spacing)) if ca < ta else fa
                wb = min(len(lp), fb + int(20 / spacing)) if cb > tb else fb
                context = checkpoint_viterbi(lp[wa:wb], tokens[ca:cb], blank_id, memory_mib)
                local = context[ta - ca:tb - ca]
                known_scores = [x[2] for x, token in zip(local, tokens[ta:tb]) if token != unknown_id]
                if len(cuts) > 2 and (not known_scores or np.mean(known_scores) < -2.0):
                    raise ValueError('Weak segment match')
                absolute = [(a + wa, b + wa, score) for a, b, score in local]
                if spans and spans[-1][1] >= absolute[0][0]:
                    raise ValueError('Inconsistent overlap boundary')
                spans.extend(absolute)
            except ValueError:
                if len(cuts) == 2:
                    raise
                failed = i
                break
        if failed is None:
            return spans, {'mode': 'anchored' if len(cuts) > 2 else 'global-checkpoint',
                           'interval_count': len(cuts) - 1, 'cuts': cuts,
                           'traceback_memory_mib': memory_mib}
        remove = failed + 1 if failed + 1 < len(cuts) - 1 else failed
        print('Retrying after merging adjacent CTC intervals', flush=True)
        cuts.pop(remove)
