#!/usr/bin/env python3
"""CPU Wav2Vec2 emissions + global CTC Viterbi alignment of Arabic SRT text.

Original subtitle timings are deliberately not used for alignment.
The display wrapper applies subtitle display rules after alignment finishes.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import timedelta
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess
import time
import unicodedata

PROCESS_START = time.perf_counter()

import numpy as np
import srt
from long_ctc import align_long


MODEL_ID = "jonatasgrosman/wav2vec2-large-xlsr-53-arabic"
MODEL_REVISION = "af46c2d8531b8dcbb5e23b952f739b372c2e5d2d"
SAMPLE_RATE = 16000


def read_srt(path):
    return list(srt.parse(Path(path).read_text(encoding="utf-8-sig")))


def hash_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as f:
        for block in iter(lambda: f.read(8 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def cpu_name():
    import platform
    if platform.system() == "Windows":
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                           r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
            return winreg.QueryValueEx(key, "ProcessorNameString")[0].strip()
    return platform.processor() or platform.machine()


def arabic_text(content):
    # Only lines containing Arabic letters go to the acoustic aligner.
    lines = [line for line in content.splitlines()
             if any(unicodedata.category(c).startswith("L") and
                    "ARABIC" in unicodedata.name(c, "") for c in line)]
    if not lines:
        raise ValueError("Subtitle has no Arabic text: " + content)
    return re.sub(r"<[^>]+>|\{[^}]+\}", "", " ".join(lines))


def normalize_text(text, vocab):
    """Preserve available letters/diacritics; report unsupported letters/digits."""
    text = unicodedata.normalize("NFKC", text)
    out, dropped, unsupported = [], Counter(), Counter()
    for char in text:
        if char.isspace():
            out.append(" ")
        elif char == "賭" or unicodedata.category(char).startswith(("P", "S", "C")):
            dropped[char] += 1
        elif char in vocab:
            out.append(char)
        elif unicodedata.category(char).startswith("M"):
            dropped[char] += 1
        else:
            unsupported[char] += 1
    normalized = " ".join("".join(out).split())
    if unsupported:
        raise ValueError(f"Unsupported characters (supply their spoken forms): {dict(unsupported)}")
    if not normalized:
        raise ValueError("Arabic text became empty after normalization")
    return normalized, dict(dropped)


def ctc_viterbi(log_probs, tokens, blank_id=0):
    """Exact CTC path using memory-bounded checkpoint traceback."""
    from long_ctc import checkpoint_viterbi
    return checkpoint_viterbi(log_probs, tokens, blank_id)


def extract_audio(media, wav, ffmpeg="ffmpeg"):
    from scipy.io import wavfile
    start = time.perf_counter()
    wav.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([str(ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                    "-i", str(media), "-map", "0:a:0", "-vn", "-ac", "1",
                    "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", str(wav)], check=True)
    rate, values = wavfile.read(wav, mmap=True)
    if rate != SAMPLE_RATE or values.ndim != 1 or values.dtype != np.int16:
        raise ValueError("Expected mono 16 kHz PCM16 audio")
    return values, time.perf_counter() - start


def load_model(model_path, threads):
    import torch
    from transformers import Wav2Vec2Config, Wav2Vec2ForCTC, Wav2Vec2Processor
    torch.set_num_threads(threads)
    torch.set_num_interop_threads(1)
    start = time.perf_counter()
    processor = Wav2Vec2Processor.from_pretrained(model_path, local_files_only=True)
    config = Wav2Vec2Config.from_pretrained(model_path, local_files_only=True)
    config.gradient_checkpointing = False
    model = Wav2Vec2ForCTC(config).to("cpu")
    weights = torch.load(Path(model_path) / "pytorch_model.bin", map_location="cpu", weights_only=True)
    expected = model.state_dict()
    # Old checkpoints use weight_g/weight_v. Torch >=2.1 uses a different
    # weight_norm representation in this Transformers version. Rename only
    # when the corresponding target key exists; strict loading checks all keys.
    renamed = {}
    for key, value in weights.items():
        target = key
        for old, new in [(".weight_g", ".parametrizations.weight.original0"),
                         (".weight_v", ".parametrizations.weight.original1")]:
            if key.endswith(old) and key[:-len(old)] + new in expected:
                target = key[:-len(old)] + new
        renamed[target] = value
    model.load_state_dict(renamed, strict=True)
    model.eval()
    del weights, renamed, expected
    print("Model checkpoint loaded strictly: all weights matched", flush=True)
    return model, processor, time.perf_counter() - start


def infer(audio, model, processor, chunk_seconds, context_seconds, progress=None):
    import torch
    stride = math.prod(model.config.conv_stride)
    # Center of the convolution receptive field; frame spacing is stride/rate.
    receptive, jump = 1, 1
    for kernel, step in zip(model.config.conv_kernel, model.config.conv_stride):
        receptive += (kernel - 1) * jump
        jump *= step
    center = (receptive - 1) / 2.0
    core = max(stride, int(chunk_seconds * SAMPLE_RATE) // stride * stride)
    context = int(context_seconds * SAMPLE_RATE) // stride * stride
    chunks, centers, diagnostics = [], [], []
    start = time.perf_counter()
    for core_start in range(0, len(audio), core):
        core_end = min(len(audio), core_start + core)
        left, right = max(0, core_start - context), min(len(audio), core_end + context)
        samples = audio[left:right].astype(np.float32) / 32768.0
        inputs = processor(samples, sampling_rate=SAMPLE_RATE,
                           return_tensors="pt", padding=False)
        tick = time.perf_counter()
        with torch.inference_mode():
            logits = model(**inputs).logits[0]
            lp = torch.log_softmax(logits, dim=-1).numpy()
        frame_centers = left + np.arange(len(lp)) * stride + center
        keep = (frame_centers >= core_start) & (frame_centers < core_end)
        chunks.append(lp[keep])
        centers.append(frame_centers[keep] / SAMPLE_RATE)
        elapsed = time.perf_counter() - tick
        diagnostics.append({"core_start": core_start / SAMPLE_RATE,
                            "core_end": core_end / SAMPLE_RATE,
                            "inferred_seconds": (right - left) / SAMPLE_RATE,
                            "seconds": elapsed})
        print(f"CPU {core_start / SAMPLE_RATE:.1f}-{core_end / SAMPLE_RATE:.1f}s: {elapsed:.2f}s", flush=True)
        if progress:
            progress("音频识别", 0.1 + 0.75 * core_end / len(audio))
    times = np.concatenate(centers)
    if not np.allclose(np.diff(times), stride / SAMPLE_RATE, atol=1e-7):
        raise ValueError("Discontinuous emission frame grid")
    return np.concatenate(chunks), times, stride / SAMPLE_RATE, diagnostics, time.perf_counter() - start


def main(argv=None, progress=None, *, model_path=None, model_id=MODEL_ID, model_revision=MODEL_REVISION,
         text_extractor=arabic_text, text_normalizer=normalize_text, language="arabic",
         expected_weights_sha256=None, transcript_preparer=None, unknown_validator=None):
    parser = argparse.ArgumentParser(description=f"CPU CTC alignment of {language} SRT text")
    parser.add_argument("--media", type=Path, required=True)
    parser.add_argument("--srt", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--model", type=Path, default=model_path or Path(__file__).resolve().parents[1] / "models/wav2vec2-large-xlsr-53-arabic")
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--ffmpeg", default="ffmpeg", help="Explicit bundled FFmpeg executable")
    parser.add_argument("--chunk-seconds", type=float, default=30)
    parser.add_argument("--context-seconds", type=float, default=2)
    parser.add_argument("--emissions", type=Path, help="Write inference cache for offline inspection")
    parser.add_argument("--reuse-emissions", type=Path, help="Reuse a matching cache; not a new speed benchmark")
    parser.add_argument("--alignment-mode", choices=["auto", "global"], default="auto")
    parser.add_argument("--traceback-memory-mib", type=int, default=128)
    args = parser.parse_args(argv)
    if args.output.resolve() == args.srt.resolve():
        parser.error("Use a separate output file")
    if args.threads < 1 or args.chunk_seconds <= 0 or args.context_seconds < 0 or args.traceback_memory_mib < 1:
        parser.error("Invalid threads/chunk/context values")
    missing_model_files = [name for name in ["config.json", "vocab.json", "pytorch_model.bin", "preprocessor_config.json"]
                           if not (args.model / name).is_file()]
    if missing_model_files:
        parser.error(f"Missing model files {missing_model_files}; run {language}/script/download_model.py first")
    import psutil
    import torch
    import transformers
    total_start = PROCESS_START
    if progress:
        progress("检查字幕与模型", 0.02)
    cues = read_srt(args.srt)
    if not cues:
        raise ValueError("Empty SRT")
    vocab = json.loads((args.model / "vocab.json").read_text(encoding="utf-8"))
    model_config = json.loads((args.model / "config.json").read_text(encoding="utf-8"))
    tick = time.perf_counter()
    weights_hash = hash_file(args.model / "pytorch_model.bin")
    if expected_weights_sha256 and weights_hash != expected_weights_sha256:
        raise ValueError("Model weights failed SHA-256 verification; run the language model download script")
    verification_seconds = time.perf_counter() - tick
    texts, normalization, tokens, cue_ranges = [], [], [], []
    prepared_cues, preparation_errors = [], []
    for cue in cues:
        try:
            prepared = transcript_preparer(cue.content, vocab) if transcript_preparer else None
            if prepared is None:
                text, dropped = text_normalizer(text_extractor(cue.content), vocab)
                ids = [vocab["|"] if c == " " else vocab[c] for c in text]
            else:
                text, dropped, ids = prepared["text"], {}, prepared["ids"]
        except ValueError as error:
            preparation_errors.append(f"Subtitle {cue.index}: {error}")
            continue
        prepared_cues.append(prepared)
        if tokens:
            tokens.append(vocab["|"])
        begin = len(tokens)
        tokens.extend(ids)
        cue_ranges.append((begin, len(tokens)))
        texts.append(text)
        normalization.append({"index": cue.index, "text": text, "dropped": dropped})
    if preparation_errors:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.with_suffix(".audit.json").write_text(json.dumps({"status": "precheck_failed", "errors": preparation_errors}, ensure_ascii=False, indent=2), encoding="utf-8")
        raise ValueError("\n".join(preparation_errors))
    audio_path = args.output.parent / "audio_16k.wav"
    if progress:
        progress("提取音频", 0.05)
    audio, extraction_seconds = extract_audio(args.media, audio_path, args.ffmpeg)
    duration = len(audio) / SAMPLE_RATE
    # Bind emission cache to actual audio and model revision/configuration.
    digest = hashlib.sha256()
    for offset in range(0, len(audio), SAMPLE_RATE * 30):
        digest.update((audio[offset:offset + SAMPLE_RATE * 30].astype(np.float32) / 32768.0).tobytes())
    audio_hash = digest.hexdigest()
    model_hash = hashlib.sha256(json.dumps({"config": model_config, "vocab": vocab,
                                            "weights_sha256": weights_hash}, sort_keys=True).encode()).hexdigest()
    if args.reuse_emissions:
        cache = np.load(args.reuse_emissions, allow_pickle=False)
        if str(cache["audio_hash"]) != audio_hash or str(cache["model_hash"]) != model_hash:
            raise ValueError("Emission cache belongs to different audio/model")
        lp, times, spacing = cache["log_probs"], cache["times"], float(cache["spacing"])
        model_seconds, inference_seconds, chunks = 0.0, 0.0, []
        processor = None
    else:
        if progress:
            progress("加载语音模型", 0.08)
        model, processor, model_seconds = load_model(str(args.model), args.threads)
        lp, times, spacing, chunks, inference_seconds = infer(audio, model, processor,
                                                             args.chunk_seconds, args.context_seconds, progress)
        del model
    if args.emissions:
        args.emissions.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(args.emissions, log_probs=lp, times=times, spacing=spacing,
                            audio_hash=audio_hash, model_hash=model_hash)
    tick = time.perf_counter()
    if progress:
        progress("定位字幕时间", 0.88)
    has_unknowns = any(p and p["unknowns"] for p in prepared_cues)
    alignment_lp = np.column_stack((lp, lp.max(axis=1) - 0.5)) if has_unknowns else lp
    spans, alignment_details = align_long(alignment_lp, tokens, int(model_config["pad_token_id"]),
                                         cue_ranges, spacing, args.alignment_mode,
                                         args.traceback_memory_mib, unknown_id=lp.shape[1] if has_unknowns else None)
    alignment_seconds = time.perf_counter() - tick
    results, pending, unknown_errors = [], [], []
    for cue, (begin, end) in zip(cues, cue_ranges):
        token_spans = spans[begin:end]
        start = max(0, float(times[token_spans[0][0]]) - spacing / 2)
        stop = min(duration, float(times[token_spans[-1][1]]) + spacing / 2)
        prepared = prepared_cues[len(results)]
        if prepared and prepared["unknowns"]:
            errors = unknown_validator(prepared, token_spans, times, spacing)
            unknown_errors.extend(f"Subtitle {cue.index}: {error}" for error in errors)
        score = float(np.mean([span[2] for i, span in enumerate(token_spans)
                               if not prepared or prepared["ids"][i] != prepared["virtual_id"]]))
        # Review hints, not calibrated probabilities or pass/fail decisions.
        flags = []
        if score < -2.0:
            flags.append("low_token_score")
        if stop - start < 0.3:
            flags.append("short_duration")
        if (end - begin) / max(stop - start, 0.001) > 30:
            flags.append("high_character_rate")
        results.append({"index": cue.index, "start": start, "end": stop,
                        "mean_token_log_probability": score, "review_flags": flags,
                        f"normalized_{language}": texts[len(results)]})
        pending.append(srt.Subtitle(index=cue.index, start=timedelta(seconds=start),
                                    end=timedelta(seconds=stop), content=cue.content,
                                    proprietary=cue.proprietary))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    if unknown_errors:
        args.output.with_suffix(".audit.json").write_text(json.dumps({"status": "unknown_alignment_failed", "errors": unknown_errors, "numeric_preparation": prepared_cues}, ensure_ascii=False, indent=2), encoding="utf-8")
        raise ValueError("\n".join(unknown_errors))
    if not all(0 <= c.start.total_seconds() < c.end.total_seconds() <= duration for c in pending):
        raise ValueError("Invalid CTC intervals; output not written")
    if not all(a.end <= b.start for a, b in zip(pending, pending[1:])):
        raise ValueError("Overlapping CTC intervals; output not written")
    args.output.write_text(srt.compose(pending, reindex=False, strict=False), encoding="utf-8-sig")
    written = read_srt(args.output)
    if [(c.index, c.content, c.proprietary) for c in cues] != [(c.index, c.content, c.proprietary) for c in written]:
        raise ValueError("Output subtitle text/IDs were changed")
    valid = all(0 <= c.start.total_seconds() < c.end.total_seconds() <= duration for c in written)
    monotonic = all(a.end <= b.start for a, b in zip(written, written[1:]))
    # A cheap greedy decoding diagnostic from existing emissions; never used to
    # replace input text or select timestamps. No extra model inference.
    if processor is not None:
        decoded = processor.decode(np.argmax(lp, axis=1))
    else:
        from transformers import Wav2Vec2CTCTokenizer
        tokenizer = Wav2Vec2CTCTokenizer(str(args.model / "vocab.json"))
        decoded = tokenizer.decode(np.argmax(lp, axis=1))
    memory = psutil.Process().memory_info()
    total_seconds = time.perf_counter() - total_start
    report = {"model_id": model_id, "model_revision": model_revision, "language": language,
              "model_path": str(args.model.resolve()), "device": "cpu", "threads": args.threads,
              "checkpoint_load": "strict; legacy weight_norm key conversion",
              "torch": torch.__version__, "transformers": transformers.__version__,
              "numpy": np.__version__, "cpu": cpu_name(), "weights_sha256": weights_hash,
              "media": str(args.media.resolve()), "input_srt": str(args.srt.resolve()),
              "output_srt": str(args.output.resolve()), "audio_sha256": audio_hash,
              "audio_seconds": duration, "cue_count": len(cues), "token_count": len(tokens),
              "chunk_seconds": args.chunk_seconds, "context_seconds": args.context_seconds,
              "timing_policy": "first/last CTC token frame; no reference timing or subtitle padding",
              "input_timestamps_used": False, "reference_used": False,
              "cache_reused": bool(args.reuse_emissions),
              "alignment": alignment_details,
              "seconds": {"weight_verification": verification_seconds,
                          "audio_extraction": extraction_seconds, "model_load": model_seconds,
                          "inference": inference_seconds, "alignment": alignment_seconds,
                          "total_excluding_download": total_seconds},
              "inference_rtf": inference_seconds / duration if not args.reuse_emissions else None,
              "total_rtf": total_seconds / duration if not args.reuse_emissions else None,
              "peak_rss_gib": getattr(memory, "peak_wset", memory.rss) / 2**30,
              "text_preserved": True, "valid_intervals": valid, "no_overlaps": monotonic,
              "greedy_diagnostic_text": decoded,
              "normalization": normalization, "chunks": chunks, "cues": results}
    if transcript_preparer:
        report["numeric_preparation"] = prepared_cues
        report["unknown_interval_policy"] = {"penalty": 0.5, "max_seconds": 5.0, "minimum_anchor_score": -2.0}
    report_path = args.output.with_suffix(".audit.json")
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: report[k] for k in ["cue_count", "audio_seconds", "seconds", "total_rtf", "peak_rss_gib", "text_preserved", "valid_intervals", "no_overlaps"]}, ensure_ascii=False, indent=2), flush=True)
    print(f"Wrote {args.output} and {report_path}", flush=True)
    review = [row["index"] for row in results if row["review_flags"]]
    if review:
        print(f"Review recommended for {len(review)} cues (first 20 IDs): {review[:20]}; scores are not calibrated confidence", flush=True)


if __name__ == "__main__":
    main()
