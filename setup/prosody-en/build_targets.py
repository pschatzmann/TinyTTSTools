#!/usr/bin/env python3
"""
Build per-utterance prosody training targets from LJSpeech.

For each utterance:
  1. Force-align the transcript to the audio at WORD level using
     torchaudio's MIT-licensed, LibriSpeech-trained wav2vec2 CTC model
     (WAV2VEC2_ASR_BASE_960H) -- NOT torchaudio.pipelines.MMS_FA, which
     does real phoneme-level alignment but is CC-BY-NC-4.0-licensed;
     word-level alignment with an MIT model keeps a clean license chain
     for this pipeline while still capturing real pause/phrasing timing
     and (via pitch tracking below) real intonation.
  2. Phonemize each word via the existing CMU dictionary
     (setup/dictionary-en/cmudict_dump.txt) -- words not found there are
     dropped (skips the whole utterance) rather than guessed, to keep
     targets clean.
  3. Split each word's measured duration across its phonemes
     proportionally, using duration_priors.py's per-phoneme weights
     (reused from FormantRules.h's own hand-tuned relative durations) --
     an approximation for intra-word timing, not measured, but the
     word-level total (and all inter-word pause timing) IS measured.
  4. Track F0 with librosa.pyin over the whole utterance; for each
     phoneme's aligned interval, sample F0 at 10/50/90% of the interval
     and normalize each by the utterance's own median voiced F0, giving
     f0_start_ratio/f0_mid_ratio/f0_end_ratio -- multipliers, not
     absolute Hz, so training stays independent of LJSpeech's speaker.
  5. voicing = fraction of voiced frames (pyin's voiced_flag) within the
     phoneme's interval.
  6. Insert "SIL" for the leading/trailing utterance silence and "SP"
     between every pair of words, both with their REAL measured duration
     (not a fixed default) -- exactly the tokens
     TinyTTSTools::toPhonemes() inserts at inference time.

Writes one JSON line per utterance to targets.jsonl:
  {"id": "LJ001-0001",
   "phonemes": ["SIL", "DH", "AH0", "SP", "K", "AE1", "T", "SIL"],
   "duration_ms": [...], "f0_start_ratio": [...], "f0_mid_ratio": [...],
   "f0_end_ratio": [...], "voicing": [...]}
(all five arrays the same length as "phonemes")

Usage:
    python3 build_targets.py --ljspeech-dir /path/to/LJSpeech-1.1 \
        --limit 2000  # optional: process only the first N utterances
"""
import argparse
import csv
import json
import sys
from pathlib import Path

import numpy as np
import soundfile as sf
import torch
import torchaudio

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
from duration_priors import split_word_duration

MIN_PAUSE_MS = 10.0   # floor for a measured inter-word gap, AFTER SP_BIAS_MS correction
MIN_SIL_MS = 30.0     # floor for leading/trailing utterance silence
# Rough per-boundary inflation subtracted from every measured inter-word
# gap before use -- see build_targets_from_alignment()'s SP-duration comment. Picked
# to bring this pipeline's own measured mid-utterance SP median (~100ms,
# audited against real natural inter-word timing) down near
# FormantRules.h's existing hand-tuned SP default (30ms); re-audit the
# duration_ms distribution per phoneme in a fresh targets.jsonl after
# changing the aligner or corpus, since the true bias likely isn't a
# universal constant.
SP_BIAS_MS = 70.0


def load_cmudict(path: Path):
    d = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if len(parts) != 2:
                continue
            word, phones = parts
            d[word.lower()] = phones.split()
    return d


def normalize_words(text: str):
    """Splits into words containing only letters/apostrophes (matching
    the wav2vec2 label alphabet) -- punctuation is dropped, not treated
    as a separate token, since we align at the word level."""
    words = []
    cur = []
    for ch in text:
        if ch.isalpha() or ch == "'":
            cur.append(ch)
        else:
            if cur:
                words.append("".join(cur))
                cur = []
    if cur:
        words.append("".join(cur))
    return words


