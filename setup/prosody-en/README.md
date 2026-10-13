# Neural Prosody Training Pipeline

Trains the bidirectional-GRU prosody model
(`src/TinyTTSTools/Prosody/ProsodyNeuralModel.h`) that predicts
per-phoneme `PhonemeSynthesisParams` (duration, pitch contour, voicing)
from a phoneme sequence, and exports it to the binary format that file
loads. Unlike `../neural-en/`'s G2P model (grapheme -> phoneme), this
predicts continuous prosody targets (regression, not classification) for
a phoneme sequence that's already known -- see
`src/TinyTTSTools/Prosody/ProsodyNeuralModel.h`'s class doc for the full
architecture rationale (why bidirectional, why ratios not absolute Hz).

## Requirements

```bash
pip install torch torchaudio librosa numpy soundfile
```

CPU-only is fine. `build_targets.py` additionally downloads a pretrained
wav2vec2 checkpoint (~360MB, MIT-licensed, LibriSpeech-trained) the first
time it runs, via `torchaudio.pipelines.WAV2VEC2_ASR_BASE_960H`.

**Licensing note**: alignment deliberately uses that MIT/LibriSpeech
model at the WORD level, not `torchaudio.pipelines.MMS_FA` (which does
real phoneme-level alignment but is CC-BY-NC-4.0-licensed) -- see
`build_targets.py`'s module docstring. This keeps the whole pipeline on a
clean, permissively-licensed chain, at the cost of phoneme-level timing
within a word being a proportional-split approximation
(`duration_priors.py`) rather than directly measured; word-level timing
and all inter-word pause/phrasing timing IS directly measured.

## Pipeline

```bash
# 1. Download LJSpeech (public domain, ~2.6GB) and point --ljspeech-dir
#    at the extracted LJSpeech-1.1/ directory.
curl -O https://data.keithito.com/data/speech/LJSpeech-1.1.tar.bz2
tar xjf LJSpeech-1.1.tar.bz2

# 2. Force-align (word-level) + phonemize (CMU dict) + pitch-track each
#    utterance, writing targets.jsonl. Slowest step (one wav2vec2 forward
#    pass + one librosa.pyin pass per utterance) -- use --limit for a
#    quick pipeline sanity check before committing to the full corpus.
python3 build_targets.py --ljspeech-dir /path/to/LJSpeech-1.1 [--limit 2000]

# 3. Build train/val splits.
python3 prepare_data.py

# 4. Train (saves the best checkpoint by validation loss to
#    prosody_model.pt as training progresses).
python3 train_prosody_model.py

# 5. Validate the exported (quantized) model against the checkpoint
#    BEFORE touching any C++ -- catches quantization/export bugs early.
python3 export_prosody_model.py
python3 validate_export.py

# 6. If validate_export.py's numbers look right, the header is already
#    written (export_prosody_model.py's default --output-header points
#    straight at Data/neural/ProsodyNeuralWeightsEN_data.h; it also
#    copies the same binary to data/neural/prosody_model_en.bin). Rebuild
#    and run examples/ProsodyNeural to confirm the real C++ inference
#    agrees and sounds right (verify by ear, not just by numbers).
```

## Files

- `vocab.py` -- the 73-symbol phoneme vocabulary (69 ARPAbet phonemes +
  pad/unk/SIL/SP), index-for-index identical to `ProsodyNeuralModel.h`'s
  `phonemeIndexFor()`/`kTable`. An independent vocabulary from
  `../neural-en/vocab.py`'s G2P table (different model), though it reuses
  the same 69 ARPAbet symbols for easy comparison. SIL/SP are included
  because `TinyTTSTools::toPhonemes()` inserts them into the real phoneme
  stream this model sees at inference time.
- `duration_priors.py` -- per-(stress-stripped)-phoneme relative duration
  weights, reused directly from `FormantRules.h`'s own hand-tuned
  defaults, used only to split a force-aligned word's MEASURED total
  duration across its phonemes (see build_targets.py).
- `build_targets.py` -- the data pipeline: word-level forced alignment
  (wav2vec2 CTC), phonemization (CMU dict), duration splitting, F0
  extraction/normalization (librosa.pyin) and voicing-fraction
  computation, per utterance. Writes `targets.jsonl`.
- `prepare_data.py` -- turns `targets.jsonl` into `train.tsv`/`val.tsv`
  (phoneme-index:target tuples per utterance).
- `model.py` -- the `ProsodyModel` architecture: single-layer
  bidirectional `nn.GRU` (as two explicit forward/backward `nn.GRU`
  modules, hidden_dim=128 by default) + a linear regression head over the
  concatenated final hidden states per timestep, matching
  `ProsodyNeuralModel.h`'s `gruStep()` gate order and two-pass structure
  exactly.
