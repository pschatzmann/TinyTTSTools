#!/usr/bin/env python3
"""
Learned phoneme and diphone units: train a small model on many real-word
occurrences of every unit, then generate each unit's WAV from the model --
an averaged ("most representative") rendering instead of extract_units.py's
single synthesized take.

The averaging happens in TinyTTS's latent space (the [32 channels x frames]
input to its neural vocoder), not on waveforms: averaging waveforms cancels
out because phase doesn't line up between occurrences, while an averaged
latent trajectory still decodes to real speech. Three steps:

  collect   Synthesize a few thousand CMU-dictionary words (8 per utterance,
            comma-separated, so each word also yields SIL_X / X_SIL edges),
            and cut every phoneme and diphone occurrence out of the latent
            sequence via TinyTTS's alignment. Each occurrence is resampled
            to a fixed number of frames (each diphone half separately, so
            the phoneme boundary always sits in the middle).
  train     (a) phoneme model: phoneme embedding -> latent trajectory.
            (b) diphone model: left-phoneme embedding + right-phoneme
            embedding -> latent trajectory. Factorizing by phoneme lets rare
            or never-seen pairs borrow from the phonemes they're made of.
            --loss mse learns the mean trajectory, --loss l1 the median.
  generate  Stretch each predicted trajectory to its Phonemes.h duration,
            decode it with TinyTTS's vocoder (with a few frames of context
            padding, cut off again afterwards), and write the same layout as
            extract_units.py.

Runs inside TinyTTS's research venv:

  PY=../../../../TinyTTS/research/venv/bin/python
  $PY unit_model.py collect --words 4000
  $PY unit_model.py train
  $PY unit_model.py generate --out-dir model-units

Intermediate files (latents.npz, unit_model.pt) go to --data-dir
(default: ./model).
"""
import argparse
import math
import os
import random
import sys

import numpy as np

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)
from extract_units import (  # noqa: E402
    CONSONANTS, DEFAULT_RESEARCH_DIR, DIPHONE_SYMBOLS, PHONEME_DURATIONS_MS, PHONEMES,
    PURE_SILENCE_MS, SILENCE_BOUNDARY_MS, VOWELS, ZERO_CROSSING_WINDOW_MS, UnitSynthesizer,
    cut, to_tinytts, write_units)

DEFAULT_DATA_DIR = os.path.join(SCRIPT_DIR, "model")
PHONEME_FRAMES = 12   # fixed trajectory length for a phoneme
HALF_FRAMES = 8       # ... and for each half of a diphone
PAD_FRAMES = 6        # vocoder context padding at generation time
WORDS_PER_UTTERANCE = 8
ARPABET = set(VOWELS + CONSONANTS)


# ---------------------------------------------------------------- collect

def read_cmudict(research_dir):
    """word -> ARPAbet phones with stress digits, from TinyTTS's own cmudict.rep."""
    path = os.path.join(research_dir, "tiny-tts", "tiny_tts", "text", "cmudict.rep")
    words = {}
    with open(path) as f:
        for n, line in enumerate(f, 1):
            if n < 49:  # header, same offset as tiny_tts.text.english.read_dict
                continue
            parts = line.strip().split("  ")
            if len(parts) != 2 or not parts[0].isalpha():
                continue
            phones = parts[1].replace(" - ", " ").split()
            if all(p.rstrip("012") in ARPABET for p in phones):
                words[parts[0]] = phones
    return words


def phoneme_label(arpa):
    """Stress-marked ARPAbet -> PHONEMES entry (AH0/ER0 kept apart, other stress dropped)."""
    base = arpa.rstrip("012")
    if base in ("AH", "ER") and arpa.endswith("0"):
        return base + "0"
    return base


def word_diphones(phones):
    seq = ["SIL"] + [p.rstrip("012") for p in phones] + ["SIL"]
    return set(zip(seq, seq[1:]))


