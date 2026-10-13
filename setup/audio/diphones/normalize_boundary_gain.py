#!/usr/bin/env python3
"""
Boost quiet SIL_X/X_SIL (utterance-boundary) diphones toward a reasonable
fraction of mid-utterance loudness.

Measured directly on this corpus: mid-utterance diphones (X_Y, neither
side SIL) have a median peak amplitude of ~0.226, but SIL_X/X_SIL units
average ~2-4x quieter (observed medians: SIL_X ~0.115, X_SIL ~0.073), with
some units (e.g. the ones normalize_pitch.py/this corpus's own outlier
audit found) 5-10x quieter than that. This predates any of this project's
own processing -- likely because collect() (see unit_model.py) extracts
these edge spans from real words after comma-pauses in TinyTTS's own
synthesis, where speech naturally softens near a pause, and averaging
many occurrences (especially of brief/transient sounds) smears that
further. Some softening at a word's edge is natural and expected; this
corpus's degree of it reads as "weak"/"missing" rather than natural edge
tapering (confirmed via real listening tests -- see
setup/audio/diphones/README.md or the project's own change history for
"how"/"are" specifically).

This never ATTENUATES a unit, only boosts units quieter than the target,
and clips to a safe ceiling to avoid introducing distortion. It does NOT
touch mid-utterance (X_Y) diphones at all -- those already sound right.

Usage:
    python3 normalize_boundary_gain.py [--target-factor 0.65] [--dry-run]
"""
import argparse
import glob
import os
import subprocess
import tempfile

import numpy as np
import soundfile as sf

HERE = os.path.dirname(os.path.abspath(__file__))


def run_sox(args):
    subprocess.run(["sox", *args], check=True, stderr=subprocess.PIPE)


# ARPAbet consonants whose primary acoustic content is turbulent-airflow
# noise, not periodic voicing -- e.g. HH is aspiration noise by nature,
# not quiet speech. Boosting a naturally-voiced-but-quiet unit makes it
# sound more present without changing its character; boosting one of
# these makes the NOISE disproportionately louder/harsher instead,
# confirmed via listening test ("how" -> "higschg" after boosting
# SIL_HH ~5x -- the aspiration noise became the dominant, harsh-sounding
# feature instead of blending naturally into the following vowel). Skip
# boosting any boundary diphone whose non-SIL side is one of these.
UNVOICED = {"CH", "F", "HH", "K", "P", "S", "SH", "T", "TH"}


def classify(name: str) -> str:
    if name == "SIL_SIL":
        return "sil_sil"
    if name.startswith("SIL_"):
        return "unvoiced" if name[4:] in UNVOICED else "sil_x"
    if name.endswith("_SIL"):
        return "unvoiced" if name[:-4] in UNVOICED else "x_sil"
    return "mid"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--units-dir", default=HERE, help="directory containing original/ and adpcm/")
    ap.add_argument("--target-factor", type=float, default=0.65,
                    help="boundary units are boosted toward this fraction of the "
                         "mid-utterance median peak (never above it)")
    ap.add_argument("--max-gain", type=float, default=8.0,
                    help="cap on how much any single unit gets boosted, so a near-"
                         "silent/degenerate unit doesn't get amplified into pure noise")
    ap.add_argument("--clip-ceiling", type=float, default=0.97)
    ap.add_argument("--rate", type=int, default=8000)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    orig_dir = os.path.join(args.units_dir, "original")
    comp_dir = os.path.join(args.units_dir, "adpcm")

    files = sorted(glob.glob(os.path.join(orig_dir, "*.wav")))
    mid_peaks = []
    kinds = {}
    for path in files:
        name = os.path.basename(path)[:-4]
        kind = classify(name)
        kinds[name] = kind
        if kind == "mid":
            y, sr = sf.read(path)
            if len(y):
                mid_peaks.append(float(np.max(np.abs(y))))

    mid_median = float(np.median(mid_peaks))
    target_peak = mid_median * args.target_factor
    print(f"mid-utterance median peak: {mid_median:.4f}  ->  boundary target: {target_peak:.4f}")

    n_boosted, n_skipped = 0, 0
    for path in files:
        name = os.path.basename(path)[:-4]
        kind = kinds[name]
        if kind in ("mid", "sil_sil", "unvoiced"):
            continue
        y, sr = sf.read(path)
        if len(y) == 0:
            n_skipped += 1
            continue
        peak = float(np.max(np.abs(y)))
        if peak <= 1e-6 or peak >= target_peak:
            n_skipped += 1
            continue
        gain = min(target_peak / peak, args.max_gain)
        boosted = np.clip(y * gain, -args.clip_ceiling, args.clip_ceiling)
        new_peak = float(np.max(np.abs(boosted)))
        print(f"  {name:10s} {peak:.4f} -> {new_peak:.4f}  (gain {gain:.2f}x)")
        n_boosted += 1
        if args.dry_run:
            continue
        with tempfile.TemporaryDirectory() as tmp:
            raw = os.path.join(tmp, name + ".wav")
            sf.write(raw, boosted.astype(np.float32), sr, subtype="FLOAT")
            run_sox([raw, "-r", "22050", "-b", "16", "-c", "1", path])
            run_sox([raw, "-r", str(args.rate), "-c", "1", "-e", "ima-adpcm",
                     os.path.join(comp_dir, name + ".wav")])

    print(f"\n{n_boosted} boundary units boosted, {n_skipped} left unchanged "
          f"(already loud enough, or no measurable content)")
    if not args.dry_run:
        print("Next: re-run generate_wav_dictionary.py to rebuild the embedded C++ dictionary.")


if __name__ == "__main__":
    main()