- `train_prosody_model.py` -- the training loop (smooth-L1 for
  duration/F0-ratio targets, BCE-with-logits for voicing, gradient
  clipping); reports validation loss every epoch and keeps the best
  checkpoint.
- `export_prosody_model.py` -- quantizes the four GRU weight matrices to
  INT8 (symmetric, per output row -- same scheme as `../neural-en/`'s
  export script), un-scales the duration output back to real
  milliseconds, writes the raw binary (`prosody_model.bin`), the C++
  header, and a copy to `data/neural/prosody_model_en.bin`.
- `validate_export.py` -- a NumPy reimplementation of
  `ProsodyNeuralModel.h`'s exact inference arithmetic (dequantize-on-the-
  fly bidirectional GRU), so the export can be checked against the
  training checkpoint without compiling any C++.

## Currently shipped model

Trained on 2,107 forced-aligned utterances (a subsample of LJSpeech's full
13.1k -- alignment is the slow step, ~2.5s/utterance serially, so the full
corpus was impractical for a single session; see `build_targets.py
--limit`). `hidden_dim=128`, best validation loss 0.422 (smooth-L1 + BCE,
mixed-unit across duration_ms/f0-ratios/voicing -- not directly comparable
across runs unless the loss weighting is unchanged). Exported weights:
251,424 bytes.

**`ProsodyNeuralModel::predict()` applies the pitch-contour predictions
(`f0StartRatio`/`MidRatio`/`EndRatio`) to every phoneme, and duration +
voicing to VOWELS ONLY** (duration as one of three discrete speed
multipliers, not the model's raw continuous prediction -- see
`ProsodyNeuralModel.h`). Getting here took two separate rounds of
listening-test failures, each root-caused by auditing data or predictions
directly rather than guessing:

**Round 1 -- data-level bugs** (both fixed in `build_targets.py`, covered
in detail below):

- **Duration (all phonemes ran too short; SP/SIL timing was audibly
  wrong/halting)**: two compounding bugs, both fixed in
  `build_targets_from_alignment()`. (1) Word-level CTC forced alignment
  allocates some frames to the "|" word-boundary token almost
  unconditionally, inflating even fluent same-clause word-to-word gaps to
  ~100ms+ on average (audited: mid-utterance SP median 100ms, mean 132ms
  -- not a real acoustic pause) -- `SP_BIAS_MS` subtracts a rough
  per-boundary correction (mid-utterance SP median is now ~10-30ms).
  (2) A logic bug made the trailing SIL always exactly `MIN_SIL_MS`
  regardless of the recording's real trailing silence, which also
  silently inflated the SP immediately before it (a subtler variant of
  the same bug reappeared once, mid-fix, applying `SP_BIAS_MS` to the
  last word's own gap-to-end-of-recording, which isn't CTC "|" noise at
  all -- watch for this class of bug if touching this code again). SIL
  now shows real, varying durations (audited: mean ~155-179ms, not a
  constant). Both fixes are reflected in the current training data.