def choose_words(words, n, seed):
    """Greedy diphone coverage first, then random words up to n."""
    rng = random.Random(seed)
    candidates = [w for w, p in words.items() if 2 <= len(p) <= 10]
    rng.shuffle(candidates)
    pool = candidates[:20000]  # greedy search over a random subset keeps this fast
    chosen, covered = [], set()
    remaining = set(candidates)
    while len(chosen) < n:
        best, gain = None, 0
        for w in pool:
            if w in remaining:
                g = len(word_diphones(words[w]) - covered)
                if g > gain:
                    best, gain = w, g
        if best is None:
            break
        chosen.append(best)
        remaining.discard(best)
        covered |= word_diphones(words[best])
    print(f"greedy cover: {len(chosen)} words cover {len(covered)} diphones")
    rest = [w for w in candidates if w in remaining]
    chosen += rest[:max(0, n - len(chosen))]
    return chosen


def tinytts_tokens(phones):
    out = []
    for p in phones:
        sym, tone = to_tinytts(p.rstrip("012"))
        if p.rstrip("012") in VOWELS:  # keep the dictionary's own stress
            tone = 1 if p.endswith("0") else (3 if p.endswith("2") else 2)
        out.append((sym, tone))
    return out


def resample(latent, start, end, n):
    """n frames evenly spaced over [start, end) (in frames) from a [C, T] latent."""
    t = latent.shape[1]
    pos = start + (np.arange(n) + 0.5) * (end - start) / n - 0.5  # frame-center coordinates
    pos = np.clip(pos, 0, t - 1)
    lo = np.floor(pos).astype(int)
    hi = np.minimum(lo + 1, t - 1)
    frac = pos - lo
    return (latent[:, lo] * (1 - frac) + latent[:, hi] * frac).T  # [n, C]


def collect(args):
    synth = UnitSynthesizer(args.research_dir, args.checkpoint, args.noise_scale, 1.0, "predicted", args.seed)
    frame_ms = 1000.0 * synth.hop / synth.sample_rate
    sil_frames = SILENCE_BOUNDARY_MS / frame_ms
    words = read_cmudict(args.research_dir)
    chosen = choose_words(words, args.words, args.seed)
    print(f"{len(words)} dictionary words; synthesizing {len(chosen)} in "
          f"{math.ceil(len(chosen) / WORDS_PER_UTTERANCE)} utterances...")

    ph_idx = {p: i for i, p in enumerate(PHONEMES)}
    di_idx = {p: i for i, p in enumerate(DIPHONE_SYMBOLS)}
    data = {k: [] for k in ("ph_label", "ph_ms", "ph_z", "ph_zp", "di_a", "di_b", "di_z", "di_zp",
                            "sil_z", "sil_zp")}
    for u in range(0, len(chosen), WORDS_PER_UTTERANCE):
        group = chosen[u:u + WORDS_PER_UTTERANCE]
        tokens, positions = [("_", 0), (",", 0)], []
        for k, w in enumerate(group):
            if k:
                tokens.append((",", 0))
            positions.append(list(range(len(tokens), len(tokens) + len(words[w]))))
            tokens += tinytts_tokens(words[w])
        tokens += [(".", 0), ("_", 0)]
        synth.seed = args.seed + u
        _, _, lat = synth.synthesize(tokens, {}, return_latents=True)
        spans = lat["spans"]
        for space in ("z", "zp"):
            latent = lat["z" if space == "z" else "z_p"]
            # pause frames: the comma tokens between words
            for i, (sym, _) in enumerate(tokens):
                if sym == ",":
                    a, b = spans[i]
                    if b - a >= 1:
                        data[f"sil_{space}"].append(latent[:, int(math.ceil(a)):int(b)].mean(1))
            for w, pos in zip(group, positions):
                phones = words[w]
                for p, i in zip(phones, pos):
                    a, b = spans[i]
                    data[f"ph_{space}"].append(resample(latent, a, b, PHONEME_FRAMES))
                    if space == "z":
                        data["ph_label"].append(ph_idx[phoneme_label(p)])
                        data["ph_ms"].append((b - a) * frame_ms)
                seq = ["SIL"] + [p.rstrip("012") for p in phones] + ["SIL"]
                ext = [None] + pos + [None]
                for j in range(len(seq) - 1):
                    i1, i2 = ext[j], ext[j + 1]
                    if i1 is None:   # SIL_Y: 50ms before Y, then Y's first half
                        a2, b2 = spans[i2]
                        h1 = (a2 - sil_frames, a2)
                        h2 = (a2, (a2 + b2) / 2)
                    elif i2 is None:  # X_SIL: X's second half, then 50ms after it
                        a1, b1 = spans[i1]
                        h1 = ((a1 + b1) / 2, b1)
                        h2 = (b1, b1 + sil_frames)
                    else:
                        a1, b1 = spans[i1]
                        a2, b2 = spans[i2]
                        h1 = ((a1 + b1) / 2, b1)
                        h2 = (a2, (a2 + b2) / 2)
                    data[f"di_{space}"].append(np.concatenate(
                        [resample(latent, *h1, HALF_FRAMES), resample(latent, *h2, HALF_FRAMES)]))
                    if space == "z":
                        data["di_a"].append(di_idx[seq[j]])
                        data["di_b"].append(di_idx[seq[j + 1]])
        done = min(u + WORDS_PER_UTTERANCE, len(chosen))
        if done % 400 < WORDS_PER_UTTERANCE or done == len(chosen):
            print(f"  {done}/{len(chosen)} words")

    os.makedirs(args.data_dir, exist_ok=True)
    out = {k: np.asarray(v, dtype=np.float32 if k.endswith(("z", "zp", "ms")) else np.int64) for k, v in data.items()}
    path = os.path.join(args.data_dir, "latents.npz")
    np.savez_compressed(path, **out)
    pairs = set(zip(out["di_a"].tolist(), out["di_b"].tolist()))
    print(f"wrote {path}: {len(out['ph_label'])} phoneme and {len(out['di_a'])} diphone occurrences; "
          f"{len(pairs)}/{len(DIPHONE_SYMBOLS) ** 2 - 1} diphones seen")


