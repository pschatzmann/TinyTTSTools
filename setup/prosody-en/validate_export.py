#!/usr/bin/env python3
"""
Re-implements ProsodyNeuralModel.h's gruStep()/predict() in NumPy against
an exported prosody_model.bin, and compares its predictions to the
unquantized PyTorch checkpoint on the validation set -- catching any
quantization or export-format bug BEFORE touching the C++ side at all
(mirrors setup/neural-en/validate_export.py's approach exactly).

Reports mean absolute error, on the validation set, between:
  1. NumPy-quantized (the exported model) vs ground-truth targets
  2. PyTorch-unquantized (the checkpoint) vs ground-truth targets
     (quantization should cost very little relative to this)
"""
import argparse
import struct
import sys
from pathlib import Path

import numpy as np
import torch

sys.path.insert(0, str(Path(__file__).parent))
from vocab import NUM_PHONEMES, NUM_TARGETS
from model import ProsodyModel
from train_prosody_model import load_split, DURATION_SCALE

HERE = Path(__file__).parent


class NumpyProsody:
    """Mirrors ProsodyNeuralModel.h's parseWeights()/predict() exactly."""

    def __init__(self, buf: bytes):
        pos = 0
        self.hidden_dim, self.num_phonemes, self.num_targets = struct.unpack_from("<3i", buf, pos)
        pos += 12
        h = self.hidden_dim
        assert self.num_targets == NUM_TARGETS

        def read_floats(count):
            nonlocal pos
            arr = np.frombuffer(buf, dtype="<f4", count=count, offset=pos)
            pos += count * 4
            return arr

        def read_quantized():
            nonlocal pos
            rows = 3 * h
            data = np.frombuffer(buf, dtype=np.int8, count=rows * h, offset=pos).reshape(rows, h)
            pos += rows * h
            scale = read_floats(rows)
            return data, scale

        self.emb = read_floats(self.num_phonemes * h).reshape(self.num_phonemes, h)
        self.fwd_w_ih, self.fwd_w_ih_scale = read_quantized()
        self.fwd_w_hh, self.fwd_w_hh_scale = read_quantized()
        self.bwd_w_ih, self.bwd_w_ih_scale = read_quantized()
        self.bwd_w_hh, self.bwd_w_hh_scale = read_quantized()
        self.fwd_b_ih = read_floats(3 * h)
        self.fwd_b_hh = read_floats(3 * h)
        self.bwd_b_ih = read_floats(3 * h)
        self.bwd_b_hh = read_floats(3 * h)
        self.fc_w = read_floats(NUM_TARGETS * 2 * h).reshape(NUM_TARGETS, 2 * h)
        self.fc_b = read_floats(NUM_TARGETS)
        assert pos == len(buf), "buffer length mismatch"

    def _gru_step(self, x, h, w_ih, w_ih_scale, w_hh, w_hh_scale, b_ih, b_hh):
        hidden = self.hidden_dim
        rzn_ih = b_ih + (w_ih.astype(np.float32) @ x) * w_ih_scale
        rzn_hh = b_hh + (w_hh.astype(np.float32) @ h) * w_hh_scale
        r = 1.0 / (1.0 + np.exp(-(rzn_ih[:hidden] + rzn_hh[:hidden])))
        z = 1.0 / (1.0 + np.exp(-(rzn_ih[hidden:2 * hidden] + rzn_hh[hidden:2 * hidden])))
        n = np.tanh(rzn_ih[2 * hidden:] + r * rzn_hh[2 * hidden:])
        return (1 - z) * n + z * h

    def predict(self, ids):
        n = len(ids)
        fwd_h = np.zeros((n, self.hidden_dim), dtype=np.float32)
        h = np.zeros(self.hidden_dim, dtype=np.float32)
        for i in range(n):
            h = self._gru_step(self.emb[ids[i]], h, self.fwd_w_ih, self.fwd_w_ih_scale,
                               self.fwd_w_hh, self.fwd_w_hh_scale, self.fwd_b_ih, self.fwd_b_hh)
            fwd_h[i] = h

        bwd_h = np.zeros((n, self.hidden_dim), dtype=np.float32)
        hb = np.zeros(self.hidden_dim, dtype=np.float32)
        for i in range(n - 1, -1, -1):
            hb = self._gru_step(self.emb[ids[i]], hb, self.bwd_w_ih, self.bwd_w_ih_scale,
                                self.bwd_w_hh, self.bwd_w_hh_scale, self.bwd_b_ih, self.bwd_b_hh)
            bwd_h[i] = hb

        combined = np.concatenate([fwd_h, bwd_h], axis=1)  # [n, 2*hidden]
        out = combined @ self.fc_w.T + self.fc_b  # [n, NUM_TARGETS]
        out[:, 4] = 1.0 / (1.0 + np.exp(-out[:, 4]))  # voicing sigmoid
        return out