class Aligner:
    """Word-level forced alignment via a CTC ASR model, following
    torchaudio's standard forced-alignment recipe (emission -> forced
    align -> run-length-merge per-frame labels back to per-character
    spans -> group by '|' word-boundary character into word spans)."""

    def __init__(self, device="cpu"):
        bundle = torchaudio.pipelines.WAV2VEC2_ASR_BASE_960H
        self.sample_rate = bundle.sample_rate
        self.model = bundle.get_model().to(device)
        self.model.eval()
        self.device = device
        labels = bundle.get_labels()  # ('-', '|', 'E', 'T', ...)
        self.blank_id = labels.index("-")
        self.char_to_id = {c: i for i, c in enumerate(labels)}

    @torch.inference_mode()
    def align_words(self, waveform: torch.Tensor, words):
        """waveform: [1, num_samples] at self.sample_rate. words: list of
        alpha/apostrophe-only word strings. Returns a list of (word,
        start_sec, end_sec), or None if any character falls outside the
        model's alphabet or alignment fails."""
        transcript_chars = []
        word_char_spans = []  # (first_idx, last_idx) into transcript_chars
        for i, w in enumerate(words):
            if i > 0:
                transcript_chars.append("|")
            start = len(transcript_chars)
            for ch in w.upper():
                if ch not in self.char_to_id:
                    return None
                transcript_chars.append(ch)
            word_char_spans.append((start, len(transcript_chars) - 1))

        targets = torch.tensor([[self.char_to_id[c] for c in transcript_chars]],
                                dtype=torch.long, device=self.device)

        emission, _ = self.model(waveform.to(self.device))
        log_probs = torch.log_softmax(emission, dim=-1)
        num_frames = log_probs.size(1)

        aligned_tokens, _ = torchaudio.functional.forced_align(
            log_probs, targets, blank=self.blank_id)
        aligned_tokens = aligned_tokens[0].tolist()  # len == num_frames

        # Run-length encode, dropping blank runs -- CTC forced alignment
        # always places a blank between two adjacent identical target
        # symbols, so this correctly yields exactly len(transcript_chars)
        # spans, in order, one per target position.
        spans = []  # (target_position, first_frame, last_frame)
        pos = -1
        run_start = None
        prev_label = None
        for frame, label in enumerate(aligned_tokens + [None]):
            if label != prev_label:
                if prev_label is not None and prev_label != self.blank_id:
                    pos += 1
                    spans.append((pos, run_start, frame - 1))
                elif prev_label == self.blank_id:
                    pass
                run_start = frame
                prev_label = label
        if len(spans) != len(transcript_chars):
            return None  # alignment didn't land 1:1 -- skip this utterance

        ratio = waveform.size(1) / num_frames / self.sample_rate
        results = []
        for w, (c0, c1) in zip(words, word_char_spans):
            f0 = spans[c0][1]
            f1 = spans[c1][2]
            results.append((w, f0 * ratio, (f1 + 1) * ratio))
        return results


