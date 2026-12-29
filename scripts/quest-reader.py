"""Offline MiniLM training and CPU inference. See docs/quest-reader.md."""

import argparse
import hashlib
import json
import random
import resource
import time
from pathlib import Path

import torch
from safetensors.torch import load_model, save_model
from torch import nn
from transformers import AutoModel, AutoTokenizer, get_linear_schedule_with_warmup

from wowswarm.evaluation.quest_dataset import FLAGS, ROLES, gold, scored, text

SEED = 4831


class Reader(nn.Module):
    """Independent BIO tags allow an item to be both supplied and required."""

    def __init__(self, base):
        super().__init__()
        self.encoder = AutoModel.from_pretrained(
            base, local_files_only=True, add_pooling_layer=False
        )
        n = self.encoder.config.hidden_size
        self.dropout = nn.Dropout(0.1)
        self.tags = nn.Linear(n, len(ROLES) * 3)
        self.flags = nn.Linear(n, len(FLAGS))

    def forward(self, ids, mask):
        h = self.dropout(self.encoder(input_ids=ids, attention_mask=mask).last_hidden_state)
        return self.tags(h).unflatten(-1, (len(ROLES), 3)), self.flags(h[:, 0])


def tokenize(tok, docs):
    x = tok(
        docs, return_offsets_mapping=True, padding=True, pad_to_multiple_of=8, return_tensors="pt"
    )
    if x.input_ids.size(1) > 512:
        raise ValueError("Document exceeds the encoder context")
    return x


def inputs(tok, rows, device):
    x = tokenize(tok, [text(r) for r in rows])
    return (x.input_ids.to(device), x.attention_mask.to(device), x.offset_mapping.tolist())


def supervision(rows, offsets, device):
    tags = torch.zeros(len(rows), len(offsets[0]), len(ROLES), dtype=torch.long)
    for i, (r, mapping) in enumerate(zip(rows, offsets, strict=True)):
        starts = {a: j for j, (a, b) in enumerate(mapping) if a < b}
        ends = {b: j for j, (a, b) in enumerate(mapping) if a < b}
        for j, (a, b) in enumerate(mapping):
            if a == b:
                tags[i, j] = -100
        for k, role in enumerate(ROLES):
            # Missing script/recipient links are not negative examples.
            if not scored(r, role):
                tags[i, :, k] = -100
                continue
            for a, b in r["spans"][role]:
                if a not in starts or b not in ends:
                    raise ValueError(f"Misaligned label {r['id']} {role} {a, b}")
                tags[i, starts[a], k] = 1
                tags[i, starts[a] + 1 : ends[b] + 1, k] = 2
    flags = torch.tensor([[float(r["flags"][k]) for k in FLAGS] for r in rows])
    return tags.to(device), flags.to(device)


def decode(doc, mapping, pred, flags):
    names = {k: set() for k in ROLES}
    for k, role in enumerate(ROLES):
        start = None
        end = 0
        for (a, b), tags in zip(mapping, pred, strict=True):
            label = tags[k] if a < b else 0
            if start is not None and label != 2:
                names[role].add(doc[start:end].casefold())
                start = None
            if label:
                if start is None:
                    start = a
                end = b
    return dict(
        names={k: sorted(v) for k, v in names.items()},
        flags={k: bool(f > 0) for k, f in zip(FLAGS, flags, strict=True)},
    )


def micro_f1(rows, preds):
    tp = fp = fn = 0
    for r, p in zip(rows, preds, strict=True):
        for k, g in gold(r).items():
            if not scored(r, k):
                continue
            s = set(p["names"][k])
            tp += len(s & g)
            fp += len(s - g)
            fn += len(g - s)
    return 2 * tp / max(1, 2 * tp + fp + fn)


@torch.inference_mode()
def predict(model, inputs_, rows):
    model.eval()
    ids, mask, offsets = inputs_
    out = []
    for i in range(0, len(rows), 64):
        tags, flags = model(ids[i : i + 64], mask[i : i + 64])
        for j, (t, f) in enumerate(zip(tags.argmax(-1).tolist(), flags.tolist(), strict=True)):
            out.append(decode(text(rows[i + j]), offsets[i + j], t, f))
    return out


