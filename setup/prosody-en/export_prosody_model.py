#!/usr/bin/env python3
"""
Export a trained checkpoint (train_prosody_model.py's prosody_model.pt) to
the binary format src/TinyTTSTools/Prosody/ProsodyNeuralModel.h loads, and
emit it as a C++ header ready to replace
Data/neural/ProsodyNeuralWeightsEN_data.h.

Binary format (must match ProsodyNeuralModel.h::parseWeights() exactly):
  int32 hidden_dim, num_phonemes, num_targets (== 5)
  float32 emb[num_phonemes * hidden_dim]
  for each of fwd_w_ih, fwd_w_hh, bwd_w_ih, bwd_w_hh (shape [3*hidden_dim, hidden_dim]):
    int8    weight[3*hidden_dim * hidden_dim]   -- row-major, per-row scale below
    float32 row_scale[3*hidden_dim]
  float32 fwd_b_ih[3*hidden_dim], float32 fwd_b_hh[3*hidden_dim]
  float32 bwd_b_ih[3*hidden_dim], float32 bwd_b_hh[3*hidden_dim]
  float32 fc_w[num_targets * 2*hidden_dim], float32 fc_b[num_targets]

Same per-row symmetric INT8 quantization scheme as
setup/neural-en/export_g2p_model.py (see quantize_per_row()), applied to
the four GRU weight matrices; everything else stays float32.

The regression head's duration_ms output was trained on
duration_ms/DURATION_SCALE (see train_prosody_model.py) for numeric
stability -- undone here by scaling fc.weight's duration row and
fc.bias's duration entry by DURATION_SCALE before quantization/export, so
ProsodyNeuralModel.h's output is real milliseconds without needing to
know about the training-time scale factor at all.
"""
import argparse
import struct
import sys
from pathlib import Path

import numpy as np
import torch

sys.path.insert(0, str(Path(__file__).parent))
from vocab import NUM_PHONEMES, NUM_TARGETS

HERE = Path(__file__).parent


def quantize_per_row(weight: np.ndarray):
    """weight: [rows, cols] float32. Returns (int8 [rows, cols], float32 row_scale[rows])."""
    max_abs = np.abs(weight).max(axis=1)
    max_abs[max_abs == 0] = 1.0  # avoid div-by-zero for an all-zero row
    scale = max_abs / 127.0
    quantized = np.round(weight / scale[:, None]).clip(-127, 127).astype(np.int8)
    return quantized, scale.astype(np.float32)


def build_binary(state_dict, hidden_dim: int, duration_scale: float) -> bytes:
    def f32(name):
        return state_dict[name].detach().cpu().numpy().astype(np.float32)

    out = bytearray()
    out += struct.pack("<3i", hidden_dim, NUM_PHONEMES, NUM_TARGETS)

    out += f32("emb.weight").tobytes()

    for name in ("fwd_gru.weight_ih_l0", "fwd_gru.weight_hh_l0",
                 "bwd_gru.weight_ih_l0", "bwd_gru.weight_hh_l0"):
        q, scale = quantize_per_row(f32(name))
        out += q.tobytes()
        out += scale.tobytes()

    for name in ("fwd_gru.bias_ih_l0", "fwd_gru.bias_hh_l0",
                 "bwd_gru.bias_ih_l0", "bwd_gru.bias_hh_l0"):
        out += f32(name).tobytes()

    fc_w = f32("fc.weight")  # [NUM_TARGETS, 2*hidden_dim]
    fc_b = f32("fc.bias")    # [NUM_TARGETS]
    fc_w = fc_w.copy()
    fc_b = fc_b.copy()
    fc_w[0, :] *= duration_scale  # target 0 == duration_ms (see module docstring)
    fc_b[0] *= duration_scale
    out += fc_w.tobytes()
    out += fc_b.tobytes()
    return bytes(out)


def escape_c_string(data: bytes) -> str:
    out = []
    for b in data:
        c = chr(b)
        if c == '"' or c == "\\":
            out.append("\\" + c)
        elif c == "?":
            # Escaping every '?' (valid as \? in a C/C++ string literal)
            # guarantees no two adjacent '?' can ever form a trigraph
            # sequence (e.g. "??!" -> '|', "??<" -> '{') -- random binary
            # payload bytes landing in the printable range will otherwise
            # occasionally spell one by pure chance, which most compilers
            # warn about (-Wtrigraphs) even though trigraphs aren't
            # enabled by default.
            out.append("\\?")
        elif 32 <= b < 127:
            out.append(c)
        else:
            out.append(f"\\{b:03o}")
    return "".join(out)


def emit_cpp_header(path: Path, data: bytes):
    with open(path, "w") as f:
        f.write("// Weights for a bidirectional-GRU English prosody\n"
                "// predictor -- trained by setup/prosody-en/train_prosody_model.py,\n"
                "// exported by setup/prosody-en/export_prosody_model.py. See\n"
                "// setup/prosody-en/README.md for how to retrain.\n"
                "//\n"
                f"// Real payload is {len(data)} bytes despite this header's larger\n"
                "// text size (C string literal octal escapes, ~4 bytes of source\n"
                "// per payload byte). OPTIONAL: only pulled in if you explicitly\n"
                "// include this header and wire it up via ProsodyNeuralModel.\n\n")
        f.write("#pragma once\n#include <cstddef>\n#include <cstdint>\n\n")
        f.write("inline const unsigned char PROSODY_NEURAL_MODEL_WEIGHTS_EN[] =\n")
        chunk = 4000
        for i in range(0, len(data), chunk):
            f.write(f'"{escape_c_string(data[i:i + chunk])}"\n')
        f.write(";\n")
        f.write(f"inline const size_t PROSODY_NEURAL_MODEL_WEIGHTS_EN_LEN = {len(data)};\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--checkpoint", type=Path, default=HERE / "prosody_model.pt")
    ap.add_argument("--output-bin", type=Path, default=HERE / "prosody_model.bin")
    ap.add_argument("--output-header", type=Path,
                    default=HERE.parent.parent / "src" / "TinyTTSTools" / "Data" / "neural" / "ProsodyNeuralWeightsEN_data.h")
    args = ap.parse_args()

    if not args.checkpoint.exists():
        print(f"Error: {args.checkpoint} not found -- run train_prosody_model.py first")
        sys.exit(1)

    ckpt = torch.load(args.checkpoint, map_location="cpu", weights_only=True)
    hidden_dim = ckpt["hidden_dim"]
    duration_scale = ckpt.get("duration_scale", 100.0)
    print(f"Loaded checkpoint: hidden_dim={hidden_dim}, val_loss={ckpt.get('val_loss', float('nan')):.4f}")

    data = build_binary(ckpt["state_dict"], hidden_dim, duration_scale)
    print(f"Binary payload: {len(data)} bytes ({len(data) / 1024:.1f} KB)")

    args.output_bin.write_bytes(data)
    print(f"Wrote {args.output_bin}")

    args.output_header.parent.mkdir(parents=True, exist_ok=True)
    emit_cpp_header(args.output_header, data)
    print(f"Wrote {args.output_header}")

    data_dir = HERE.parent.parent / "data" / "neural"
    data_dir.mkdir(parents=True, exist_ok=True)
    data_out = data_dir / "prosody_model_en.bin"
    data_out.write_bytes(data)
    print(f"Wrote {data_out}")


if __name__ == "__main__":
    main()
