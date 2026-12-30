#!/usr/bin/env python3
"""Run Indonesian CPU CTC alignment and output only the final display SRT."""
from pathlib import Path
from shared_engine import load_engine

CTC_SCRIPT = Path(__file__).with_name("ctc_align.py")

if __name__ == "__main__":
    load_engine("align_srt.py").main(ctc_script=CTC_SCRIPT, language="indonesian")
