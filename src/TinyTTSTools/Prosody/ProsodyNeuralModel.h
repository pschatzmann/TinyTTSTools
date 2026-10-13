/**
 * @file ProsodyNeuralModel.h
 * @brief Neural (bidirectional GRU) per-phoneme prosody predictor for
 * TinyTTSTools
 * @author Phil Schatzmann
 * @version 1.0.0
 * @date 2025-09-16
 *
 * @copyright Copyright (c) 2025 Phil Schatzmann
 */

#pragma once

#include <cmath>
#include <cstdint>
#include <cstring>
#include <string>
#include <vector>

#include "ProsodyModelBase.h"
#include "../Basic/TTSLogger.h"

/**
 * @brief Predicts per-phoneme pitch contour for every phoneme, plus (for
 * vowels only) duration and voicing, from a phoneme sequence, for
 * English.
 * @details A small single-layer bidirectional-GRU sequence labeler,
 * trained offline (see setup/prosody-en/) on forced-aligned real speech,
 * predicting all five trained targets per phoneme (duration_ms,
 * f0StartRatio/MidRatio/EndRatio, voicing) but applying duration_ms and
 * voicing only to vowels -- and duration only as one of three discrete
 * speed multipliers (short/medium/long -- see
 * kShortSpeed/kMediumSpeed/kLongSpeed and predict()'s comment), not its
 * raw continuous value. Both restrictions are deliberately the most
 * conservative of several approaches tried, each walked back after a real
 * listening-test failure on consonants specifically:
 *   - duration_ms applied everywhere as an absolute override made
 *     full-sentence timing run at ~50-65% of the vocoder's own pacing --
 *     genuine training data (real fluent speech IS that much faster than
 *     FormantRules.h's hand-tuned defaults, tuned for procedural-synthesis
 *     clarity, not measured against real speech) but too disruptive a
 *     change to ship wholesale.
 *   - voicing applied to every phoneme let individual low per-instance
 *     predictions on naturally-voiced consonants (e.g. "L" in "planks"
 *     predicting voicing=0.54) blend a heavy dose of broadband noise into
 *     a liquid/nasal/etc. recording, destroying the periodic structure
 *     its identity depends on far more audibly than the same blend ratio
 *     does to a vowel -- confirmed via listening test ("planks" ->
 *     "pschanks").
 * Consonants/SP/SIL now keep the vocoder's own default duration AND
 * voicing completely untouched; only vowels vary. "Long" duration means
 * exactly the untouched default (speed 1.0), not a rescaled copy of it.
 *
 * duration and voicing both ALSO went through an earlier, separate real
 * listening-test failure before reaching their current state -- both were
 * shipped fully disabled at one point after rendering speech noticeably
 * worse (halting pacing; an utterance's last word unintelligible),
 * root-caused by auditing the training data directly, fixed in
 * build_targets.py, and the model retrained; see predict()'s own comment
 * and setup/prosody-en/README.md's "Currently shipped model" section for
 * the full diagnostic history.
 *
 * Pitch contour (applied to every phoneme, unlike duration/voicing) has
 * its own real defect, fixed differently: each phoneme's
 * f0Start/Mid/EndRatio is predicted independently (one regression-head
 * output per position, no term tying position i's f0EndRatio to position
 * i+1's f0StartRatio), which produced real audible discontinuities at
 * phoneme boundaries -- up to a 23% instantaneous jump, confirmed via
 * listening test as adjacent vowels not connecting smoothly in pitch
 * ("the vowels have different frequencies"). Unlike duration/voicing,
 * this didn't need narrowing to vowels only or any retraining -- predict()
 * runs a cheap, guaranteed-correct post-process continuity pass after the
 * raw predictions (averaging each boundary and assigning that shared
 * value to both sides), rather than relying on a training-time loss term
 * to merely encourage continuity statistically.
 *
 * Normalized to f0StartRatio/MidRatio/EndRatio multipliers so the model
 * stays voice-independent -- see setup/prosody-en/README.md. Exported the
 * same way as G2PNeuralModel: the two GRU-direction weight matrix pairs
 * (fwd_w_ih/fwd_w_hh, bwd_w_ih/bwd_w_hh -- the bulk of the model's
 * params) are INT8-quantized (symmetric, per output row); the embedding,
 * biases and regression head stay float32. Plain hand-written
 * dequantize-on-the-fly arithmetic, no TensorFlow Lite dependency --
 * same convention as G2PNeuralModel.h.
 *
 * Unlike G2PNeuralModel (forward-only encoder feeding an autoregressive
 * decoder, since letter-to-sound only needs left context), this runs the
 * GRU in BOTH directions over the whole input phoneme sequence and
 * concatenates the two hidden states at each position before the
 * regression head -- prosody needs right context too (e.g. phrase-final
 * lengthening depends on how much is left before the next pause).
 * Output is 1:1 aligned with the input (no decode loop): one
 * PhonemeSynthesisParams per input phoneme.
 *
 * Weights come from an in-memory buffer (a flash-embedded const array --
 * see Data/neural/ProsodyNeuralWeightsEN_data.h -- or one read from
 * LittleFS/SD at startup) passed to begin(); the caller keeps it alive
 * for as long as this object is used (no copy, same convention as
 * G2PNeuralModel).
 *
 * pitchHz is deliberately left at 0 (== "use the vocoder's own base
 * pitch") for every predicted PhonemeSynthesisParams: this model only
 * ever outputs f0StartRatio/MidRatio/EndRatio multipliers against
 * whatever base pitch the vocoder would otherwise use, never an absolute
 * Hz value -- trained speaker's absolute pitch level is deliberately not
 * something this model reproduces, since that would fight whatever voice
 * FormantVocoder/PSOLAVocoder is actually configured for.
 */