# ---------------------------------------------------------------- train

def build_models(torch, channels, emb=64, hidden=512):
    nn = torch.nn

    class PhonemeModel(nn.Module):
        def __init__(self):
            super().__init__()
            self.emb = nn.Embedding(len(PHONEMES), emb)
            self.net = nn.Sequential(nn.Linear(emb, hidden), nn.GELU(), nn.Linear(hidden, hidden), nn.GELU(),
                                     nn.Linear(hidden, PHONEME_FRAMES * channels))

        def forward(self, label):
            return self.net(self.emb(label)).view(-1, PHONEME_FRAMES, channels)

    class DiphoneModel(nn.Module):
        def __init__(self):
            super().__init__()
            self.emb_a = nn.Embedding(len(DIPHONE_SYMBOLS), emb)
            self.emb_b = nn.Embedding(len(DIPHONE_SYMBOLS), emb)
            self.net = nn.Sequential(nn.Linear(2 * emb, hidden), nn.GELU(), nn.Linear(hidden, hidden), nn.GELU(),
                                     nn.Linear(hidden, 2 * HALF_FRAMES * channels))

        def forward(self, a, b):
            x = torch.cat([self.emb_a(a), self.emb_b(b)], -1)
            return self.net(x).view(-1, 2 * HALF_FRAMES, channels)

    return PhonemeModel(), DiphoneModel()


