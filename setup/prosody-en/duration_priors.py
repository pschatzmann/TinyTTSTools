"""
Per-phoneme relative duration weights, used ONLY to split a
forced-aligned WORD's total duration across its constituent phonemes
(align.py has no phoneme-level timing directly -- see its module
docstring for why: the aligner is a word-level CTC model, chosen to keep
a clean MIT/LibriSpeech-derived license chain instead of the
CC-BY-NC-licensed torchaudio.pipelines.MMS_FA phoneme aligner).

These are the same base (stress-digit-stripped) English phoneme
durations already hand-tuned in
src/TinyTTSTools/Vocoder/FormantRules.h's kRules[] table -- reused here
rather than inventing a second, redundant set of numbers, and because
they already encode the project's own judgment of each phoneme's
relative length (vowels ~150ms, stops ~70ms, fricatives ~100ms, etc.).
Only used as a proportional SPLIT WEIGHT within one word's real
(measured) total duration, never as an absolute duration itself -- the
model's actual training target is still real, aligned speech timing, not
these numbers.
"""

# Extracted from FormantRules.h's kRules[] (English-only entries, before
# the "International / IPA extension" section) -- keep in sync if that
# table's durations change.
BASE_DURATION_MS = {
    "SIL": 400, "SP": 30,
    "AA": 150, "AE": 150, "AH": 150, "AH0": 80, "AO": 150, "AW": 150,
    "AY": 150, "EH": 150, "ER": 150, "ER0": 90, "EY": 150, "IH": 150,
    "IY": 150, "OW": 150, "OY": 150, "UH": 150, "UW": 150,
    "B": 70, "D": 70, "G": 70, "K": 70, "P": 70, "T": 70,
    "DH": 100, "F": 100, "HH": 100, "S": 100, "SH": 100, "TH": 100,
    "V": 100, "Z": 100, "ZH": 100,
    "CH": 70, "JH": 70,
    "L": 120, "R": 120, "W": 80, "Y": 80,
    "M": 120, "N": 120, "NG": 120,
}


def strip_stress(phoneme: str) -> str:
    """'AH1' -> 'AH', 'ER0' -> 'ER0' (kept -- ER0/AH0 are FormantRules.h's
    own distinct reduced-vowel entries, not a stress-digit-1/2 case),
    'S' -> 'S'."""
    if phoneme and phoneme[-1] in "12" and phoneme not in ("AH0", "ER0"):
        return phoneme[:-1]
    return phoneme


def weight_for(phoneme: str) -> float:
    return float(BASE_DURATION_MS.get(strip_stress(phoneme), 100))


def split_word_duration(phonemes, total_ms: float):
    """Proportionally splits `total_ms` across `phonemes` (a list of
    ARPAbet symbols, no SIL/SP inside a word) by each phoneme's
    weight_for(), preserving the exact sum."""
    weights = [weight_for(p) for p in phonemes]
    wsum = sum(weights) or 1.0
    return [total_ms * w / wsum for w in weights]