- **Voicing (collapsed to ~0 for the last few real phonemes of most
  utterances, including phonemes that are inherently voiced -- e.g. a
  stressed vowel -- not just plausibly-devoiced ones)**: root cause was
  `librosa.pyin`'s window size being too coarse, in two compounding ways
  -- losing periodicity lock on quick/quiet utterance-final syllables,
  AND letting neighboring voiced material "bleed" into short consonants'
  analysis windows (this second symptom showed up as *unvoiced*
  consonants scoring artificially *high* mid-utterance, the mirror image
  of the first symptom -- both are the same underlying
  too-little-temporal-resolution problem). Audited a `frame_length` sweep
  by comparing measured voicing against each phoneme's OWN inherent
  voiced/unvoiced class (`FormantRules.h`'s `PF_VOICED` flag) at both
  positions, not just one anecdote:

  | frame_length | VOICED phones, last-3-of-utterance | UNVOICED phones, mid-utterance |
  |---|---|---|
  | 2048 (librosa default) | median 0.000 | median 1.000 (!) |
  | 1024 | median 0.429 | median 0.500 |
  | 512 (chosen) | median 0.700 | median 0.250 |
  | 256 | median 0.647 | median 0.133 |

  512 was chosen as a reasonable balance before hitting librosa's own
  `frame_length`-vs-`fmin` validity floor. After retraining, audited the
  MODEL'S OWN predictions the same way (not just the training data) on
  held-out validation utterances: voiced phones near an utterance's end
  now predict a moderate reduction (median ~0.38) rather than a collapse
  (median ~0.0 previously) -- consistent with real, mild English
  utterance-final devoicing rather than a measurement artifact, while
  mid-utterance voiced phones (median ~0.90) and voiceless consonants
  stay correctly distinguished. Confirmed via a real listening-test
  re-check on the specific case that failed before (a name as the last
  word of an utterance).

**Round 2 -- applying the (now-correct) predictions turned out to still
be too disruptive when applied everywhere**, discovered by two more real
listening-test failures after Round 1's fixes shipped:

- **Duration, applied to every phoneme as the model's raw `duration_ms`
  prediction**: genuine data (audited at the whole-word level, unaffected
  by intra-word splitting: real fluent speech measures ~53% of
  `FormantRules.h`'s hand-tuned per-phoneme durations, consistently
  across every phoneme class -- those defaults were tuned for
  procedural-synthesis clarity, not measured against real speech) but too
  disruptive to ship as-is: full-sentence timing dropped to ~50-65% of
  the vocoder's own pacing.
- **Voicing, applied to every phoneme**: "My name is Phil" -> "Schil"
  first (traced to a SEPARATE, real bug: `PSOLAVocoder` applied the
  voicing blend to naturally-UNVOICED phonemes too, against
  `PhonemeSynthesisParams::voicing`'s own documented contract -- fixed in
  `PSOLAVocoder.h`, see its `isNaturallyVoiced()`). Then "planks" ->
  "pschanks" even after that fix: individual per-instance predictions on
  naturally-VOICED consonants (e.g. "L" in "planks" predicting
  voicing=0.54) still blend enough broadband noise into a liquid/nasal
  recording to distort its identity -- consonants' spectral character
  proved more fragile under this kind of alteration than a vowel's, even
  though the aggregate/median audit in Round 1 looked fine.

Both were narrowed to vowels only in response (`isVowel()` in
`ProsodyNeuralModel.h`): consonants and SP/SIL now keep the vocoder's own
default duration AND voicing completely untouched, matching the fix
already applied to duration. No further data/training changes were needed
for Round 2 -- both fixes are pure C++-side scope restrictions in
`predict()`.

**Round 3 -- pitch contour had a different kind of bug, caught before any
listening-test report this time**: each phoneme's `f0Start/Mid/EndRatio`
is predicted independently (the regression head has no term tying
position i's `f0EndRatio` to position i+1's `f0StartRatio`), and auditing
real predictions found boundary jumps up to 0.23 -- a 23% instantaneous
pitch change between adjacent phonemes. Reported as "the vowels have
different frequencies" (they don't connect smoothly into one continuous
contour). Unlike Rounds 1-2, this didn't need retraining or narrowing
scope: `predict()` now runs a continuity pass after the raw predictions
(average each boundary, assign that shared value to both sides), which
is a cheap, guaranteed-correct fix rather than something a training-time
loss term would only encourage statistically. Boundaries touching an
unrecognized phoneme (left at the struct's default `1.0`, not a real
prediction) are skipped, so a vocabulary gap doesn't contaminate a real
neighbor's contour.

`build_targets.py` also now caches the expensive alignment step
(`--align-cache`, `align_utterance()`/`build_targets_from_alignment()`
are separate functions) -- retraining after a pitch/voicing-only change
like the `PITCH_FRAME_LENGTH` fix above reuses the existing
`align_cache.jsonl` instead of re-running wav2vec2 alignment on every
utterance again, so it's much faster than a full realignment for the same
utterance count. Delete or repoint `--align-cache` if you change
`normalize_words()`, the dictionary, or the corpus itself (those
invalidate cached alignments).

**Next step if picking this back up**: consider whether the vowel-only
restriction on duration/voicing can be loosened for SOME consonant
classes (e.g. nasals/liquids specifically, which showed the worst
individual-prediction failures, vs. obstruents that might tolerate it
better) rather than all-or-nothing -- would need the same kind of
per-instance listening verification Round 2 relied on, not just aggregate
training-data stats (which looked fine even where the shipped predictions
didn't).

## Retraining or improving

- **More/better data**: rerun `build_targets.py` without `--limit` (the
  full ~13.1k-utterance LJSpeech corpus), or point it at a different
  corpus with the same `metadata.csv`-style transcript format.
- **Different capacity**: `--hidden-dim` on `train_prosody_model.py` (and
  matching `export_prosody_model.py`, which reads `hidden_dim` from the
  checkpoint automatically -- no manual edit needed there).
- **Another language**: nothing here is English-specific except
  `vocab.py`'s ARPAbet table and `build_targets.py`'s CMU dictionary
  lookup -- swap in that language's phoneme table and dictionary/G2P
  model the same way `../neural-{de,fr,es}/` do for G2P, plus a
  forced-alignment-capable corpus in that language.