def train(args):
    import torch
    torch.manual_seed(args.seed)
    d = np.load(os.path.join(args.data_dir, "latents.npz"))
    space = args.space
    ph_x, di_x = d[f"ph_{space}"], d[f"di_{space}"]
    channels = ph_x.shape[2]
    # Per-channel standardization over all frames of both unit types.
    allf = np.concatenate([ph_x.reshape(-1, channels), di_x.reshape(-1, channels)])
    mean, std = allf.mean(0), allf.std(0) + 1e-6
    norm = lambda x: torch.from_numpy((x - mean) / std).float()

    ph_model, di_model = build_models(torch, channels)
    rng = np.random.RandomState(args.seed)
    loss_fn = torch.nn.L1Loss() if args.loss == "l1" else torch.nn.MSELoss()

    def fit(name, model, inputs, target):
        n = len(target)
        perm = rng.permutation(n)
        n_val = max(1, n // 10)
        val, tr = perm[:n_val], perm[n_val:]
        opt = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=1e-4)
        sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, args.epochs)
        y = norm(target)
        xs = [torch.from_numpy(x) for x in inputs]

        def evaluate(idx):
            model.eval()
            with torch.no_grad():
                return float(loss_fn(model(*[x[idx] for x in xs]), y[idx]))

        for epoch in range(1, args.epochs + 1):
            model.train()
            rng.shuffle(tr)
            for k in range(0, len(tr), args.batch_size):
                b = tr[k:k + args.batch_size]
                loss = loss_fn(model(*[x[b] for x in xs]), y[b])
                opt.zero_grad()
                loss.backward()
                opt.step()
            sched.step()
            if epoch % max(1, args.epochs // 5) == 0 or epoch == args.epochs:
                print(f"  {name} epoch {epoch}: train {evaluate(tr):.4f}  val {evaluate(val):.4f}")

        # Reference: predicting each unit's own training-set mean/median
        # (the best a per-unit average can do on held-out occurrences).
        keys = list(zip(*[x.tolist() for x in inputs]))
        groups = {}
        for i in tr:
            groups.setdefault(keys[i], []).append(i)
        center = (lambda a: a.median(0).values) if args.loss == "l1" else (lambda a: a.mean(0))
        ref = {k: center(y[v]) for k, v in groups.items()}
        seen = [i for i in val if keys[i] in ref]
        if seen:
            pred = torch.stack([ref[keys[i]] for i in seen])
            model_loss = evaluate(np.asarray(seen))
            print(f"  {name}: val loss on units seen in training: model {model_loss:.4f}, "
                  f"per-unit average {float(loss_fn(pred, y[seen])):.4f}")
        unseen = len(val) - len(seen)
        if unseen:
            print(f"  {name}: {unseen} val occurrences of units never seen in training: "
                  f"model {evaluate(np.asarray([i for i in val if keys[i] not in ref])):.4f}")

    print(f"phoneme model: {len(ph_x)} occurrences, {space} space, {args.loss} loss")
    fit("phonemes", ph_model, [d["ph_label"]], ph_x)
    print(f"diphone model: {len(di_x)} occurrences")
    fit("diphones", di_model, [d["di_a"], d["di_b"]], di_x)

    # Learned durations: the median of TinyTTS's own predicted duration over
    # every occurrence of each phoneme in real words.
    durations = {}
    print("durations (ms): learned median vs. Phonemes.h")
    for i, p in enumerate(PHONEMES):
        ms_i = d["ph_ms"][d["ph_label"] == i]
        if len(ms_i):
            durations[p] = float(np.median(ms_i))
            print(f"  {p:4} {durations[p]:6.0f} {PHONEME_DURATIONS_MS[p]:6d}   (n={len(ms_i)})")

    path = os.path.join(args.data_dir, "unit_model.pt")
    torch.save({"durations": durations, "space": space, "loss": args.loss, "channels": channels, "mean": mean, "std": std,
                "silence": d[f"sil_{space}"].mean(0), "phoneme": ph_model.state_dict(),
                "diphone": di_model.state_dict()}, path)
    print(f"wrote {path}")


# ---------------------------------------------------------------- generate

def stretch(traj, segments, hop):
    """
    traj: [K, C] trajectory made of len(segments) equal parts; segments: each
    part's target length in samples. Returns [C, frames] covering the total.
    """
    k_seg = len(traj) // len(segments)
    total = sum(segments)
    n = int(math.ceil(total / hop))
    bounds = np.concatenate([[0], np.cumsum(segments)])
    pos = []
    for f in range(n):
        t = min((f + 0.5) * hop, total - 1e-6)
        s = min(int(np.searchsorted(bounds, t, side="right")) - 1, len(segments) - 1)
        pos.append(s * k_seg + (t - bounds[s]) / segments[s] * k_seg - 0.5)
    pos = np.clip(np.asarray(pos), 0, len(traj) - 1)
    lo = np.floor(pos).astype(int)
    hi = np.minimum(lo + 1, len(traj) - 1)
    frac = (pos - lo)[:, None]
    return (traj[lo] * (1 - frac) + traj[hi] * frac).T


def generate(args):
    import torch
    ckpt = torch.load(os.path.join(args.data_dir, "unit_model.pt"), map_location="cpu", weights_only=False)
    space, channels = ckpt["space"], ckpt["channels"]
    ph_model, di_model = build_models(torch, channels)
    ph_model.load_state_dict(ckpt["phoneme"])
    di_model.load_state_dict(ckpt["diphone"])
    ph_model.eval()
    di_model.eval()
    synth = UnitSynthesizer(args.research_dir, args.checkpoint, 0.0, 1.0, "table", args.seed)
    sr, hop = synth.sample_rate, synth.hop
    ms = lambda v: v * sr / 1000.0
    window = int(ms(ZERO_CROSSING_WINDOW_MS))
    silence = ckpt["silence"][:, None]
    durations = dict(PHONEME_DURATIONS_MS)
    if args.durations == "learned":
        durations.update(ckpt["durations"])

    def render(traj, segments, pad_left, pad_right):
        lat = stretch(traj, segments, hop)
        lat = np.concatenate([pad_left(lat), lat, pad_right(lat)], 1)
        audio = synth.decode(lat, "z_p" if space == "zp" else "z")
        start = PAD_FRAMES * hop
        return cut(audio, start, start + sum(segments), window)

    edge_l = lambda lat: np.repeat(lat[:, :1], PAD_FRAMES, 1)
    edge_r = lambda lat: np.repeat(lat[:, -1:], PAD_FRAMES, 1)
    sil_pad = lambda lat: np.repeat(silence, PAD_FRAMES, 1)
    denorm = lambda x: x[0].numpy() * ckpt["std"] + ckpt["mean"]

    clips = {}
    with torch.no_grad():
        if args.only in ("all", "phonemes"):
            for i, p in enumerate(PHONEMES):
                traj = denorm(ph_model(torch.LongTensor([i])))
                clips[("phonemes", p)] = render(traj, [ms(durations[p])], sil_pad, sil_pad)
        if args.only in ("all", "diphones"):
            for i, a in enumerate(DIPHONE_SYMBOLS):
                for j, b in enumerate(DIPHONE_SYMBOLS):
                    if a == b == "SIL":
                        clips[("diphones", "SIL_SIL")] = np.zeros(int(ms(PURE_SILENCE_MS)))
                        continue
                    traj = denorm(di_model(torch.LongTensor([i]), torch.LongTensor([j])))
                    side = lambda p: ms(SILENCE_BOUNDARY_MS if p == "SIL" else durations[p] / 2)
                    clips[("diphones", f"{a}_{b}")] = render(
                        traj, [side(a), side(b)], sil_pad if a == "SIL" else edge_l,
                        sil_pad if b == "SIL" else edge_r)
    print(f"generated {len(clips)} units from the {space}-space model")
    write_units(clips, args.out_dir, sr, args.rate, {"hop": hop, "source": "unit_model", "space": space,
                                                     "loss": ckpt["loss"], "durations": args.durations,
                                                     "duration_ms": durations})


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--research-dir", default=DEFAULT_RESEARCH_DIR, help="TinyTTS research/ directory")
    p.add_argument("--checkpoint", help="TinyTTS G_*.pth (default: the released HF checkpoint)")
    p.add_argument("--data-dir", default=DEFAULT_DATA_DIR)
    p.add_argument("--seed", type=int, default=0)
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect", help="synthesize words and collect unit latents")
    c.add_argument("--words", type=int, default=4000)
    c.add_argument("--noise-scale", type=float, default=0.667)
    t = sub.add_parser("train", help="train the phoneme and diphone models")
    # Defaults picked by word error rate (Whisper base.en, 20 Harvard
    # sentences, units concatenated without crossfade): z/mse gave 5.6%
    # (diphones) / 47.5% (phonemes) vs. 10.6% / 66.9% for zp/mse and 13.1% /
    # 68.8% for extract_units.py's single takes (MBROLA: 31.2% / 92.5%).
    t.add_argument("--space", choices=["zp", "z"], default="z",
                   help="average after (z, the vocoder's input) or before (zp) TinyTTS's flow")
    t.add_argument("--loss", choices=["mse", "l1"], default="mse")
    t.add_argument("--epochs", type=int, default=40)
    t.add_argument("--batch-size", type=int, default=256)
    t.add_argument("--lr", type=float, default=2e-3)
    g = sub.add_parser("generate", help="write WAVs from the trained models")
    g.add_argument("--out-dir", default=os.path.join(SCRIPT_DIR, "model-units"))
    g.add_argument("--durations", choices=["learned", "table"], default="learned",
                   help="unit lengths from the learned medians (default) or Phonemes.h")
    g.add_argument("--only", choices=["all", "diphones", "phonemes"], default="all")
    g.add_argument("--rate", type=int, default=8000, help="sample rate of the compressed output")
    args = p.parse_args()
    {"collect": collect, "train": train, "generate": generate}[args.cmd](args)


if __name__ == "__main__":
    main()