# librosa.pyin's own default frame_length (2048, a 128ms window at 16kHz)
# is far too coarse for this corpus -- audited directly against real audio
# by comparing measured voicing_fraction against each phoneme's OWN
# inherent voiced/unvoiced class (FormantRules.h's PF_VOICED flag), split
# by utterance position (see setup/prosody-en/README.md's "Currently
# shipped model" section for the full numbers):
#   frame_length  VOICED-class,last-3-of-utt   UNVOICED-class,mid-utterance
#   2048 (default)        median 0.000                median 1.000 (!)
#   1024                   median 0.429                median 0.500
#    512                   median 0.700                median 0.250
#    256                   median 0.647                median 0.133
# A large window lets neighboring voiced material "bleed" into a short
# consonant's analysis window (explaining unvoiced consonants scoring
# artificially high) and loses periodicity lock on quieter/faster speech
# like natural utterance-final trailing-off (explaining voiced phonemes
# there scoring artificially low) -- both symptoms of the SAME underlying
# problem (too little temporal resolution), and both improve monotonically
# as the window shrinks. 512 (32ms) was chosen as a reasonable balance
# before hitting librosa's own frame_length-vs-fmin validity floor (its
# default fmin=C2=~65Hz needs frame_length>=~246 for at least 2 periods
# per frame) -- re-run the same sweep (a version of this experiment is
# preserved nowhere else, redo it ad hoc: reuse an existing
# --align-cache and vary frame_length/hop_length through extract_pitch())
# before trusting a different value blindly.
PITCH_FRAME_LENGTH = 512
PITCH_HOP_LENGTH = PITCH_FRAME_LENGTH // 4


def extract_pitch(wav_path: Path, sr: int):
    import librosa
    y, _ = librosa.load(str(wav_path), sr=sr)
    f0, voiced_flag, _ = librosa.pyin(
        y, fmin=librosa.note_to_hz("C2"), fmax=librosa.note_to_hz("C6"), sr=sr,
        frame_length=PITCH_FRAME_LENGTH, hop_length=PITCH_HOP_LENGTH)
    times = librosa.times_like(f0, sr=sr, hop_length=PITCH_HOP_LENGTH)
    voiced_f0 = f0[voiced_flag == True]  # noqa: E712
    median_f0 = float(np.median(voiced_f0)) if len(voiced_f0) else 150.0
    return times, f0, voiced_flag, median_f0


def sample_f0_ratio(times, f0, voiced_flag, median_f0, t_sec):
    idx = np.searchsorted(times, t_sec)
    idx = min(max(idx, 0), len(times) - 1)
    val = f0[idx]
    if np.isnan(val) or not voiced_flag[idx]:
        return 1.0
    return float(val / median_f0)


def voicing_fraction(times, voiced_flag, t0, t1):
    mask = (times >= t0) & (times < t1)
    if not mask.any():
        return 0.0
    return float(np.mean(voiced_flag[mask].astype(float)))


def align_utterance(text, wav_path, cmudict, aligner):
    """The expensive, rarely-changing half of processing one utterance:
    word-level forced alignment (one wav2vec2 forward pass) + CMU-dict
    phonemization. Returns a plain-data dict (JSON-serializable, see
    load_align_cache()/save_align_cache()) or None if the utterance
    should be dropped (OOV word, or alignment failed) -- cache this
    result (--align-cache) so a pitch/voicing-only change (see
    build_targets_from_alignment()) doesn't need to re-run alignment,
    which is the dominant cost of this whole pipeline (~2.5s/utterance
    vs a few hundred ms for pitch extraction)."""
    words = normalize_words(text)
    if not words:
        return None

    phone_words = []
    for w in words:
        phones = cmudict.get(w.lower())
        if phones is None:
            return None  # OOV -- drop the utterance
        phone_words.append(phones)

    audio_np, sr = sf.read(str(wav_path), dtype="float32", always_2d=True)
    waveform = torch.from_numpy(audio_np.T)  # [channels, samples]
    if sr != aligner.sample_rate:
        waveform = torchaudio.functional.resample(waveform, sr, aligner.sample_rate)
        sr = aligner.sample_rate
    if waveform.size(0) > 1:
        waveform = waveform.mean(dim=0, keepdim=True)

    word_spans = aligner.align_words(waveform, words)
    if word_spans is None:
        return None

    return {
        "words": words,
        "word_spans": [list(s) for s in word_spans],
        "phone_words": phone_words,
        "audio_dur": waveform.size(1) / sr,
        "sr": sr,
    }


