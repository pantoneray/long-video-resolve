"""Bundled target-only SRT aligners. Preparation never registers a verified language."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import wave

SKILL = Path(__file__).resolve().parents[1]
ROOT = SKILL / "alignment"
VENDOR = SKILL / "vendor/long-video-resolve-fine-edit/scripts"
sys.path.insert(0, str(VENDOR))
from fine_platform import file_lock
from team_ctc_models import MODELS
from team_ctc_adapter import sha

LANG = dict(de="german", fr="french", he="hebrew", id="indonesian", it="italian",
            mg="malagasy", mn="mongolian", my="burmese", ta="tamil", tr="turkish",
            uk="ukrainian", sv="swedish", ar="arabic", hi="hindi", yue="cantonese",
            pl="polish", ja="japanese", ru="russian", es="spanish", pt="portuguese")
MFA = {"hi", "es", "yue"}
MODELS = {**MODELS,
    "arabic": dict(repo="jonatasgrosman/wav2vec2-large-xlsr-53-arabic",
                   revision="af46c2d8531b8dcbb5e23b952f739b372c2e5d2d",
                   hashes={"pytorch_model.bin": "a0b26f6d9d3edfde1784aef863c192a8cc1e438a23b45910ab648531ebe1857b"}),
    "polish": dict(repo="jonatasgrosman/wav2vec2-large-xlsr-53-polish",
                   revision="6b1cea36bd8bc5f65ec8081667cd9c0207d51970",
                   hashes={"pytorch_model.bin": "1bd2a29f3b6093cc7a0f9ad39d56b5b11ae00f588878035e117e379dd3c204a6"}),
    "swedish": dict(repo="KBLab/wav2vec2-large-voxrex-swedish",
                    revision="ca70e31c06a2617bf7fe3b4fb5d387d2b19b2983",
                    files=["config.json", "preprocessor_config.json", "tokenizer_config.json",
                           "special_tokens_map.json", "vocab.json", "model.safetensors"],
                    hashes={"model.safetensors": "d09f24c48fdb07865246e3cf06fc47c881ce911f02a6983bce70595ba417e02b"})}
LOCK = Path.home() / ".cache/resolve-fine/alignment.lock"


def group(code):
    return LANG[code] if code in MFA or code in {"id", "pl", "ar", "sv"} else "omni"


def fingerprint():
    paths = [*ROOT.rglob("*.py"), Path(__file__), VENDOR/"team_ctc_worker.py",
             VENDOR/"team_ctc_adapter.py", VENDOR/"team_ctc_models.py"]
    files = {p.relative_to(SKILL).as_posix(): sha(p) for p in sorted(paths)}
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def retry(fn):
    for n in range(3):
        try:
            return fn()
        except Exception as exc:
            print(json.dumps(dict(stage="alignment-cache", attempt=n+1, error=type(exc).__name__)), file=sys.stderr)
            if n == 2:
                raise
            time.sleep(2**n)


def model_folder(spec, download):
    os.environ.update(HF_HUB_DISABLE_XET="1", HF_HUB_ETAG_TIMEOUT="20", HF_HUB_DOWNLOAD_TIMEOUT="60")
    from huggingface_hub import snapshot_download
    files = spec.get("files", MODELS["indonesian"]["files"])
    def fetch():
        return Path(snapshot_download(spec["repo"], revision=spec["revision"], local_files_only=not download,
                                      allow_patterns=files, max_workers=2))
    folder = retry(fetch) if download else fetch()
    for name in set(files) - {"tokenizer_config.json", "special_tokens_map.json"}:
        if not (folder/name).is_file():
            raise FileNotFoundError(f"模型缓存不完整 {name}")
    for name, digest in spec["hashes"].items():
        if sha(folder/name) != digest:
            raise ValueError(f"模型校验失败 {name}")
    return folder


def prepare(args):
    code = args.lang
    engine = group(code)
    if args.config.exists():
        raise FileExistsError("请使用新配置路径，保留原版本")
    if not shutil.which("ffmpeg"):
        raise RuntimeError("缺少 FFmpeg")
    if code in MFA:
        if not shutil.which("mfa"):
            raise RuntimeError("缺少 Montreal Forced Aligner，请激活 MFA 环境")
        if code == "yue":
            sys.path.insert(0, str(ROOT/"cantonese"))
            import align_srt as yue
            os.environ["ALIGNMENT_PREPARE"] = "1" if args.download else "0"
            for model in (yue.ASR_REPO, yue.ALIGNER_REPO):
                fetch = lambda: yue.ensure_qwen_model(model, yue.qwen_models_dir(), lambda *_: None, 0, 1)
                retry(fetch) if args.download else fetch()
            yue.ensure_resources("v1")
            folder = yue.CACHE
        else:
            if not args.model_dir:
                raise ValueError("需要 --model-dir 指定模型目录")
            folder = args.model_dir.resolve()
            for name in (["Hindi_All_Acoustic.zip"] if code == "hi" else ["spanish_mfa.dict", "spanish_mfa.zip"]):
                if not (folder/name).is_file():
                    raise FileNotFoundError(folder/name)
    else:
        folder = model_folder(MODELS[engine], args.download)
    pin = fingerprint()
    cfg = dict(language_code=code, method="acoustic", version="bundled-v1-"+pin[:16],
               output_timing="raw-acoustic", display_policy_applied=False, timeout=14500,
               argv=[sys.executable, "-B", str(Path(__file__).resolve()), "run", "--lang", code,
                     "--model-dir", str(folder), "--source", pin, "--audio", "{audio}", "--target", "{target}",
                     "--aligned", "{aligned}", "--report", "{report}"])
    args.config.parent.mkdir(parents=True, exist_ok=True)
    with args.config.open("x", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    print(json.dumps(dict(language=code, status="pending-sample", config=str(args.config), verified=False)))


def mfa_run(args, tmp):
    import srt
    code, folder = args.lang, args.model_dir
    path = ROOT / LANG[code]
    env = dict(os.environ, PATH=str(Path(sys.executable).parent)+os.pathsep+os.environ.get("PATH",""),
               ALIGNMENT_PREPARE="0", ALIGNMENT_YUE_ROOT=str(folder),
               QWEN_MODELS_ROOT=str(folder/"models"), HF_HUB_OFFLINE="1")
    source = list(srt.parse(args.target.read_text(encoding="utf-8-sig")))
    single = tmp/"target.srt"
    # The Spanish MFA parser consumes just the first line of each cue.
    text = [" ".join(c.content.splitlines()) if code == "es" else c.content for c in source]
    for c, value in zip(source, text):
        c.content = value
    single.write_text(srt.compose(source, reindex=False, strict=False), encoding="utf-8")
    output = tmp/"out.srt"
    if code == "yue":
        cmd = [path/"align_srt.py", single, args.audio, "-o", output, "--clean"]
    else:
        cmd = [path/("script/align_srt.py" if code == "hi" else "align_srt.py"),
               "--srt", single, "--media", args.audio, "--output", output]
        cmd += ["--raw", "--model", folder/"Hindi_All_Acoustic.zip"] if code=="hi" else ["--model-dir", folder]
    subprocess.run([sys.executable, "-B", *cmd], env=env, cwd=tmp, timeout=14400, check=True)
    candidate = list(srt.parse(output.read_text(encoding="utf-8-sig")))
    original = list(srt.parse(args.target.read_text(encoding="utf-8-sig")))
    if not candidate or [(c.index,c.content) for c in candidate] != [(c.index,c.content) for c in source]:
        raise ValueError("MFA 返回的编号、条数或文字改变")
    with wave.open(str(args.audio), "rb") as wav:
        duration = wav.getnframes()*1000//wav.getframerate()
    raw = []
    end = 0
    for old, new in zip(original, candidate, strict=True):
        start, stop = [round(t.total_seconds()*1000) for t in (new.start,new.end)]
        if not end <= start < stop <= duration:
            raise ValueError("MFA 结果越界或重叠，须复核")
        end = stop
        old.start, old.end = new.start, new.end
        raw.append(dict(cue_id=str(old.index), start_ms=start, end_ms=stop))
    aligned = srt.compose(original, reindex=False, strict=False).encode("utf-8")
    # MFA does not supply an independent greedy decode. Require the existing review workflow.
    checks = {name: dict(cue_id=raw[i]["cue_id"], matched=False, evidence="MFA 待人工听审")
              for name, i in (("head",0),("middle",len(raw)//2),("tail",-1))}
    report = dict(schema=1, language_code=code, method="acoustic", status="needs-acoustic-review",
                  audio_sha256=sha(args.audio), target_sha256=sha(args.target), aligned_sha256=hashlib.sha256(aligned).hexdigest(),
                  checkpoints=checks, human_reviewed=False, raw_intervals=raw, output_timing="raw-acoustic",
                  display_policy_applied=False, raw_timing_provenance=dict(fields=["raw_start","raw_end"]),
                  team_audit=dict(engine=LANG[code], source=args.source, candidate_sha256=sha(output),
                                  cues=[dict(index=r["cue_id"], raw_start=r["start_ms"]/1000,
                                             raw_end=r["end_ms"]/1000) for r in raw]))
    args.aligned.write_bytes(aligned)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")


def run(args):
    if args.source != fingerprint():
        raise ValueError("拍屏工具已更新，请重新生成该语种配置")
    if args.report == args.aligned or any(p.exists() or p.is_symlink() for p in (args.aligned, args.report)):
        raise ValueError("拍屏结果和报告须使用两个不同的新路径")
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory)
        if args.lang in MFA:
            with file_lock(LOCK, wait=True, timeout=14400, error_cls=BlockingIOError):
                return mfa_run(args, tmp)
        engine = group(args.lang)
        runtime = dict(bundled=True, source_root=str(ROOT), source_files={}, bundled_source_sha256=args.source,
                       language_code=args.lang, directory=LANG[args.lang], model_group=engine,
                       model=MODELS[engine], model_folder=str(args.model_dir), ffmpeg=shutil.which("ffmpeg"),
                       inference_lock=str(LOCK))
        args.runtime = tmp/"runtime.json"
        args.runtime.write_text(json.dumps(runtime), encoding="utf-8")
        args.language_code = args.lang
        from team_ctc_adapter import run as ctc_run
        ctc_run(args)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("list")
    prep = sub.add_parser("prepare")
    prep.add_argument("--config", type=Path, required=True)
    prep.add_argument("--download", action="store_true", help="允许下载公开模型")
    runner = sub.add_parser("run")
    for p in (prep,runner):
        p.add_argument("--lang", choices=LANG, required=True)
        p.add_argument("--model-dir", type=Path, required=p is runner)
    runner.add_argument("--source", required=True)
    for field in ("audio","target","aligned","report"):
        runner.add_argument("--"+field, type=lambda s: Path(s).absolute(), required=True)
    args = parser.parse_args()
    if args.action == "list":
        print(json.dumps({c:dict(language=n, engine=group(c), experimental=c in {"ja","ru"},
                                 subtitle_profile=c!="pt") for c,n in LANG.items()}, indent=2))
        return
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    if args.action == "prepare":
        with file_lock(LOCK, error_cls=BlockingIOError):
            prepare(args)
    else:
        run(args)


if __name__ == "__main__":
    main()