class ProsodyNeuralModel : public ProsodyModelBase {
 public:
  /// Parses `buf` (the binary format ProsodyNeuralWeightsEN_data.h
  /// embeds) without copying -- `buf` must outlive this object. Returns
  /// false on a malformed/truncated buffer.
  bool begin(const uint8_t* buf, size_t len) {
    size_t pos = 0;
    initialized_ = parseWeights(buf, len, pos);
    if (!initialized_) {
      TTS_LOGE("ProsodyNeuralModel: failed to parse weights buffer "
                "(%zu bytes) -- malformed or truncated", len);
    }
    return initialized_;
  }

  std::vector<PhonemeSynthesisParams> predict(
      const std::vector<std::string>& phonemes) override {
    std::vector<PhonemeSynthesisParams> out(phonemes.size());
    if (!initialized_ || phonemes.empty()) return out;

    int n = (int)phonemes.size();
    std::vector<int> idx(n);
    for (int i = 0; i < n; i++) idx[i] = phonemeIndexFor(phonemes[i]);

    // Forward pass: left-to-right, one hidden state per position.
    std::vector<std::vector<float>> fwdH(n, std::vector<float>(hidden_dim_));
    std::vector<float> h(hidden_dim_, 0.0f);
    for (int i = 0; i < n; i++) {
      gruStep(embRow(idx[i]), h, fwd_w_ih_, fwd_w_hh_, fwd_b_ih_, fwd_b_hh_);
      fwdH[i] = h;
    }

    // Backward pass: right-to-left, mirrors PyTorch training's
    // per-sequence flip-run-flip (see setup/prosody-en/model.py's
    // _flip_padded) -- equivalent to nn.GRU(bidirectional=True)'s
    // backward direction, kept as an independent weight set here.
    std::vector<std::vector<float>> bwdH(n, std::vector<float>(hidden_dim_));
    std::vector<float> hb(hidden_dim_, 0.0f);
    for (int i = n - 1; i >= 0; i--) {
      gruStep(embRow(idx[i]), hb, bwd_w_ih_, bwd_w_hh_, bwd_b_ih_, bwd_b_hh_);
      bwdH[i] = hb;
    }

    std::vector<float> combined(2 * hidden_dim_);
    for (int i = 0; i < n; i++) {
      for (int k = 0; k < hidden_dim_; k++) {
        combined[k] = fwdH[i][k];
        combined[hidden_dim_ + k] = bwdH[i][k];
      }
      float targets[kNumTargets];
      for (int t = 0; t < kNumTargets; t++) {
        float v = fc_b_[t];
        const float* row = fc_w_ + (size_t)t * (2 * hidden_dim_);
        for (int k = 0; k < 2 * hidden_dim_; k++) v += combined[k] * row[k];
        targets[t] = v;
      }

      // Phonemes outside the trained vocabulary (idx == UNK) get no
      // prediction -- leave that slot at PhonemeSynthesisParams{}'s
      // all-default values rather than an embedding-index-1 guess that
      // was never a meaningful training target.
      if (idx[i] == kUnk) continue;

      // f0 contour and voicing are applied to every recognized phoneme.
      // voicing collapsed to ~0 for the last few real phonemes of most
      // utterances in an earlier shipped version (confirmed via listening
      // test: rendered the last word of an utterance unintelligible) --
      // root cause was librosa.pyin's analysis window being too coarse
      // (losing periodicity lock on quick/quiet utterance-final syllables;
      // see build_targets.py's PITCH_FRAME_LENGTH comment). Audited both
      // the corrected training data AND this model's own predictions after
      // retraining: voiced phonemes near an utterance's end now show a
      // moderate reduction (median ~0.38) rather than a collapse (median
      // ~0.0 previously), consistent with real, mild English utterance-
      // final devoicing rather than a measurement artifact.
      //
      // Still, that per-utterance-position AUDIT was only ever an
      // aggregate/median check -- individual per-instance predictions on
      // consonants turned out too risky to apply directly: "L" in
      // "planks" predicted voicing=0.54, and PSOLAVocoder blending a
      // naturally-voiced liquid consonant's recording that heavily with
      // broadband noise destroys the periodic structure a liquid's
      // identity depends on far more audibly than the same blend ratio
      // does to a vowel (confirmed via real listening test: "planks"
      // rendered as "pschanks"). Consonants' spectral identity is
      // generally more fragile under this kind of noise injection than a
      // vowel's -- same reasoning as duration (see below) being restricted
      // to vowels after an analogous real-listening-test failure on
      // consonants. So voicing, like duration, is only applied to vowels;
      // every consonant (voiced or not) and SP/SIL keep the vocoder's own
      // default voicing (1.0) untouched.
      PhonemeSynthesisParams& p = out[i];
      p.f0StartRatio = targets[1];
      p.f0MidRatio = targets[2];
      p.f0EndRatio = targets[3];
      if (isVowel(phonemes[i])) {
        p.voicing = 1.0f / (1.0f + std::exp(-targets[4]));
      }

      // Duration is applied ONLY to vowels, as one of three discrete
      // speed multipliers rather than the model's raw continuous
      // duration_ms prediction. Two earlier, more aggressive approaches
      // (applying duration_ms to every phoneme; applying it as an
      // absolute override) both proved too disruptive in real listening
      // tests -- full-sentence timing dropped to ~50-65% of the vocoder's
      // own pacing, and even after fixing the underlying training-data
      // bugs, that turned out to be genuinely how fast the source speech
      // was, not something worth reproducing exactly. This is a
      // deliberately conservative middle ground: consonants/SP/SIL keep
      // the vocoder's own default duration untouched (kLongSpeed == 1.0
      // is exactly that default, not a rescaled copy of it), and vowels
      // get nudged into one of three lengths using speed (a *relative*
      // multiplier of whatever duration the vocoder would otherwise use,
      // see PhonemeSynthesisParams::speed -- NOT durationMs, which would
      // require knowing each vocoder's own absolute default and fight
      // this mechanism) based on where the model's own predicted
      // duration_ms falls relative to the training corpus's overall
      // vowel-duration distribution (kShortMs/kLongMs are that
      // distribution's ~33rd/~67th percentiles, audited directly from
      // setup/prosody-en/targets.jsonl -- re-derive after retraining on a
      // different/larger corpus rather than assuming they still hold).
      if (isVowel(phonemes[i])) {
        float durMs = targets[0];
        if (durMs < kShortMs) {
          p.speed = kShortSpeed;
        } else if (durMs < kLongMs) {
          p.speed = kMediumSpeed;
        } else {
          p.speed = kLongSpeed;
        }
      }
    }

    // Pitch-contour continuity pass: each phoneme's f0Start/Mid/EndRatio
    // is predicted independently (one shot from the regression head, no
    // constraint tying position i's end to position i+1's start) --
    // audited real predictions and found boundary jumps up to ~0.23 (a
    // 23% instantaneous pitch change) between adjacent phonemes,
    // confirmed via listening test as an audible pitch glitch ("the
    // vowels have different frequencies" that don't connect smoothly,
    // rather than one continuous contour). Real intonation contours are
    // continuous -- there's no physical mechanism for the voice's pitch
    // to jump discontinuously between two adjacent sounds absent an
    // actual glottal reset (a genuine pause/new phrase, which SP/SIL
    // already represent as separate tokens). Average each boundary and
    // assign the SAME value to both sides, turning the whole sequence's
    // contour into one continuous piecewise-linear curve while leaving
    // each phoneme's own interior (MidRatio) shape alone. Deliberately
    // not fixed by retraining with a continuity loss term instead: this
    // is a cheap, guaranteed-correct post-process, whereas a loss-term
    // fix only encourages continuity statistically and would still need
    // this kind of hard guarantee on top for an embedded synthesizer.
    for (int i = 0; i + 1 < n; i++) {
      // Skip a boundary touching an unrecognized phoneme -- its slot was
      // left at PhonemeSynthesisParams{}'s default (f0*Ratio == 1.0), not
      // a real prediction, so averaging into it would pull a genuine
      // neighbor's contour toward an arbitrary default instead of
      // smoothing two real predictions together.
      if (idx[i] == kUnk || idx[i + 1] == kUnk) continue;
      float avg = (out[i].f0EndRatio + out[i + 1].f0StartRatio) * 0.5f;
      out[i].f0EndRatio = avg;
      out[i + 1].f0StartRatio = avg;
    }
    return out;
  }

