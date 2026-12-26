"""Summarize a directory from the paired exploration server benchmark."""

import argparse
import json
import math
from pathlib import Path
from statistics import median


def load(root):
    pairs = {}
    for path in sorted(root.glob("*.json")):
        row = json.loads(path.read_text())
        key = (row["case"], row["index"])
        pair = pairs.setdefault(key, {})
        if row["policy"] in pair:
            raise ValueError(f"Duplicate result for {key}")
        pair[row["policy"]] = row
    if not pairs:
        raise ValueError(f"No exploration results under {root}")
    for key, pair in pairs.items():
        if pair.keys() != {"local", "vision"}:
            raise ValueError(f"Incomplete pair for {key}")
        a, b = pair["local"], pair["vision"]
        if any(a[k] != b[k] for k in ("target", "level", "anchor", "details")) or (
            a["points"][0] != b["points"][0]
        ):
            raise ValueError(f"Mismatched fixture for {key}")
        for row in pair.values():
            if row["status"] not in {"discovered", "death", "timeout"}:
                raise ValueError(f"Unknown result for {key}")
            distance = sum(map(math.dist, row["points"], row["points"][1:]))
            if abs(row["distance"] - distance) > 0.01:
                raise ValueError(f"Distance mismatch for {key}")
    return list(pairs.values())


def describe(row):
    seconds = f"{row['seconds']:.1f}s"
    if row["status"] != "discovered":
        seconds = row["status"] + " " + seconds
    return f"{seconds} / {row['distance']:.0f} yd / {row['calls']}"


def report(pairs):
    print("| Target | Start | Vision | Local |")
    print("|---|---|---|---|")
    for pair in pairs:
        a, b = pair["vision"], pair["local"]
        print(f"| {a['target']} | {a['index']} | {describe(a)} | {describe(b)} |")

    print("\n| Search | Found | Timeout | Death | Median if found | Total distance | Calls |")
    print("|---|---:|---:|---:|---:|---:|---:|")
    for policy in ("vision", "local"):
        rows = [pair[policy] for pair in pairs]
        hits = [r["seconds"] for r in rows if r["status"] == "discovered"]
        timeouts = sum(r["status"] == "timeout" for r in rows)
        deaths = sum(r["deaths"] for r in rows)
        yards = sum(r["distance"] for r in rows)
        calls = sum(r["calls"] for r in rows)
        timing = f"{median(hits):.1f}s" if hits else "—"
        print(
            f"| {policy} | {len(hits)}/{len(rows)} | {timeouts} | {deaths} | "
            f"{timing} | {yards:,.0f} yd | {calls} |"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    report(load(parser.parse_args().directory))
