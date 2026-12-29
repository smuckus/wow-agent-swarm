"""Frozen CPU checkpoint used by local agents and the training script."""

import hashlib
import json
import os
from functools import cache
from pathlib import Path

import torch
from safetensors.torch import load_model
from torch import nn
from transformers import AutoModel, AutoTokenizer

CHECKPOINT = "b37eb0f1f313b8e23872d4233c7b879014a9d70837110f97c6f2ac54d5ece198"


class Ranker(nn.Module):
    def __init__(self, base):
        super().__init__()
        self.encoder = AutoModel.from_pretrained(
            base, local_files_only=True, add_pooling_layer=False
        )
        self.score = nn.Sequential(nn.Dropout(0.1), nn.Linear(self.encoder.config.hidden_size, 1))

    def forward(self, inputs):
        h = self.encoder(**inputs).last_hidden_state
        return self.score(h[:, 0]).squeeze(-1)


def encode(tok, pairs):
    x = tok(pairs, padding=True, pad_to_multiple_of=8, return_tensors="pt")
    if x.input_ids.shape[1] > 512:
        raise ValueError("Quest and candidate exceed encoder context")
    return x


@cache
def load():
    root = Path(
        os.environ.get(
            "WOWSWARM_RANKER_ROOT", Path.home() / ".local/share/wowswarm/benchmarks/local-tasks"
        )
    )
    base = root / "quest-items/minilm"
    run = root / "action-ranker/run"
    weights = run / "ranker.safetensors"
    calibration = json.loads((run / "calibration.json").read_text())
    with weights.open("rb") as f:
        if (
            hashlib.file_digest(f, "sha256").hexdigest() != CHECKPOINT
            or calibration["checkpoint"] != CHECKPOINT
        ):
            raise ValueError("Wrong MiniLM ranker or calibration")
    torch.set_num_threads(1)
    tok = AutoTokenizer.from_pretrained(base, local_files_only=True)
    model = Ranker(base)
    load_model(model, str(weights))
    model.eval()

    @torch.inference_mode()
    def score(pairs):
        return model(encode(tok, pairs)).tolist()

    return score, calibration["dev_threshold"]