 protected:
  static constexpr int kNumTargets = 5;  // duration_ms, f0Start/Mid/EndRatio, voicing
  static constexpr int kUnk = 1;

  // Vowel-duration tercile boundaries (ms), audited from
  // setup/prosody-en/targets.jsonl's overall vowel duration_ms
  // distribution (~33rd/~67th percentile) -- see predict()'s comment.
  static constexpr float kShortMs = 53.0f;
  static constexpr float kLongMs = 85.0f;
  // kLongSpeed == 1.0 deliberately: "long" means the vocoder's own
  // default duration, unscaled, not a value copied from training data.
  static constexpr float kShortSpeed = 2.0f;    // half the default duration
  static constexpr float kMediumSpeed = 1.3333f;  // 3/4 of the default duration
  static constexpr float kLongSpeed = 1.0f;       // the default duration, unchanged

  /// Whether `sym` is a vowel (any stress-digit variant) -- ARPAbet
  /// vowels only, matching vocab.py's PHONEME_TABLE entries.
  static bool isVowel(const std::string& sym) {
    static const char* kVowelBases[] = {
        "AA", "AE", "AH", "AO", "AW", "AY", "EH", "ER",
        "EY", "IH", "IY", "OW", "OY", "UH", "UW",
    };
    std::string base = sym;
    if (!base.empty() && base.back() >= '0' && base.back() <= '2') {
      base.pop_back();
    }
    for (const char* v : kVowelBases) {
      if (base == v) return true;
    }
    return false;
  }

