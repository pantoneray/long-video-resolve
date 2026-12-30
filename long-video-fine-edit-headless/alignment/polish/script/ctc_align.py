"""Polish adapter for the shared CPU CTC engine."""
from language_config import MODEL_ID, MODEL_REVISION, MODEL_PATH, WEIGHTS_SHA256, polish_text, normalize_text
from shared_engine import load_engine
from number_spans import prepare, validate

def main(argv=None, progress=None):
    return load_engine('ctc_align.py').main(argv, progress=progress,
        model_path=MODEL_PATH, model_id=MODEL_ID,
        model_revision=MODEL_REVISION, text_extractor=polish_text,
        text_normalizer=normalize_text, language='polish', expected_weights_sha256=WEIGHTS_SHA256,
        transcript_preparer=prepare, unknown_validator=validate)


if __name__ == '__main__':
    main()
