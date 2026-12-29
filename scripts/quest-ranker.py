"""Fit and benchmark the optional CPU action ranker. See docs/quest-ranker.md."""

import argparse
import hashlib
import json
import random
import time
from pathlib import Path

import torch
from safetensors.torch import load_model, save_model
from torch import nn
from transformers import AutoTokenizer, get_linear_schedule_with_warmup

from wowswarm.evaluation.quest_actions import pair
from wowswarm.evaluation.quest_dataset import text
from wowswarm.evaluation.quest_ranker import Ranker, encode

SEED = 4831


def train(args, model, tok, data, quests):
    device = args.device
    model.to(device)
    groups = [g for g in data if g["split"] in ("train", "dev")]
    width = 6
    pairs = [pair(text(quests[g["id"]]), g["complete"], a) for g in groups for a in g["candidates"]]
    x = encode(tok, pairs)
    lengths = x.attention_mask.sum(1).view(-1, width).amax(1).tolist()
    tokens = {k: v.view(len(groups), width, -1).to(device) for k, v in x.items()}
    labels = torch.tensor([g["correct"] for g in groups], device=device)
    print(len(groups), "groups, max tokens", max(lengths), flush=True)

    def scores(batch):
        n = ((max(lengths[i] for i in batch) + 7) // 8) * 8
        idx = torch.tensor(batch, device=device)
        inputs = {k: v[idx, :, :n].flatten(0, 1) for k, v in tokens.items()}
        return model(inputs).view(-1, width), labels[idx]

    # Repeat rare tasks only within training. The dev and test distributions are intact.
    repeats = {"direct_kill_counter": 3, "item_required_target": 12, "spell_script_target": 8}
    order = [
        i
        for i, g in enumerate(groups)
        if g["split"] == "train"
        for _ in range(repeats.get(g["proof"], 1))
    ]
    dev = sorted((i for i, g in enumerate(groups) if g["split"] == "dev"), key=lengths.__getitem__)
    opt = torch.optim.AdamW(
        [
            dict(params=model.encoder.parameters(), lr=3e-5),
            dict(params=model.score.parameters(), lr=0.0004),
        ]
    )
    size = 8
    steps = ((len(order) + size - 1) // size) * args.epochs
    sched = get_linear_schedule_with_warmup(opt, steps // 12, steps)
    rng = random.Random(SEED)
    history = []
    best = -1
    for epoch in range(args.epochs):
        model.train()
        start = time.monotonic()
        rng.shuffle(order)
        order.sort(key=lambda i: lengths[i] // 32)
        batches = [order[i : i + size] for i in range(0, len(order), size)]
        rng.shuffle(batches)
        for b in batches:
            opt.zero_grad(set_to_none=True)
            with torch.autocast(device, dtype=torch.bfloat16, enabled=device == "cuda"):
                pred, gold = scores(b)
                loss = nn.functional.cross_entropy(pred, gold)
            loss.backward()
            nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()
            sched.step()
        model.eval()
        correct = 0
        with torch.inference_mode():
            for i in range(0, len(dev), 16):
                pred, gold = scores(dev[i : i + 16])
                correct += int((pred.argmax(1) == gold).sum())
        history.append(
            dict(epoch=epoch + 1, dev=correct / len(dev), seconds=time.monotonic() - start)
        )
        print(history[-1], flush=True)
        if correct > best:
            best = correct
            save_model(model, str(args.output / "ranker.safetensors"))
        (args.output / "history.json").write_text(json.dumps(history, indent=2))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def methods(base, reader_path, ranker_path):
    """Initialize once, outside inference timing. Scores are for ordering only."""
    import runpy
    import sys

    sys.path.insert(0, str(Path(__file__).parent))

    from quest_regex_baseline import _NAME, _RECIPIENT, _mentions, uses

    reader_code = runpy.run_path(str(Path(__file__).with_name("quest-reader.py")))
    tok = AutoTokenizer.from_pretrained(base, local_files_only=True)
    reader = reader_code["Reader"](base)
    load_model(reader, str(reader_path / "reader.safetensors"))
    reader.eval()
    ranker = Ranker(base)
    load_model(ranker, str(ranker_path / "ranker.safetensors"))
    ranker.eval()

    def regex(row, complete, actions):
        obj = row["objective"]
        recipient = _RECIPIENT.search(obj)
        leads = _NAME.findall(obj)[:2]
        targets = set()
        tool = next((a for a in actions if a["skill"] == "use"), None)
        if tool:
            # Match the local planner on the very same candidates. Equal
            # distances preserve the input order, nearest first for live probes.
            state = dict(
                inventory=[
                    dict(
                        entry=1,
                        activation=dict(
                            description=tool["tooltip"],
                            implicit=tool["implicit"],
                            proximity=tool["implicit"],
                        ),
                    )
                ],
                nearby=[
                    dict(type="creature", name=a["target"], alive=a["alive"], distance=1, guid=i)
                    for i, a in enumerate(actions)
                    if a["skill"] == "use"
                ],
            )
            info = dict(source_item_id=1, objective_text=obj, details=row["details"])
            targets = {u.guid for u in uses(state, info)}
        scores = []
        for i, a in enumerate(actions):
            if a["skill"] == "turn_in":
                scores.append(
                    int(
                        bool(
                            complete
                            and recipient
                            and recipient[1].casefold() == a["target"].casefold()
                        )
                    )
                )
            elif a["skill"] == "fight":
                scores.append(
                    max(
                        (
                            2 - j
                            for j, n in enumerate(leads)
                            if not complete and _mentions(n, a["target"])
                        ),
                        default=0,
                    )
                )
            else:
                scores.append(int(i in targets))
        return scores

    @torch.inference_mode()
    def extractor(row, complete, actions):
        doc = text(row)
        x = reader_code["tokenize"](tok, [doc])
        p, y = reader(x.input_ids, x.attention_mask)
        result = reader_code["decode"](
            doc, x.offset_mapping[0].tolist(), p[0].argmax(-1).tolist(), y[0].tolist()
        )
        roles = {"fight": "creature", "turn_in": "recipient", "use": "tool_target"}
        return [
            int(
                (a["skill"] == "turn_in") == complete
                and any(_mentions(n, a["target"]) for n in result["names"][roles[a["skill"]]])
            )
            for a in actions
        ]

    @torch.inference_mode()
    def rank(row, complete, actions):
        doc = text(row)
        return ranker(encode(tok, [pair(doc, complete, a) for a in actions])).tolist()

    return {"regex": regex, "extractor": extractor, "ranker": rank}


def order(method, scores):
    # A missing string match is an abstention. No fallback to a random target.
    return sorted(
        (i for i, v in enumerate(scores) if method == "ranker" or v > 0), key=lambda i: -scores[i]
    )


def evaluate(args, data, quests):
    import math
    from collections import defaultdict

    reader = json.loads((args.reader / "manifest.json").read_text())
    if reader["dataset"] != digest(args.quests) or reader["base"] != digest(
        args.base / "model.safetensors"
    ):
        raise ValueError("Reader and ranker must use the same data and base")
    policies = methods(args.base, args.reader, args.output)
    test = [g for g in data if g["split"] == "test"]
    random.Random(SEED).shuffle(test)
    decisions = []
    for i, g in enumerate(test[:10] + test):
        r = quests[g["id"]]
        decision = dict(
            id=r["id"], family=r["family"], title=r["title"], proof=g["proof"], correct=g["correct"]
        )
        for name, policy in policies.items():
            started = time.perf_counter_ns()
            scores = policy(r, g["complete"], g["candidates"])
            ranking = order(name, scores)
            elapsed = (time.perf_counter_ns() - started) / 1e6
            decision[name] = dict(ranking=ranking, ms=elapsed, scores=scores)
        if i >= 10:
            decisions.append(decision)
    (args.output / "decisions.json").write_text(json.dumps(decisions, indent=2))
    metrics = {}
    for kind in ["all", *sorted({d["proof"] for d in decisions})]:
        selected = [d for d in decisions if d["proof"] == kind or kind == "all"]
        result = {}
        for name in policies:
            timings = sorted(d[name]["ms"] for d in selected)
            by_family = defaultdict(list)
            for d in selected:
                by_family[d["family"]].append(d["correct"] in d[name]["ranking"][:1])
            result[name] = dict(
                n=len(selected),
                families=len(by_family),
                top1=sum(sum(v) for v in by_family.values()),
                top3=sum(d["correct"] in d[name]["ranking"][:3] for d in selected),
                abstain=sum(not d[name]["ranking"] for d in selected),
                family_mean=sum(sum(v) / len(v) for v in by_family.values()) / len(by_family),
                **{f"p{p}_ms": timings[math.ceil(len(timings) * p / 100) - 1] for p in (50, 95)},
            )
        metrics[kind] = result
        print(kind, result)
    (args.output / "metrics.json").write_text(json.dumps(metrics, indent=2))


def calibrate(args, data, quests):
    """Exploratory refusal threshold using only the dev split for calibration."""
    policies = methods(args.base, args.reader, args.output)
    negatives = []
    for g in data:
        if g["split"] == "dev":
            scores = policies["ranker"](quests[g["id"]], g["complete"], g["candidates"])
            scores.pop(g["correct"])
            negatives.append(max(scores))
    threshold = sorted(negatives)[int(0.95 * len(negatives))]
    calibration = dict(
        dev_threshold=threshold,
        dev_size=len(negatives),
        checkpoint=digest(args.output / "ranker.safetensors"),
    )
    (args.output / "calibration.json").write_text(json.dumps(calibration, indent=2))
    print(calibration)


def diagnose(args, data, quests):
    from wowswarm.evaluation.quest_dataset import mentions

    test = {(g["id"], g["proof"]): g for g in data if g["split"] == "test"}
    decisions = json.loads((args.output / "decisions.json").read_text())
    stats = json.loads((args.output / "calibration.json").read_text())
    if stats["checkpoint"] != digest(args.output / "ranker.safetensors"):
        raise ValueError("Calibration used a different checkpoint")
    threshold = stats["dev_threshold"]
    previous = {
        a["target"].casefold() for g in data if g["split"] != "test" for a in g["candidates"]
    }
    for d in decisions:
        g = test[d["id"], d["proof"]]
        doc = text(quests[d["id"]])
        labels = {a["target"] for a in g["candidates"] if any(mentions(doc, a["target"]))}
        d["unseen_candidate"] = g["candidates"][g["correct"]]["target"].casefold() not in previous
        d["several_names"] = len(labels) > 1
        d["unnamed"] = g["candidates"][g["correct"]]["target"] not in labels
        d["tool"] = g["proof"] in ("item_required_target", "spell_script_target")
        d["gated"] = dict(
            ranking=[i for i in d["ranker"]["ranking"] if d["ranker"]["scores"][i] > threshold]
        )
    for k in ("all", "several_names", "unnamed", "unseen_candidate", "tool"):
        part = [d for d in decisions if k == "all" or d[k]]
        stats[k] = {"n": len(part)}
        for m in ("regex", "extractor", "ranker", "gated"):
            # The cross-encoder scores each candidate independently. Holding
            # inputs fixed, removing the positive leaves the same score order.
            stats[k][m] = dict(
                top1=sum(d["correct"] in d[m]["ranking"][:1] for d in part),
                abstain=sum(not d[m]["ranking"] for d in part),
                wrong_if_missing=sum(any(i != d["correct"] for i in d[m]["ranking"]) for d in part),
            )
    (args.output / "diagnostics.json").write_text(json.dumps(stats, indent=2))
    print(stats)


def update_cost(args, data, quests):
    """Time fresh optimizer steps on train cases. Never write benchmark weights."""
    import resource
    import statistics

    base = args.base
    groups = [g for g in data if g["split"] == "train"]
    random.Random(6282).shuffle(groups)
    groups = groups[:32]
    tokens = AutoTokenizer.from_pretrained(base, local_files_only=True)
    model = Ranker(base)
    load_model(model, str(args.output / "ranker.safetensors"))
    print("PARAMS", sum(p.numel() for p in model.parameters()))
    xs = []
    for g in groups:
        pairs = [pair(text(quests[g["id"]]), g["complete"], c) for c in g["candidates"]]
        xs.append(encode(tokens, pairs))
    device = args.device
    model.to(device)
    labels = torch.tensor([g["correct"] for g in groups], device=device)

    def now():
        if device == "cuda":
            torch.cuda.synchronize()
        return time.perf_counter()

    if device == "cpu":
        model.eval()
        with torch.no_grad():
            started = now()
            features = torch.stack([model.encoder(**x).last_hidden_state[:, 0].clone() for x in xs])
            print(
                "encode 32 decisions, sec",
                now() - started,
                "bytes/decision",
                features[0].numel() * features.element_size(),
            )
        h = model.score
        opt = torch.optim.AdamW(h.parameters(), lr=0.0004)
        for count in [1, 8, 32]:
            times = []
            for _ in range(51):
                t = now()
                for _epoch in range(3):
                    opt.zero_grad(set_to_none=True)
                    loss = torch.nn.functional.cross_entropy(
                        h(features[:count]).squeeze(-1), labels[:count]
                    )
                    loss.backward()
                    opt.step()
                times.append(1000 * (now() - t))
            print(
                "head ms, 3 epochs",
                count,
                statistics.median(times[1:]),
                "p95",
                sorted(times[1:])[47],
            )
    model.train()
    opt = torch.optim.AdamW(model.parameters(), lr=0.00003)

    def update(start, count):
        batch = {
            k: torch.nn.utils.rnn.pad_sequence(
                [v for x in xs[start : start + count] for v in x[k]], batch_first=True
            ).to(device)
            for k in xs[0]
        }
        opt.zero_grad(set_to_none=True)
        with torch.autocast(device, dtype=torch.bfloat16, enabled=device == "cuda"):
            loss = torch.nn.functional.cross_entropy(
                model(batch).view(count, 6), labels[start : start + count]
            )
        loss.backward()
        torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
        opt.step()

    for count in [1, 8] if device == "cuda" else [1]:
        times = []
        for i in range(25 if device == "cuda" else 7):
            t = now()
            update((i * count) % 32, count)
            times.append(1000 * (now() - t))
        print(
            device,
            "all weights",
            count,
            "first ms",
            round(times[0], 2),
            "median ms",
            round(statistics.median(times[1:]), 2),
            "peak MiB",
            (
                torch.cuda.max_memory_allocated()
                if device == "cuda"
                else resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
            )
            // 2**20,
        )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("command", choices=["train", "evaluate", "calibrate", "diagnose", "update-cost"])
    for name in ("quests", "groups", "base", "output"):
        p.add_argument(name, type=Path)
    p.add_argument("--reader", type=Path)
    p.add_argument("--epochs", type=int, default=5)
    p.add_argument("--device", choices=["cuda", "cpu"], default="cuda")
    args = p.parse_args()
    torch.manual_seed(SEED)
    torch.set_num_threads(2)
    torch.set_num_interop_threads(1)
    args.output.mkdir(parents=True, exist_ok=True)
    quests = {r["id"]: r for r in map(json.loads, args.quests.read_text().splitlines())}
    data = list(map(json.loads, args.groups.read_text().splitlines()))
    families = {}
    for g in data:
        r = quests[g["id"]]
        if (
            r["family"] != g["family"]
            or r["split"] != g["split"]
            or families.setdefault(g["family"], g["split"]) != g["split"]
        ):
            p.error("Partition mismatch")
    config = dict(
        quests=digest(args.quests),
        groups=digest(args.groups),
        base=digest(args.base / "model.safetensors"),
        seed=SEED,
    )
    manifest = args.output / "manifest.json"
    if args.command == "train":
        manifest.write_text(json.dumps(dict(config, epochs=args.epochs), indent=2))
        train(
            args,
            Ranker(args.base),
            AutoTokenizer.from_pretrained(args.base, local_files_only=True),
            data,
            quests,
        )
    else:
        if not args.reader or not config.items() <= json.loads(manifest.read_text()).items():
            p.error("Provide --reader and original training artifacts")
        if args.command == "update-cost":
            update_cost(args, data, quests)
        elif args.command == "calibrate":
            calibrate(args, data, quests)
        elif args.command == "diagnose":
            diagnose(args, data, quests)
        else:
            evaluate(args, data, quests)


if __name__ == "__main__":
    main()
