#!/usr/bin/env python3
"""
Turn targets.jsonl (see build_targets.py) into train.tsv/val.tsv for
train_prosody_model.py.

Each output line is one utterance: space-separated tokens of the form
"<phoneme_index>:<duration_ms>:<f0_start_ratio>:<f0_mid_ratio>:<f0_end_ratio>:<voicing>".

Usage:
    python3 prepare_data.py                 # after build_targets.py
"""
import argparse
import json
import random
import sys
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
from vocab import phoneme_index


def format_utterance(entry):
    n = len(entry["phonemes"])
    tokens = []
    for i in range(n):
        idx = phoneme_index(entry["phonemes"][i])
        tokens.append(
            f'{idx}:{entry["duration_ms"][i]:.1f}:'
            f'{entry["f0_start_ratio"][i]:.4f}:{entry["f0_mid_ratio"][i]:.4f}:'
            f'{entry["f0_end_ratio"][i]:.4f}:{entry["voicing"][i]:.4f}'
        )
    return " ".join(tokens)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--targets", type=Path, default=HERE / "targets.jsonl")
    ap.add_argument("--train-out", type=Path, default=HERE / "train.tsv")
    ap.add_argument("--val-out", type=Path, default=HERE / "val.tsv")
    ap.add_argument("--val-fraction", type=float, default=0.03)
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()

    if not args.targets.exists():
        print(f"Error: {args.targets} not found -- run build_targets.py first")
        sys.exit(1)

    lines = []
    with open(args.targets, encoding="utf-8") as f:
        for line in f:
            entry = json.loads(line)
            lines.append(format_utterance(entry))

    random.seed(args.seed)
    random.shuffle(lines)
    n_val = max(1, int(len(lines) * args.val_fraction))
    val_lines = lines[:n_val]
    train_lines = lines[n_val:]

    args.train_out.write_text("\n".join(train_lines) + "\n", encoding="utf-8")
    args.val_out.write_text("\n".join(val_lines) + "\n", encoding="utf-8")
    print(f"Train: {len(train_lines)} utterances -> {args.train_out}")
    print(f"Val:   {len(val_lines)} utterances -> {args.val_out}")


if __name__ == "__main__":
    main()
