#!/usr/bin/env python3
"""
Pitch-normalize the phoneme/diphone units unit_model.py (or
extract_units.py) generated.

Each unit's latent trajectory comes from averaging real-word occurrences
collected from DIFFERENT utterances, with no explicit pitch control during
collection -- TinyTTS's latent space doesn't disentangle pitch from
content, so each phoneme's averaged trajectory inherits whatever pitch was
prevalent in ITS OWN sample of occurrences, with no shared target across
the whole inventory. Measured directly on a real generated set: vowel
units ranged from 126Hz to 188Hz median F0 (a ~49% spread) -- clearly
audible as inconsistent pitch once concatenated, since PhonemeVocoder/
DiphoneVocoder play these back verbatim with NO pitch correction (unlike
PSOLAVocoder, which re-pitches everything to one target regardless of the
source's native pitch -- this inconsistency doesn't matter for that
vocoder, only for the two that just concatenate raw recordings).

This is a pure post-process on the ALREADY-GENERATED original/*.wav units
(22.05kHz 16-bit) -- it doesn't touch unit_model.py or TinyTTS at all, so
it can be rerun cheaply without the research venv/checkpoint. For every
voiced unit (phonemes: by base ARPAbet symbol; diphones: if either half is
voiced), estimates its own median F0 (librosa.pyin, same method
setup/prosody-en/build_targets.py uses) and pitch-shifts the whole clip
(librosa.effects.pitch_shift -- preserves duration) to a single common
target (--target-hz, default 120Hz, matching PSOLAVocoder's own
defaultPitchHz_ -- see src/TinyTTSTools/Vocoder/PSOLAVocoder.h -- so a
caller who never overrides pitch gets units already close to what that
vocoder would have re-pitched them to anyway). Units with no reliably
voiced content (most consonants, SIL_SIL) are left untouched -- nothing
to normalize.

After this, the compressed tier (phonemes/pcm8bit, diphones/adpcm) is
regenerated from the corrected original/ WAVs via the same sox invocation
extract_units.py/unit_model.py use, so it's never stale relative to
original/. The actual C++ dictionary header still needs the existing
downstream step re-run (generate_wav_dictionary.py) to pick up the
corrected audio -- this script only fixes the WAVs, not the embedded
dictionary.

Usage:
    python3 normalize_pitch.py --units-dir model-units [--target-hz 120]
    python3 normalize_pitch.py --units-dir model-units --dry-run   # report only
"""
import argparse
import os
import re
import subprocess
import sys
import tempfile

import numpy as np

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)
from extract_units import VOWELS, CONSONANTS  # noqa: E402

VOICED_CONSONANTS = {"B", "D", "DH", "G", "JH", "L", "M", "N", "NG", "R", "V", "W", "Y", "Z", "ZH"}
VOICED_BASES = set(VOWELS) | {"AH0", "ER0"} | VOICED_CONSONANTS
MIN_VOICED_FRAMES = 3  # below this, pyin's median F0 is too noisy to trust


def base_symbol(name: str) -> str:
    """'AH0' stays 'AH0' (own entry); strip a lone trailing digit otherwise
    (not used here, kept for parity with build_targets.py's convention) --
    phoneme/diphone side names are already bare ARPAbet, no stress digit."""
    return name


# librosa.pyin's own default frame_length (2048) is far too coarse for
# these short (~100-170ms) units -- same lesson as
# setup/prosody-en/build_targets.py's PITCH_FRAME_LENGTH fix. Scaled to
# keep the same ~23ms window at this script's 22050Hz units (vs. that
# script's 16kHz training audio).
PITCH_FRAME_LENGTH = 512
PITCH_HOP_LENGTH = PITCH_FRAME_LENGTH // 4