def build_targets_from_alignment(utt_id, alignment, wav_path):
    """The cheap, pitch/voicing-parameter-sensitive half -- see
    align_utterance()'s docstring. Takes its cached output, re-extracts
    F0/voicing from the audio (comparatively fast: no wav2vec2 forward
    pass), and builds the final per-phoneme target arrays."""
    word_spans = [tuple(s) for s in alignment["word_spans"]]
    phone_words = alignment["phone_words"]
    audio_dur = alignment["audio_dur"]
    sr = alignment["sr"]

    times, f0, voiced_flag, median_f0 = extract_pitch(wav_path, sr)

    phonemes, dur_ms, f0s, f0m, f0e, voicing = [], [], [], [], [], []

    def add_phone(sym, t0, t1):
        phonemes.append(sym)
        dur_ms.append(max((t1 - t0) * 1000.0, 1.0))
        f0s.append(sample_f0_ratio(times, f0, voiced_flag, median_f0, t0))
        f0m.append(sample_f0_ratio(times, f0, voiced_flag, median_f0, (t0 + t1) / 2))
        f0e.append(sample_f0_ratio(times, f0, voiced_flag, median_f0, t1))
        voicing.append(voicing_fraction(times, voiced_flag, t0, t1))

    # TinyTTSTools::toPhonemes() (src/TinyTTSTools.h) pushes "SP"
    # unconditionally right after EVERY word's own phones (never before
    # the first word, and never a leading "SIL" unless the text literally
    # starts with a "." token) -- match that exact token layout here, so
    # training sees the same structure inference will actually produce.
    #
    # Each SP's duration starts from the raw measured gap to the next
    # word's onset, but that raw gap turned out to be a systematically
    # unreliable pause measurement: word-level CTC forced alignment
    # allocates some frames to the "|" word-boundary token essentially
    # unconditionally (an artifact of how the model was trained, not a
    # real acoustic pause), inflating even fluent same-clause word-to-word
    # gaps to ~100ms+ on average (audited on this pipeline's own output --
    # see docs/SETUP.md's "Neural Prosody" section and
    # ProsodyNeuralModel.h's note on why SP/SIL durations aren't used at
    # inference time from the currently-shipped weights). SP_BIAS_MS
    # removes that roughly-constant per-boundary inflation; MIN_PAUSE_MS
    # is the floor after correction, not before.
    n_words = len(word_spans)
    prev_end = 0.0
    for i in range(n_words):
        word, w0, w1 = word_spans[i]
        phones = phone_words[i]
        splits = split_word_duration(phones, (w1 - w0) * 1000.0)
        t = w0
        for sym, dms in zip(phones, splits):
            t1 = t + dms / 1000.0
            add_phone(sym, t, t1)
            t = t1
        if i + 1 < n_words:
            # Inter-word gap: SP_BIAS_MS corrects for the CTC "|" token's
            # near-unconditional frame allocation (see comment above).
            raw_gap = word_spans[i + 1][1] - w1
            sp_end = w1 + max(raw_gap - SP_BIAS_MS / 1000.0, MIN_PAUSE_MS / 1000.0)
        else:
            # Last word: the gap to audio_dur is real trailing silence,
            # not CTC "|"-token noise (there's no next word, so no "|" was
            # ever aligned here) -- applying SP_BIAS_MS to it doesn't
            # correct anything, it just steals a fixed SP_BIAS_MS from
            # SIL's real measured duration below (this was actually a bug:
            # it made SIL come out as an incorrect *different* constant,
            # SP_BIAS_MS itself, the same failure mode as the original
            # always-MIN_SIL_MS bug this file already fixed once). Use a
            # small nominal pre-silence SP instead, same floor as any
            # other boundary, and let SIL take the entire real remainder.
            sp_end = w1 + MIN_PAUSE_MS / 1000.0
        add_phone("SP", w1, sp_end)
        prev_end = sp_end

    # Trailing SIL gets the real remainder of the recording -- unlike the
    # old (buggy) version of this function, sp_end above no longer reaches
    # all the way to audio_dur on its own, so this is a genuine measured
    # duration, not always MIN_SIL_MS.
    add_phone("SIL", prev_end, max(prev_end + MIN_SIL_MS / 1000.0, audio_dur))

    return {
        "id": utt_id, "phonemes": phonemes, "duration_ms": dur_ms,
        "f0_start_ratio": f0s, "f0_mid_ratio": f0m, "f0_end_ratio": f0e,
        "voicing": voicing,
    }


