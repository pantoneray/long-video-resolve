#!/usr/bin/env python3
"""Run Polish CPU CTC alignment and output only the final display SRT."""
from pathlib import Path
from shared_engine import load_engine
from language_config import MODEL_PATH
# Resolve the Polish adapter before load_engine adds the shared source path.
from ctc_align import main as polish_ctc_main

CTC_SCRIPT = Path(__file__).with_name("ctc_align.py")


def run_alignment(media, input_srt, output=None, *, model=MODEL_PATH, ffmpeg='ffmpeg',
                  threads=8, alignment_mode='auto', traceback_memory_mib=128,
                  progress=None, work_dir=None):
    """Desktop API: apply the Polish language and numeric checks in-process."""
    return load_engine("align_srt.py").run_alignment(
        media, input_srt, output, model=model, ffmpeg=ffmpeg, threads=threads,
        alignment_mode=alignment_mode, traceback_memory_mib=traceback_memory_mib,
        progress=progress, work_dir=work_dir, ctc_runner=polish_ctc_main)

if __name__ == "__main__":
    load_engine("align_srt.py").main(ctc_script=CTC_SCRIPT, language="polish")
