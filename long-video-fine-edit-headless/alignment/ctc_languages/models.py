"""Pinned CPU acoustic models and compact CTC emissions."""
from dataclasses import dataclass
import hashlib
import math
import os
from pathlib import Path

import numpy as np
from scipy.special import log_softmax


SAMPLE_RATE = 16000


@dataclass(frozen=True)
class Model:
    repo: str
    revision: str
    weights: str
    sha256: str


OMNI = Model("EmreAkgul/omniASR-CTC-300M-v2-ONNX", "6c1096d65763f1d268a7ed61fe8874596f0a4eb8",
             "model.onnx", "5456d762fdd2f37de86999cddcd6829cee93ef0729f2cb485c5fc7830b0ebeeb")
SWEDISH = Model("KBLab/wav2vec2-large-voxrex-swedish", "ca70e31c06a2617bf7fe3b4fb5d387d2b19b2983",
                "model.safetensors", "d09f24c48fdb07865246e3cf06fc47c881ce911f02a6983bce70595ba417e02b")


def model_files(model, offline=False):
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
    from huggingface_hub import snapshot_download

    metadata = ["tokenizer.model"] if model == OMNI else [
        "config.json", "preprocessor_config.json", "tokenizer_config.json",
        "special_tokens_map.json", "vocab.json",
    ]
    folder = snapshot_download(
        model.repo, revision=model.revision, local_files_only=offline,
        allow_patterns=[*metadata, model.weights],
    )
    return Path(folder)


class AcousticModel:
    def __init__(self, spec, folder):
        self.spec = spec
        if spec == OMNI:
            from sentencepiece import SentencePieceProcessor

            tokenizer = folder / "tokenizer.model"
            verify_hash(tokenizer, "8aa11a1092142ef472537476ef6e76541123e2f0d789b79f3ebd119008240b1e")
            self.tokenizer = SentencePieceProcessor(model_file=str(tokenizer))
            self.blank = 0
            self.vocab_size = self.tokenizer.get_piece_size()
            self.delimiter = self.tokenizer.piece_to_id(" ")
            self.stride, self.field = 320, 400
            if self.delimiter == self.tokenizer.unk_id() or self.vocab_size != 10288:
                raise ValueError("OmniASR 分词器与 CTC 权重不匹配")
            return
        from transformers import AutoConfig, AutoProcessor

        config = AutoConfig.from_pretrained(folder, local_files_only=True)
        self.processor = AutoProcessor.from_pretrained(folder, local_files_only=True)
        self.tokenizer = self.processor.tokenizer
        self.blank = config.pad_token_id
        self.vocab_size = config.vocab_size
        self.uppercase = spec == SWEDISH
        self.delimiter = self.tokenizer.get_vocab()["|"]
        geometry = config
        self.stride = math.prod(geometry.conv_stride)
        field, step = 1, 1
        for kernel, stride in zip(geometry.conv_kernel, geometry.conv_stride):
            field += (kernel - 1) * step
            step *= stride
        self.field = field
        self.model = None

    def encode(self, words):
        if self.spec == OMNI:
            ids = self.tokenizer.encode(words)
            special = {self.tokenizer.unk_id(), self.tokenizer.pad_id(), self.tokenizer.eos_id(), self.blank}
        else:
            text = words.upper() if self.uppercase else words
            ids = self.tokenizer.encode(text, add_special_tokens=False)
            special = (set(self.tokenizer.all_special_ids) - {self.delimiter}) | {self.blank}
        if not ids or any(token in special or not 0 <= token < self.vocab_size for token in ids):
            raise ValueError(f"模型词表无法可靠编码 {words!r}")
        return ids

    def load(self, folder, threads):
        weight = folder / self.spec.weights
        verify_hash(weight, self.spec.sha256)
        if self.spec == OMNI:
            import onnxruntime

            options = onnxruntime.SessionOptions()
            options.intra_op_num_threads = threads
            self.model = onnxruntime.InferenceSession(
                str(weight), sess_options=options, providers=["CPUExecutionProvider"],
            )
            return
        import torch
        from transformers import AutoModelForCTC

        torch.set_num_threads(threads)
        self.model = AutoModelForCTC.from_pretrained(
            folder, local_files_only=True, dtype=torch.float32,
            use_safetensors=self.spec.weights.endswith(".safetensors"),
        ).eval()

    def logits(self, samples):
        if self.spec == OMNI:
            normalized = (samples - samples.mean()) / np.sqrt(samples.var() + np.float32(1e-5))
            return self.model.run(["logits"], {"audio": normalized[None, :]})[0][0]
        import torch

        inputs = self.processor(samples, sampling_rate=SAMPLE_RATE, return_tensors="pt", padding=False)
        with torch.inference_mode():
            return self.model(**inputs).logits[0].numpy()

    def emissions(self, audio, labels, has_unknowns):
        count = (len(audio) - self.field) // self.stride + 1
        if count <= 0:
            raise ValueError("音频太短，无法生成 CTC 时间帧")
        remap = np.full(self.vocab_size, -1, dtype=np.int32)
        remap[labels] = np.arange(len(labels))
        scores = np.empty((count, len(labels) + int(has_unknowns)), dtype=np.float32)
        greedy = np.empty(count, dtype=np.int32)
        core = SAMPLE_RATE * 30 // self.stride
        context = SAMPLE_RATE * 2 // self.stride
        for begin in range(0, count, core):
            end = min(count, begin + core)
            left = max(0, begin - context)
            right = min(count, end + context)
            samples = audio[left * self.stride:(right - 1) * self.stride + self.field]
            logits = self.logits(samples.astype(np.float32) / 32768.0)
            if logits.shape != (right - left, self.vocab_size):
                raise ValueError("模型输出帧数或词表大小与配置不符")
            full = log_softmax(logits[begin - left:end - left], axis=-1)
            best = np.argmax(full, axis=-1)
            scores[begin:end, :len(labels)] = full[:, labels]
            greedy[begin:end] = remap[best]
            if has_unknowns:
                scores[begin:end, -1] = full[np.arange(end - begin), best] - 0.5
            print(f"CPU {min(end * self.stride, len(audio)) / SAMPLE_RATE:.1f}/{len(audio) / SAMPLE_RATE:.1f}s", flush=True)
        times = (np.arange(count) * self.stride + (self.field - 1) / 2) / SAMPLE_RATE
        return scores, times, self.stride / SAMPLE_RATE, greedy


def verify_hash(path, expected):
    with path.open("rb") as handle:
        actual = hashlib.file_digest(handle, "sha256").hexdigest()
    if actual != expected:
        raise ValueError(f"模型文件 SHA-256 校验失败: {path}")