def load_align_cache(path: Path):
    cache = {}
    if path and path.exists():
        with open(path, encoding="utf-8") as f:
            for line in f:
                entry = json.loads(line)
                cache[entry["id"]] = entry["alignment"]  # None means "drop this utterance"
    return cache


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ljspeech-dir", type=Path, required=True)
    ap.add_argument("--cmudict", type=Path,
                    default=HERE.parent / "dictionary-en" / "cmudict_dump.txt")
    ap.add_argument("--output", type=Path, default=HERE / "targets.jsonl")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--align-cache", type=Path, default=HERE / "align_cache.jsonl",
                    help="Cache of the expensive word-alignment step, keyed by utterance "
                         "id -- reused across runs so a pitch/voicing-only change (e.g. "
                         "retuning extract_pitch()) doesn't need to redo the wav2vec2 "
                         "forward pass for utterances already aligned. Pass a nonexistent "
                         "path (or delete the file) to force a full realignment, e.g. "
                         "after changing normalize_words()/the dictionary/the corpus.")
    args = ap.parse_args()

    cmudict = load_cmudict(args.cmudict)
    print(f"Loaded {len(cmudict)} dictionary words")

    align_cache = load_align_cache(args.align_cache)
    print(f"Loaded {len(align_cache)} cached alignments from {args.align_cache}")

    aligner = None  # only constructed (loads the wav2vec2 model) if actually needed

    meta_path = args.ljspeech_dir / "metadata.csv"
    wavs_dir = args.ljspeech_dir / "wavs"

    n_ok, n_skip, n_aligned = 0, 0, 0
    with open(meta_path, encoding="utf-8") as f, \
         open(args.output, "w", encoding="utf-8") as out, \
         open(args.align_cache, "a", encoding="utf-8") as cache_out:
        reader = csv.reader(f, delimiter="|", quoting=csv.QUOTE_NONE)
        for i, row in enumerate(reader):
            if args.limit is not None and i >= args.limit:
                break
            if len(row) < 3:
                continue
            utt_id, _, norm_text = row[0], row[1], row[2]
            wav_path = wavs_dir / f"{utt_id}.wav"
            if not wav_path.exists():
                n_skip += 1
                continue
            try:
                if utt_id in align_cache:
                    alignment = align_cache[utt_id]
                else:
                    if aligner is None:
                        aligner = Aligner()
                        print(f"Loaded wav2vec2 aligner (sample_rate={aligner.sample_rate})")
                    alignment = align_utterance(norm_text, wav_path, cmudict, aligner)
                    align_cache[utt_id] = alignment
                    cache_out.write(json.dumps({"id": utt_id, "alignment": alignment}) + "\n")
                    cache_out.flush()
                    n_aligned += 1
                result = (build_targets_from_alignment(utt_id, alignment, wav_path)
                          if alignment is not None else None)
            except Exception as e:
                print(f"  [{utt_id}] error: {e}")
                result = None
            if result is None:
                n_skip += 1
                continue
            out.write(json.dumps(result) + "\n")
            n_ok += 1
            if n_ok % 100 == 0:
                print(f"  {n_ok} ok, {n_skip} skipped, {n_aligned} newly aligned (of {i + 1} seen)")

    print(f"Done: {n_ok} ok, {n_skip} skipped, {n_aligned} newly aligned -> {args.output}")


if __name__ == "__main__":
    main()
