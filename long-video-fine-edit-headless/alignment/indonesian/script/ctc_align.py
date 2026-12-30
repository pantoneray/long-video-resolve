#!/usr/bin/env python3
"""CPU Indonesian CTC alignment using the project's shared alignment engine."""
from language_config import MODEL_ID, MODEL_REVISION, MODEL_PATH, WEIGHTS_SHA256, indonesian_text, normalize_text
from shared_engine import load_engine
from number_spans import prepare, validate

if __name__ == "__main__":
    load_engine("ctc_align.py").main(model_path=MODEL_PATH, model_id=MODEL_ID, model_revision=MODEL_REVISION,
          text_extractor=indonesian_text, text_normalizer=normalize_text,
          language="indonesian", expected_weights_sha256=WEIGHTS_SHA256,
          transcript_preparer=prepare, unknown_validator=validate)