  /// One [rows, hidden_dim_] weight matrix, symmetric per-row INT8 --
  /// same layout/dequantization as G2PNeuralModel.h's QuantizedWeight.
  struct QuantizedWeight {
    const int8_t* data = nullptr;
    const float* row_scale = nullptr;
    int rows = 0;
  };

  bool parseWeights(const uint8_t* buf, size_t len, size_t& pos) {
    if (!readHeader(buf, len, pos)) return false;

    emb_ = readFloats(buf, len, pos, (size_t)num_phonemes_ * hidden_dim_);
    if (!emb_) return false;

    if (!readQuantized(buf, len, pos, &fwd_w_ih_)) return false;
    if (!readQuantized(buf, len, pos, &fwd_w_hh_)) return false;
    if (!readQuantized(buf, len, pos, &bwd_w_ih_)) return false;
    if (!readQuantized(buf, len, pos, &bwd_w_hh_)) return false;

    fwd_b_ih_ = readFloats(buf, len, pos, 3 * (size_t)hidden_dim_);
    fwd_b_hh_ = readFloats(buf, len, pos, 3 * (size_t)hidden_dim_);
    bwd_b_ih_ = readFloats(buf, len, pos, 3 * (size_t)hidden_dim_);
    bwd_b_hh_ = readFloats(buf, len, pos, 3 * (size_t)hidden_dim_);
    fc_w_ = readFloats(buf, len, pos, (size_t)kNumTargets * 2 * hidden_dim_);
    fc_b_ = readFloats(buf, len, pos, (size_t)kNumTargets);
    return fwd_b_ih_ && fwd_b_hh_ && bwd_b_ih_ && bwd_b_hh_ && fc_w_ && fc_b_;
  }

