#!/usr/bin/env python3
"""
Train the English prosody model on train.tsv/val.tsv (see build_targets.py
and prepare_data.py).

Usage:
    python3 build_targets.py --ljspeech-dir /path/to/LJSpeech-1.1
    python3 prepare_data.py
    python3 train_prosody_model.py      # trains, saves best checkpoint to prosody_model.pt
"""
import argparse
import random
import sys
import time
from pathlib import Path

import torch
import torch.nn as nn

sys.path.insert(0, str(Path(__file__).parent))
from vocab import PAD, NUM_TARGETS
from model import ProsodyModel

HERE = Path(__file__).parent

# Duration values (ms) span a much larger numeric range than the ratio/
# voicing targets (~0.5-2.0) -- scale it down for training so the loss
# isn't dominated by duration alone, then scale back up on export/predict.
DURATION_SCALE = 100.0


def load_split(path: Path):
    entries = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            tokens = line.split(" ")
            ids, targets = [], []
            for tok in tokens:
                idx_s, dur_s, f0s_s, f0m_s, f0e_s, voi_s = tok.split(":")
                ids.append(int(idx_s))
                targets.append([
                    float(dur_s) / DURATION_SCALE,
                    float(f0s_s), float(f0m_s), float(f0e_s), float(voi_s),
                ])
            entries.append((ids, targets))
    return entries


def make_batch(entries, device):
    lengths = torch.tensor([len(e[0]) for e in entries])
    max_len = lengths.max().item()
    batch = len(entries)

    ids = torch.full((max_len, batch), PAD, dtype=torch.long)
    targets = torch.zeros((max_len, batch, NUM_TARGETS), dtype=torch.float32)
    mask = torch.zeros((max_len, batch), dtype=torch.bool)

    for i, (id_seq, tgt_seq) in enumerate(entries):
        n = len(id_seq)
        ids[:n, i] = torch.tensor(id_seq, dtype=torch.long)
        targets[:n, i] = torch.tensor(tgt_seq, dtype=torch.float32)
        mask[:n, i] = True

    return ids.to(device), lengths.to(device), targets.to(device), mask.to(device)


def compute_loss(pred, target, mask):
    """pred/target: [seq_len, batch, NUM_TARGETS]. voicing (last channel)
    uses BCE-with-logits (target is a 0-1 fraction); everything else uses
    smooth-L1 (robust to the alignment/split-heuristic noise in duration
    and F0-ratio targets)."""
    reg_pred, reg_tgt = pred[..., :4], target[..., :4]
    voi_pred, voi_tgt = pred[..., 4], target[..., 4]

    reg_loss = nn.functional.smooth_l1_loss(reg_pred, reg_tgt, reduction="none").mean(-1)
    voi_loss = nn.functional.binary_cross_entropy_with_logits(voi_pred, voi_tgt, reduction="none")

    loss = (reg_loss + voi_loss) * mask.float()
    return loss.sum() / mask.float().sum().clamp(min=1.0)


@torch.no_grad()
def evaluate(model, val_entries, device, batch_size):
    model.eval()
    total_loss, n_batches = 0.0, 0
    for start in range(0, len(val_entries), batch_size):
        batch = val_entries[start:start + batch_size]
        ids, lengths, targets, mask = make_batch(batch, device)
        pred = model(ids, lengths)
        loss = compute_loss(pred, targets, mask)
        total_loss += loss.item()
        n_batches += 1
    model.train()
    return total_loss / max(n_batches, 1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--train", type=Path, default=HERE / "train.tsv")
    ap.add_argument("--val", type=Path, default=HERE / "val.tsv")
    ap.add_argument("--hidden-dim", type=int, default=128)
    ap.add_argument("--batch-size", type=int, default=64)
    ap.add_argument("--epochs", type=int, default=30)
    ap.add_argument("--lr", type=float, default=1e-3)
    ap.add_argument("--dropout", type=float, default=0.1)
    ap.add_argument("--weight-decay", type=float, default=0.0)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--output", type=Path, default=HERE / "prosody_model.pt")
    args = ap.parse_args()

    if not args.train.exists() or not args.val.exists():
        print(f"Error: {args.train} / {args.val} not found -- run prepare_data.py first")
        sys.exit(1)

    torch.manual_seed(args.seed)
    random.seed(args.seed)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"Device: {device}")

    train_entries = load_split(args.train)
    val_entries = load_split(args.val)
    print(f"Train: {len(train_entries)}, Val: {len(val_entries)}")

    model = ProsodyModel(hidden_dim=args.hidden_dim, dropout=args.dropout).to(device)
    n_params = sum(p.numel() for p in model.parameters())
    print(f"Model params: {n_params:,}")

    optimizer = torch.optim.Adam(model.parameters(), lr=args.lr, weight_decay=args.weight_decay)

    best_loss = float("inf")
    for epoch in range(1, args.epochs + 1):
        random.shuffle(train_entries)
        model.train()
        epoch_start = time.time()
        total_loss, n_batches = 0.0, 0

        for start in range(0, len(train_entries), args.batch_size):
            batch = train_entries[start:start + args.batch_size]
            ids, lengths, targets, mask = make_batch(batch, device)

            optimizer.zero_grad()
            pred = model(ids, lengths)
            loss = compute_loss(pred, targets, mask)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 5.0)
            optimizer.step()

            total_loss += loss.item()
            n_batches += 1

        val_loss = evaluate(model, val_entries, device, args.batch_size)
        elapsed = time.time() - epoch_start
        print(f"Epoch {epoch:2d}/{args.epochs}  "
              f"train_loss={total_loss / n_batches:.4f}  "
              f"val_loss={val_loss:.4f}  ({elapsed:.0f}s)")

        if val_loss < best_loss:
            best_loss = val_loss
            torch.save({
                "state_dict": model.state_dict(),
                "hidden_dim": args.hidden_dim,
                "val_loss": val_loss,
                "duration_scale": DURATION_SCALE,
            }, args.output)
            print(f"  -> saved best checkpoint to {args.output} (val_loss={val_loss:.4f})")

    print(f"\nBest validation loss: {best_loss:.4f}")


if __name__ == "__main__":
    main()