def measure_f0(y, sr):
    import librosa
    frame_length = min(PITCH_FRAME_LENGTH, len(y))
    hop_length = max(frame_length // 4, 1)
    f0, voiced_flag, _ = librosa.pyin(
        y.astype(np.float64), fmin=librosa.note_to_hz("C2"), fmax=librosa.note_to_hz("C6"), sr=sr,
        frame_length=frame_length, hop_length=hop_length)
    voiced = f0[voiced_flag == True]  # noqa: E712
    if len(voiced) < MIN_VOICED_FRAMES:
        return None
    return float(np.median(voiced))


def pitch_shift_to(y, sr, measured_hz, target_hz):
    import librosa
    semitones = 12.0 * np.log2(target_hz / measured_hz)
    return librosa.effects.pitch_shift(y.astype(np.float32), sr=sr, n_steps=semitones)


def is_voiced_unit(kind: str, name: str) -> bool:
    if kind == "phonemes":
        return name in VOICED_BASES
    # diphones: "A_B" -- normalize if either side is voiced (SIL counts as
    # not voiced -- nothing to measure there).
    sides = name.split("_")
    return any(s in VOICED_BASES for s in sides)


def run_sox(args):
    subprocess.run(["sox", *args], check=True, stderr=subprocess.PIPE)


def process_kind(units_dir, kind, codec_dir, codec_args, rate, target_hz, dry_run):
    import soundfile as sf
    orig_dir = os.path.join(units_dir, kind, "original")
    comp_dir = os.path.join(units_dir, kind, codec_dir)
    if not os.path.isdir(orig_dir):
        return
    names = sorted(f[:-4] for f in os.listdir(orig_dir) if f.endswith(".wav"))
    n_shifted, n_skipped = 0, 0
    for name in names:
        path = os.path.join(orig_dir, name + ".wav")
        y, sr = sf.read(path)
        if not is_voiced_unit(kind, name):
            n_skipped += 1
            continue
        measured = measure_f0(y, sr)
        if measured is None:
            print(f"  {kind}/{name}: no reliable F0 measured -- skipped")
            n_skipped += 1
            continue
        shifted = pitch_shift_to(y, sr, measured, target_hz)
        check = measure_f0(shifted, sr)
        print(f"  {kind}/{name}: {measured:.1f}Hz -> {target_hz:.1f}Hz target "
              f"(re-measured: {check:.1f}Hz)" if check else
              f"  {kind}/{name}: {measured:.1f}Hz -> {target_hz:.1f}Hz target")
        n_shifted += 1
        if dry_run:
            continue
        with tempfile.TemporaryDirectory() as tmp:
            raw = os.path.join(tmp, name + ".wav")
            sf.write(raw, np.clip(shifted, -1, 1).astype(np.float32), sr, subtype="FLOAT")
            run_sox([raw, "-r", "22050", "-b", "16", "-c", "1", path])
            run_sox([raw, "-r", str(rate), "-c", "1", *codec_args, os.path.join(comp_dir, name + ".wav")])
    print(f"{kind}: {n_shifted} shifted, {n_skipped} left unchanged (unvoiced/no reliable F0)")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--units-dir", required=True, help="e.g. model-units (unit_model.py's --out-dir)")
    ap.add_argument("--target-hz", type=float, default=120.0,
                    help="common target pitch -- default matches PSOLAVocoder's defaultPitchHz_")
    ap.add_argument("--rate", type=int, default=8000, help="sample rate of the compressed tier")
    ap.add_argument("--dry-run", action="store_true", help="measure and report only, write nothing")
    ap.add_argument("--only", choices=["all", "diphones", "phonemes"], default="all")
    args = ap.parse_args()

    if args.only in ("all", "phonemes"):
        process_kind(args.units_dir, "phonemes", "pcm8bit", ["-b", "8", "-e", "unsigned-integer"],
                     args.rate, args.target_hz, args.dry_run)
    if args.only in ("all", "diphones"):
        process_kind(args.units_dir, "diphones", "adpcm", ["-e", "ima-adpcm"],
                     args.rate, args.target_hz, args.dry_run)

    if not args.dry_run:
        print("\nWAVs corrected. Next: re-run the existing downstream dictionary-generation "
              "step(s) (generate_wav_dictionary.py for phonemes/diphones) to pick up the "
              "corrected audio in the embedded C++ dictionary.")


if __name__ == "__main__":
    main()
