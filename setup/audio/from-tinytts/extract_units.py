#!/usr/bin/env python3
"""
Extract English diphone and phoneme recordings from the TinyTTS neural model
(https://github.com/pschatzmann/TinyTTS), as a license-clean alternative to
the MBROLA-based generate_relevant_diphones.sh /
generate_arpabet_phonemes_mbrola.sh (MBROLA's voice databases are
non-commercial-use only).

How it works: TinyTTS's duration predictor assigns every input symbol a
whole number of spectrogram frames, and infer()'s alignment path maps those
frames to output samples one hop at a time -- so for every phoneme we
synthesize, we know exactly which samples it occupies. Each unit is
synthesized in a short nonsense carrier (schwa context, e.g. "uh X Y uh"),
then cut at those boundaries. Standalone phonemes default to a pause
carrier (", X ,") instead (--phoneme-context): concatenated without
neighbors, schwa-context cuts carried the schwa transitions into every
phoneme edge and were about half as intelligible (Whisper, 3 seeds x 6
phrases: 8/18 vs 4/18 phrases recognized).

  - phoneme X:   [start(X), end(X)]
  - diphone X_Y: [mid(X), mid(Y)]   (the half+half shape DiphoneVocoder
                                     expects, see ../diphones/README.md)
  - SIL_Y / X_SIL: utterance-initial / -final Y / X, with 50ms of
    surrounding (near-)silence, matching the MBROLA script's
    SILENCE_BOUNDARY_MS

With --durations table (the default) each target phoneme's frame count is
forced to its Phonemes.h table duration -- the same thing the MBROLA
scripts do by passing explicit durations -- so the vocoders, which treat
that duration as a truncation ceiling, play the whole unit. --durations
predicted keeps the model's own timing instead.

TinyTTS interleaves a blank token between every two symbols; half of each
neighboring blank's frames is assigned to the phoneme on either side. Cut
points are snapped to the nearest upward zero crossing so that units join
without a click.

Runs inside TinyTTS's research venv (it imports the upstream model code
and research/training's helpers directly, like synthesize.py does):

  ../../../../TinyTTS/research/venv/bin/python extract_units.py
  ../../../../TinyTTS/research/venv/bin/python extract_units.py --only phonemes
  ../../../../TinyTTS/research/venv/bin/python extract_units.py --units AA_B,S,SIL_T

Output (relative to --out-dir, default: this directory):
  diphones/original/X_Y.wav   22.05 kHz 16-bit
  diphones/adpcm/X_Y.wav      8 kHz IMA-ADPCM  -> ../diphones/generate_wav_dictionary.py
  phonemes/original/X.wav     22.05 kHz 16-bit
  phonemes/pcm8bit/X.wav      8 kHz unsigned 8-bit -> ../phonemes-from-espeak/generate_wav_dictionary.py
  manifest.json               requested vs. actual duration per unit
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile

import numpy as np

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_RESEARCH_DIR = os.path.abspath(os.path.join(SCRIPT_DIR, "../../../../TinyTTS/research"))

# Natural phoneme durations in milliseconds, matching
# src/TinyTTSTools/Basic/Phonemes.h's phoneme_map (the same table the MBROLA
# scripts use).
# Kept in sync with src/TinyTTSTools/Basic/Phonemes.h's phoneme_map duration
# column (and setup/audio/from-tinytts/model-units/manifest.json's
# "duration_ms", the source of truth) -- these used to be hand-picked
# literature defaults, independent of what unit_model.py actually renders.
# Mismatched tables don't matter for standalone phoneme playback, but
# DiphoneVocoder computes each diphone's expected duration as
# half(table[A]) + half(table[B]) and treats that as a truncation ceiling,
# so a stale table here silently misaligns the boundary between any two
# single-take units these durations also size (e.g. --durations table,
# the default) -- re-sync this table whenever Phonemes.h's durations
# change, or pass --durations predicted instead to sidestep the table
# entirely for a one-off single-take regeneration.
PHONEME_DURATIONS_MS = {
    "AA": 134, "AE": 128, "AH": 116, "AH0": 104, "AO": 134, "AW": 168, "AY": 174,
    "EH": 110, "ER": 151, "ER0": 145, "EY": 163, "IH": 110, "IY": 134, "OW": 168,
    "OY": 163, "UH": 99, "UW": 122,
    "B": 99, "CH": 157, "D": 87, "DH": 87, "F": 128, "G": 104, "HH": 128, "JH": 145,
    "K": 116, "L": 104, "M": 110, "N": 87, "NG": 104, "P": 110, "R": 99, "S": 128,
    "SH": 168, "T": 99, "TH": 125, "V": 99, "W": 116, "Y": 87, "Z": 139, "ZH": 139,
}
VOWELS = ["AA", "AE", "AH", "AO", "AW", "AY", "EH", "ER", "EY", "IH", "IY", "OW", "OY", "UH", "UW"]
CONSONANTS = ["B", "CH", "D", "DH", "F", "G", "HH", "JH", "K", "L", "M", "N", "NG", "P", "R",
              "S", "SH", "T", "TH", "V", "W", "Y", "Z", "ZH"]
PHONEMES = VOWELS + ["AH0", "ER0"] + CONSONANTS
# Every ordered pair over SIL + the 39 phonemes: the same 1600 diphones the
# MBROLA script's sections 1-8 add up to.
DIPHONE_SYMBOLS = ["SIL"] + VOWELS + CONSONANTS

SILENCE_BOUNDARY_MS = 50  # SIL side of SIL_Y / X_SIL
PURE_SILENCE_MS = 100     # SIL_SIL
ZERO_CROSSING_WINDOW_MS = 3.0
PEAK_DBFS = -3.0
CONTEXT = ("ah", 1)       # unstressed schwa carrier context


def to_tinytts(arpa):
    """ARPAbet (optionally stress-suffixed AH0/ER0) -> (TinyTTS symbol, raw tone)."""
    base = arpa.rstrip("0")
    # TinyTTS stores English phones lowercase, except V: lowercase v is pinyin's ü.
    sym = "V" if base == "V" else base.lower()
    if base in VOWELS:
        return sym, 1 if arpa.endswith("0") else 2  # unstressed / primary stress
    return sym, 0


class UnitSynthesizer:
    def __init__(self, research_dir, checkpoint, noise_scale, length_scale, durations, seed):
        sys.path.insert(0, os.path.join(research_dir, "training"))
        import torch
        import upstream  # noqa: F401  (makes tiny_tts importable)
        from audio_config import audio_config_from_checkpoint
        from model_train import build_generator, load_pretrained
        from tiny_tts.nn import commons
        from tiny_tts.text import phonemes_to_ids

        self.torch = torch
        self.commons = commons
        self.phonemes_to_ids = phonemes_to_ids
        ckpt = torch.load(checkpoint, map_location="cpu") if checkpoint else None
        self.audio_cfg = audio_config_from_checkpoint(ckpt)
        self.net_g = build_generator(self.audio_cfg)
        missing, _ = load_pretrained(self.net_g, checkpoint)
        if missing:
            print(f"warning: {len(missing)} tensors missing from checkpoint")
        self.net_g.eval()
        self.net_g.dec.remove_weight_norm()
        self.sample_rate = self.audio_cfg.sample_rate
        self.hop = self.audio_cfg.hop_length
        self.noise_scale = noise_scale
        self.length_scale = length_scale
        self.durations = durations
        self.seed = seed

    def synthesize(self, tokens, forced, return_latents=False):
        """
        tokens: [(symbol, raw tone)], forced: {token index: duration ms}.
        Returns (float audio, per-token (start, end) in samples, where each
        token's span includes half of each neighboring blank). With
        return_latents, also returns {"z_p", "z": [channels, frames] arrays,
        "spans": per-token (start, end) in frames}.
        """
        torch = self.torch
        phones = [s for s, _ in tokens]
        tones = [t for _, t in tokens]
        pid, tid, lid = self.phonemes_to_ids(phones, tones, "EN")
        pid = self.commons.insert_blanks(pid, 0)
        tid = self.commons.insert_blanks(tid, 0)
        lid = self.commons.insert_blanks(lid, 0)
        t = len(pid)
        net = self.net_g
        torch.manual_seed(self.seed)
        with torch.no_grad():
            # infer(), split open so the frame counts can be overridden
            # before the alignment path is built.
            sid = torch.LongTensor([0])
            g = net.emb_g(sid).unsqueeze(-1)
            x, m_p, logs_p, x_mask = net.enc_p(
                torch.LongTensor([pid]), torch.LongTensor([t]), torch.LongTensor([tid]),
                torch.LongTensor([lid]), torch.zeros(1, 1024, t), torch.zeros(1, 768, t),
                g=None if net.use_vc else g)
            w = torch.exp(net.dp(x, x_mask, g=g)) * x_mask * self.length_scale
            w_ceil = torch.ceil(w)
            frame_ms = 1000.0 * self.hop / self.sample_rate
            if self.durations == "table":
                for i, ms in forced.items():
                    j = 2 * i + 1  # position after insert_blanks
                    target = ms / frame_ms
                    # Half of each neighboring blank counts toward this
                    # phoneme; if that alone overshoots a short phoneme
                    # (stops), shrink the blanks so the token keeps >= 1 frame.
                    half_blanks = float(w_ceil[0, 0, j - 1] + w_ceil[0, 0, j + 1]) / 2
                    if half_blanks > target - 1:
                        scale = max(0.0, target - 1) / half_blanks
                        for b in (j - 1, j + 1):
                            w_ceil[0, 0, b] = torch.floor(w_ceil[0, 0, b] * scale)
                        half_blanks = float(w_ceil[0, 0, j - 1] + w_ceil[0, 0, j + 1]) / 2
                    w_ceil[0, 0, j] = max(1, round(target - half_blanks))
            y_lengths = torch.clamp_min(torch.sum(w_ceil, [1, 2]), 1).long()
            y_mask = torch.unsqueeze(self.commons.create_length_mask(y_lengths, None), 1).to(x_mask.dtype)
            attn_mask = torch.unsqueeze(x_mask, 2) * torch.unsqueeze(y_mask, -1)
            attn = self.commons.compute_alignment_path(w_ceil, attn_mask)
            m_p = torch.matmul(attn.squeeze(1), m_p.transpose(1, 2)).transpose(1, 2)
            logs_p = torch.matmul(attn.squeeze(1), logs_p.transpose(1, 2)).transpose(1, 2)
            z_p = m_p + torch.randn_like(m_p) * torch.exp(logs_p) * self.noise_scale
            z = net.flow(z_p, y_mask, g=g, reverse=True)
            audio = net.dec(z * y_mask, g=g)[0, 0].numpy()

        frames = attn[0, 0].sum(0).long().tolist()  # frames per (blanked) token
        bounds = np.concatenate([[0], np.cumsum(frames)])
        spans = []
        for i in range(len(tokens)):
            j = 2 * i + 1
            start = bounds[j] - frames[j - 1] / 2
            end = bounds[j + 1] + frames[j + 1] / 2
            spans.append((start, end))
        sample_spans = [(a * self.hop, b * self.hop) for a, b in spans]
        if return_latents:
            return audio, sample_spans, {"z_p": z_p[0].numpy(), "z": z[0].numpy(), "spans": spans}
        return audio, sample_spans

    def decode(self, latent, space="z"):
        """[channels, frames] latent -> float audio (frames * hop samples)."""
        torch = self.torch
        net = self.net_g
        with torch.no_grad():
            g = net.emb_g(torch.LongTensor([0])).unsqueeze(-1)
            x = torch.from_numpy(np.ascontiguousarray(latent, dtype=np.float32)).unsqueeze(0)
            if space == "z_p":
                x = net.flow(x, torch.ones(1, 1, x.shape[2]), g=g, reverse=True)
            return net.dec(x, g=g)[0, 0].numpy()


def snap_to_zero_crossing(audio, pos, window):
    """Nearest upward zero crossing to pos within +-window samples (else pos)."""
    pos = int(round(pos))
    lo, hi = max(1, pos - window), min(len(audio) - 1, pos + window)
    if lo >= hi:
        return pos
    seg = audio[lo - 1:hi]
    idx = np.nonzero((seg[:-1] < 0) & (seg[1:] >= 0))[0]
    if len(idx) == 0:
        return pos
    candidates = idx + lo
    return int(candidates[np.argmin(np.abs(candidates - pos))])


def cut(audio, start, end, window):
    """audio[start:end] with zero-crossing-snapped edges, zero-padded past either end."""
    s = int(round(start)) if start < 0 else snap_to_zero_crossing(audio, start, window)
    e = int(round(end)) if end > len(audio) else snap_to_zero_crossing(audio, end, window)
    pad_l, pad_r = max(0, -s), max(0, e - len(audio))
    return np.concatenate([np.zeros(pad_l), audio[max(0, s):min(len(audio), e)], np.zeros(pad_r)])


def plan_diphone(p1, p2):
    """-> (tokens, forced, cutter(spans, ms_to_samples)) or None for SIL_SIL."""
    if p1 == "SIL" and p2 == "SIL":
        return None
    if p1 == "SIL":
        tokens = [("_", 0), to_tinytts(p2), CONTEXT, (".", 0), ("_", 0)]
        return tokens, {1: PHONEME_DURATIONS_MS[p2]}, \
            lambda sp, ms: (sp[1][0] - ms(SILENCE_BOUNDARY_MS), (sp[1][0] + sp[1][1]) / 2)
    if p2 == "SIL":
        tokens = [("_", 0), CONTEXT, to_tinytts(p1), (".", 0), ("_", 0)]
        return tokens, {2: PHONEME_DURATIONS_MS[p1]}, \
            lambda sp, ms: ((sp[2][0] + sp[2][1]) / 2, sp[2][1] + ms(SILENCE_BOUNDARY_MS))
    tokens = [("_", 0), CONTEXT, to_tinytts(p1), to_tinytts(p2), CONTEXT, (".", 0), ("_", 0)]
    return tokens, {2: PHONEME_DURATIONS_MS[p1], 3: PHONEME_DURATIONS_MS[p2]}, \
        lambda sp, ms: ((sp[2][0] + sp[2][1]) / 2, (sp[3][0] + sp[3][1]) / 2)


# Carriers for standalone phonemes: what surrounds X while it is synthesized.
# "schwa" bleeds the neighbors' formant transitions into X's edges; "pause"
# and "edge" surround X with silence instead (the model has no word-space
# symbol, so a comma pause or the utterance boundary is the closest thing).
PHONEME_CONTEXTS = {
    "schwa": ([("_", 0), CONTEXT], [CONTEXT, (".", 0), ("_", 0)]),
    "pause": ([("_", 0), (",", 0)], [(",", 0), ("_", 0)]),
    "edge": ([("_", 0)], [(".", 0), ("_", 0)]),
}


def plan_phoneme(p, context="schwa"):
    before, after = PHONEME_CONTEXTS[context]
    i = len(before)
    tokens = before + [to_tinytts(p)] + after
    return tokens, {i: PHONEME_DURATIONS_MS[p]}, lambda sp, ms: sp[i]


def expected_ms(name, durations=PHONEME_DURATIONS_MS):
    if "_" not in name:
        return durations[name]
    p1, p2 = name.split("_")
    if p1 == p2 == "SIL":
        return PURE_SILENCE_MS
    side = lambda p: SILENCE_BOUNDARY_MS if p == "SIL" else durations[p] / 2
    return side(p1) + side(p2)


def run_sox(args):
    subprocess.run(["sox", *args], check=True, stderr=subprocess.PIPE)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--research-dir", default=DEFAULT_RESEARCH_DIR, help="TinyTTS research/ directory")
    p.add_argument("--checkpoint", help="G_*.pth (default: the released HF checkpoint)")
    p.add_argument("--out-dir", default=SCRIPT_DIR)
    p.add_argument("--only", choices=["all", "diphones", "phonemes"], default="all")
    p.add_argument("--units", help="comma-separated subset, e.g. AA_B,S,SIL_T")
    p.add_argument("--durations", choices=["table", "predicted"], default="table",
                   help="force Phonemes.h durations (default) or keep the model's own")
    p.add_argument("--noise-scale", type=float, default=0.667)
    p.add_argument("--length-scale", type=float, default=1.0)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--phoneme-context", choices=sorted(PHONEME_CONTEXTS), default="pause",
                   help="carrier for standalone phonemes (default: pause)")
    p.add_argument("--rate", type=int, default=8000, help="sample rate of the compressed output")
    args = p.parse_args()

    units = []  # (kind, name)
    if args.only in ("all", "diphones"):
        units += [("diphones", f"{a}_{b}") for a in DIPHONE_SYMBOLS for b in DIPHONE_SYMBOLS]
    if args.only in ("all", "phonemes"):
        units += [("phonemes", ph) for ph in PHONEMES]
    if args.units:
        wanted = set(args.units.split(","))
        units = [u for u in units if u[1] in wanted]
        unknown = wanted - {u[1] for u in units}
        if unknown:
            raise SystemExit(f"unknown units: {', '.join(sorted(unknown))}")

    synth = UnitSynthesizer(args.research_dir, args.checkpoint, args.noise_scale,
                            args.length_scale, args.durations, args.seed)
    sr = synth.sample_rate
    ms = lambda v: v * sr / 1000.0
    window = int(ms(ZERO_CROSSING_WINDOW_MS))
    print(f"TinyTTS model: {sr} Hz, hop {synth.hop}; synthesizing {len(units)} units...")

    clips = {}
    for n, (kind, name) in enumerate(units, 1):
        if kind == "diphones":
            plan = plan_diphone(*name.split("_"))
            if plan is None:
                clips[(kind, name)] = np.zeros(int(ms(PURE_SILENCE_MS)))
                continue
        else:
            plan = plan_phoneme(name, args.phoneme_context)
        tokens, forced, cutter = plan
        audio, spans = synth.synthesize(tokens, forced)
        start, end = cutter(spans, ms)
        clips[(kind, name)] = cut(audio, start, end, window)
        if n % 100 == 0 or n == len(units):
            print(f"  {n}/{len(units)}")

    write_units(clips, args.out_dir, sr, args.rate,
                {"hop": synth.hop, "durations": args.durations, "noise_scale": args.noise_scale,
                 "length_scale": args.length_scale, "seed": args.seed})


def write_units(clips, out_dir, sr, rate, meta):
    """
    clips: {(kind, name): float audio at sr}. Writes each kind's original/ and
    compressed/ WAVs plus manifest.json under out_dir.
    """
    # One gain for the whole corpus (not per file, like the MBROLA scripts'
    # `gain -n`), so units keep their relative loudness when concatenated.
    peak = max(float(np.max(np.abs(c))) for c in clips.values() if len(c))
    gain = 10 ** (PEAK_DBFS / 20) / peak if peak > 0 else 1.0

    codec_dir = {"diphones": "adpcm", "phonemes": "pcm8bit"}
    codec_args = {"diphones": ["-e", "ima-adpcm"], "phonemes": ["-b", "8", "-e", "unsigned-integer"]}
    manifest = {"sample_rate": sr, **meta, "gain": gain, "units": {}}
    import soundfile as sf
    with tempfile.TemporaryDirectory() as tmp:
        for (kind, name), clip in clips.items():
            orig_dir = os.path.join(out_dir, kind, "original")
            comp_dir = os.path.join(out_dir, kind, codec_dir[kind])
            os.makedirs(orig_dir, exist_ok=True)
            os.makedirs(comp_dir, exist_ok=True)
            raw = os.path.join(tmp, f"{name}.wav")
            sf.write(raw, np.clip(clip * gain, -1, 1).astype(np.float32), sr, subtype="FLOAT")
            run_sox([raw, "-r", "22050", "-b", "16", "-c", "1", os.path.join(orig_dir, f"{name}.wav")])
            run_sox([raw, "-r", str(rate), "-c", "1", *codec_args[kind],
                     os.path.join(comp_dir, f"{name}.wav")])
            actual = 1000.0 * len(clip) / sr
            manifest["units"][f"{kind}/{name}"] = {"expected_ms": expected_ms(name, meta.get("duration_ms", PHONEME_DURATIONS_MS)),
                                                   "actual_ms": round(actual, 1)}

    path = os.path.join(out_dir, "manifest.json")
    if os.path.exists(path):  # merge with earlier (e.g. --units) runs
        with open(path) as f:
            old = json.load(f)
        old_units = old.get("units", {})
        old_units.update(manifest["units"])
        manifest["units"] = old_units
    with open(path, "w") as f:
        json.dump(manifest, f, indent=1)

    diffs = [abs(u["actual_ms"] - u["expected_ms"]) for u in manifest["units"].values()]
    print(f"wrote {len(clips)} units to {out_dir}, gain {gain:.3f}; "
          f"duration error vs. target: mean {np.mean(diffs):.1f} ms, max {np.max(diffs):.1f} ms")
    print(f"next: python3 ../diphones/generate_wav_dictionary.py --input {codec_dir['diphones']} ...")


if __name__ == "__main__":
    main()