@torch.no_grad()
def pytorch_predict(model: ProsodyModel, ids, duration_scale: float):
    ids_t = torch.tensor(ids, dtype=torch.long).unsqueeze(1)  # [seq_len, 1]
    lengths = torch.tensor([len(ids)])
    pred = model(ids_t, lengths).squeeze(1).numpy()  # [seq_len, NUM_TARGETS]
    pred[:, 0] *= duration_scale
    pred[:, 4] = 1.0 / (1.0 + np.exp(-pred[:, 4]))
    return pred


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", type=Path, default=HERE / "prosody_model.bin")
    ap.add_argument("--checkpoint", type=Path, default=HERE / "prosody_model.pt")
    ap.add_argument("--val", type=Path, default=HERE / "val.tsv")
    ap.add_argument("--limit", type=int, default=None)
    args = ap.parse_args()

    for p in (args.bin, args.checkpoint, args.val):
        if not p.exists():
            print(f"Error: {p} not found")
            sys.exit(1)

    numpy_model = NumpyProsody(args.bin.read_bytes())
    print(f"Loaded {args.bin}: hidden_dim={numpy_model.hidden_dim}, num_phonemes={numpy_model.num_phonemes}")

    ckpt = torch.load(args.checkpoint, map_location="cpu", weights_only=True)
    torch_model = ProsodyModel(hidden_dim=ckpt["hidden_dim"])
    torch_model.load_state_dict(ckpt["state_dict"])
    torch_model.eval()
    duration_scale = ckpt.get("duration_scale", DURATION_SCALE)

    val_entries = load_split(args.val)  # [(ids, targets-scaled)]
    if args.limit:
        val_entries = val_entries[: args.limit]
    print(f"Checking against {len(val_entries)} validation utterances...")

    numpy_err = np.zeros(NUM_TARGETS)
    torch_err = np.zeros(NUM_TARGETS)
    quant_diff = np.zeros(NUM_TARGETS)
    n_frames = 0

    for ids, targets in val_entries:
        targets = np.array(targets, dtype=np.float32)
        targets[:, 0] *= duration_scale  # back to real ms

        numpy_pred = numpy_model.predict(ids)
        torch_pred = pytorch_predict(torch_model, ids, duration_scale)

        numpy_err += np.abs(numpy_pred - targets).sum(axis=0)
        torch_err += np.abs(torch_pred - targets).sum(axis=0)
        quant_diff += np.abs(numpy_pred - torch_pred).sum(axis=0)
        n_frames += len(ids)

    names = ["duration_ms", "f0_start_ratio", "f0_mid_ratio", "f0_end_ratio", "voicing"]
    print(f"\n{'target':16s} {'numpy MAE':>12s} {'torch MAE':>12s} {'quant diff':>12s}")
    for i, name in enumerate(names):
        print(f"{name:16s} {numpy_err[i] / n_frames:12.4f} {torch_err[i] / n_frames:12.4f} "
              f"{quant_diff[i] / n_frames:12.4f}")


if __name__ == "__main__":
    main()