  bool readHeader(const uint8_t* buf, size_t len, size_t& pos) {
    if (pos + 12 > len) return false;
    int32_t hidden_dim, num_phonemes, num_targets;
    std::memcpy(&hidden_dim, buf + pos, 4);
    std::memcpy(&num_phonemes, buf + pos + 4, 4);
    std::memcpy(&num_targets, buf + pos + 8, 4);
    pos += 12;
    if (hidden_dim <= 0 || num_phonemes <= 0 || num_targets != kNumTargets) return false;
    hidden_dim_ = hidden_dim;
    num_phonemes_ = num_phonemes;
    return true;
  }

  static const float* readFloats(const uint8_t* buf, size_t len, size_t& pos, size_t count) {
    size_t bytes = count * sizeof(float);
    if (pos + bytes > len) return nullptr;
    const float* p = reinterpret_cast<const float*>(buf + pos);
    pos += bytes;
    return p;
  }

  bool readQuantized(const uint8_t* buf, size_t len, size_t& pos, QuantizedWeight* w) const {
    int rows = 3 * hidden_dim_;
    size_t data_bytes = (size_t)rows * hidden_dim_;
    if (pos + data_bytes > len) return false;
    w->data = reinterpret_cast<const int8_t*>(buf + pos);
    pos += data_bytes;
    w->row_scale = readFloats(buf, len, pos, (size_t)rows);
    w->rows = rows;
    return w->row_scale != nullptr;
  }

  const float* embRow(int idx) const { return emb_ + (size_t)idx * hidden_dim_; }

  // in-place GRU cell: h is both the input hidden state and the output.
  // Identical arithmetic to G2PNeuralModel.h's gruStep() (same dequantize-
  // once-at-the-end technique, same PyTorch [reset,update,new] gate order).
  void gruStep(const float* x, std::vector<float>& h, const QuantizedWeight& w_ih,
               const QuantizedWeight& w_hh, const float* b_ih, const float* b_hh) const {
    int hidden = hidden_dim_;
    std::vector<float> rzn_ih(3 * hidden), rzn_hh(3 * hidden);
    for (int i = 0; i < 3 * hidden; i++) {
      const int8_t* row = w_ih.data + (size_t)i * hidden;
      float dot = 0.0f;
      for (int j = 0; j < hidden; j++) dot += x[j] * (float)row[j];
      rzn_ih[i] = b_ih[i] + dot * w_ih.row_scale[i];
    }
    for (int i = 0; i < 3 * hidden; i++) {
      const int8_t* row = w_hh.data + (size_t)i * hidden;
      float dot = 0.0f;
      for (int j = 0; j < hidden; j++) dot += h[j] * (float)row[j];
      rzn_hh[i] = b_hh[i] + dot * w_hh.row_scale[i];
    }
    for (int i = 0; i < hidden; i++) {
      float r = 1.0f / (1.0f + std::exp(-(rzn_ih[i] + rzn_hh[i])));
      float z = 1.0f / (1.0f + std::exp(-(rzn_ih[hidden + i] + rzn_hh[hidden + i])));
      float n = std::tanh(rzn_ih[2 * hidden + i] + r * rzn_hh[2 * hidden + i]);
      h[i] = (1 - z) * n + z * h[i];
    }
  }

  /// Maps a phoneme token to its embedding index -- MUST match
  /// setup/prosody-en/vocab.py's PHONEME_TABLE index-for-index. Falls
  /// back to kUnk for anything the trained model never saw.
  static int phonemeIndexFor(const std::string& sym) {
    static constexpr const char* kTable[73] = {
        nullptr, nullptr, "SIL", "SP",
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
    };
    for (int i = 0; i < 73; i++) {
      if (kTable[i] && sym == kTable[i]) return i;
    }
    return kUnk;
  }

  const float* emb_ = nullptr;
  QuantizedWeight fwd_w_ih_, fwd_w_hh_, bwd_w_ih_, bwd_w_hh_;
  const float* fwd_b_ih_ = nullptr;
  const float* fwd_b_hh_ = nullptr;
  const float* bwd_b_ih_ = nullptr;
  const float* bwd_b_hh_ = nullptr;
  const float* fc_w_ = nullptr;
  const float* fc_b_ = nullptr;
  int hidden_dim_ = 0;
  int num_phonemes_ = 0;
};