def train(args, model, tok, data):
    device = torch.device(args.device)
    model.to(device)
    train_rows = [r for r in data if r["split"] == "train"]
    dev_rows = [r for r in data if r["split"] == "dev"]
    ids, mask, offsets = inputs(tok, train_rows, device)
    tags, flags = supervision(train_rows, offsets, device)
    dev = inputs(tok, dev_rows, device)
    ce = nn.CrossEntropyLoss(weight=torch.tensor([1.0, 8.0, 6.0], device=device))
    bce = nn.BCEWithLogitsLoss(
        pos_weight=((1 - flags.mean(0)) / flags.mean(0).clamp_min(0.001)).sqrt().clamp(1, 8)
    )
    opt = torch.optim.AdamW(
        [
            dict(params=model.encoder.parameters(), lr=4e-5),
            dict(params=[*model.tags.parameters(), *model.flags.parameters()], lr=0.001),
        ]
    )
    steps = ((len(train_rows) + 31) // 32) * args.epochs
    sched = get_linear_schedule_with_warmup(opt, steps // 12, steps)
    best = -1
    history = []
    order = list(range(len(train_rows)))
    lengths = mask.sum(1).tolist()
    rng = random.Random(SEED)
    for epoch in range(args.epochs):
        model.train()
        start = time.monotonic()
        rng.shuffle(order)
        order.sort(key=lambda i: lengths[i] // 32)
        batches = [order[i : i + 32] for i in range(0, len(order), 32)]
        rng.shuffle(batches)
        for batch in batches:
            n = 8 * ((max(lengths[i] for i in batch) + 7) // 8)
            idx = torch.tensor(batch, device=device)
            opt.zero_grad(set_to_none=True)
            with torch.autocast(device.type, dtype=torch.bfloat16, enabled=device.type == "cuda"):
                p, y = model(ids[idx, :n], mask[idx, :n])
                loss = ce(p.flatten(0, 2), tags[idx, :n].flatten()) + 0.5 * bce(y, flags[idx])
            loss.backward()
            nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()
            sched.step()
        f1 = micro_f1(dev_rows, predict(model, dev, dev_rows))
        history.append(dict(epoch=epoch + 1, dev_f1=f1, seconds=time.monotonic() - start))
        print(history[-1], flush=True)
        if f1 > best:
            best = f1
            save_model(model, str(args.output / "reader.safetensors"))
        (args.output / "history.json").write_text(json.dumps(history, indent=2))


@torch.inference_mode()
def evaluate(args, model, tok, data):
    weights = args.output.parent if args.int8 else args.output
    load_model(model, str(weights / "reader.safetensors"))
    if args.int8:
        model = torch.ao.quantization.quantize_dynamic(model, {nn.Linear}, dtype=torch.qint8)
    model.eval()
    rows = [r for r in data if r["split"] == "test"]
    random.Random(SEED).shuffle(rows)

    def one(doc):
        x = tokenize(tok, [doc])
        p, y = model(x.input_ids, x.attention_mask)
        return decode(doc, x.offset_mapping[0].tolist(), p[0].argmax(-1).tolist(), y[0].tolist())

    for r in rows[:10]:
        one(text(r))
    results = []
    for r in rows:
        start = time.perf_counter_ns()
        prediction = one(text(r))
        ms = (time.perf_counter_ns() - start) / 1e6
        results.append(dict(id=r["id"], ms=ms, **prediction))
    (args.output / "predictions.json").write_text(json.dumps(results))
    print(
        "Test micro F1",
        micro_f1(rows, results),
        "peak MiB",
        resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["train", "evaluate"])
    parser.add_argument("dataset", type=Path)
    parser.add_argument("base", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--epochs", type=int, default=10)
    parser.add_argument("--int8", action="store_true", help="Benchmark dynamic int8 CPU inference")
    args = parser.parse_args()
    if args.int8 and args.command != "evaluate":
        parser.error("--int8 is only for evaluation")
    torch.manual_seed(SEED)
    torch.set_num_threads(2)
    torch.set_num_interop_threads(1)
    args.output.mkdir(exist_ok=True, parents=True)
    data = [json.loads(line) for line in args.dataset.read_text().splitlines()]
    tok = AutoTokenizer.from_pretrained(args.base, local_files_only=True)
    model = Reader(args.base)
    print(sum(p.numel() for p in model.parameters()), "parameters", flush=True)
    if args.command == "train":
        manifest = dict(
            seed=SEED,
            roles=ROLES,
            flags=FLAGS,
            epochs=args.epochs,
            dataset=hashlib.sha256(args.dataset.read_bytes()).hexdigest(),
            base=hashlib.sha256((args.base / "model.safetensors").read_bytes()).hexdigest(),
        )
        (args.output / "manifest.json").write_text(json.dumps(manifest, indent=2))
        train(args, model, tok, data)
    else:
        manifest = json.loads((args.output / "manifest.json").read_text())
        if (
            manifest["dataset"] != hashlib.sha256(args.dataset.read_bytes()).hexdigest()
            or manifest["base"]
            != hashlib.sha256((args.base / "model.safetensors").read_bytes()).hexdigest()
            or manifest["roles"] != list(ROLES)
            or manifest["flags"] != list(FLAGS)
        ):
            parser.error("Dataset, base checkpoint or reader schema differs from training")
        if args.int8:
            args.output = args.output / "int8"
            args.output.mkdir(exist_ok=True)
            (args.output / "manifest.json").write_text(
                json.dumps(dict(manifest, int8=True), indent=2)
            )
        evaluate(args, model, tok, data)


if __name__ == "__main__":
    main()
