"""
Shared vocabulary for the English prosody model, matching
src/TinyTTSTools/Prosody/ProsodyNeuralModel.h EXACTLY -- every index here
must agree with that file's phonemeIndexFor()/kTable or a trained model's
weights won't line up with the right phoneme embeddings when loaded there.

This is an independent vocabulary from setup/neural-en/vocab.py's G2P
table (different model, different job), but intentionally reuses the same
74-symbol ARPAbet phoneme list (TinyTTSTools's own phoneme inventory,
including stress-digit variants) so the two stay easy to compare, plus two
extra tokens this model actually needs to see at inference time: "SIL"
and "SP", the punctuation-silence and inter-word-pause tokens
TinyTTSTools::toPhonemes() (src/TinyTTSTools.h) inserts directly into the
phoneme stream passed to sayPhonemes() -- a prosody model that ignores
them can't learn phrase-final lengthening or pre-pause effects, since it
never even sees where the pauses are.
"""

PAD, UNK, SIL, SP = 0, 1, 2, 3

# Index 4-77: same 74 ARPAbet symbols as setup/neural-en/vocab.py's
# PHONEME_TABLE, in the same order (kept identical on purpose -- no
# functional requirement to match G2P's own indices since this is a
# separate model/vocab, but it keeps the two tables easy to diff and
# avoids two different orderings of the same 74 symbols).
_ARPABET = [
    "AA", "AA1", "AA2", "AE", "AE1", "AE2", "AH0", "AH1", "AH2",
    "AO", "AO1", "AO2", "AW", "AW1", "AW2", "AY", "AY1", "AY2",
    "B", "CH", "D", "DH",
    "EH", "EH1", "EH2", "ER0", "ER1", "ER2", "EY", "EY1", "EY2",
    "F", "G", "HH",
    "IH", "IH1", "IH2", "IY", "IY1", "IY2",
    "JH", "K", "L", "M", "N", "NG",
    "OW", "OW1", "OW2", "OY", "OY1", "OY2",
    "P", "R", "S", "SH", "T", "TH",
    "UH", "UH1", "UH2", "UW", "UW1", "UW2",
    "V", "W", "Y", "Z", "ZH",
]
assert len(_ARPABET) == 69

PHONEME_TABLE = [None, None, "SIL", "SP"] + _ARPABET
NUM_PHONEMES = len(PHONEME_TABLE)  # 73

# Regression targets, in this fixed order -- MUST match
# ProsodyNeuralModel.h's output-head order and setup/prosody-en/model.py's
# NUM_TARGETS.
TARGETS = ["duration_ms", "f0_start_ratio", "f0_mid_ratio", "f0_end_ratio", "voicing"]
NUM_TARGETS = len(TARGETS)


def build_index():
    return {sym: i for i, sym in enumerate(PHONEME_TABLE) if sym is not None}


PHONEME_TO_INDEX = build_index()


def phoneme_index(symbol: str) -> int:
    return PHONEME_TO_INDEX.get(symbol, UNK)
