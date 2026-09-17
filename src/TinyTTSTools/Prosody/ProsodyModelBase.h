/**
 * @file ProsodyModelBase.h
 * @brief Base class for phoneme-sequence prosody prediction models
 * @author Phil Schatzmann
 * @version 1.0.0
 * @date 2025-09-16
 *
 * @copyright Copyright (c) 2025 Phil Schatzmann
 */

#pragma once

#include <string>
#include <vector>

#include "../Vocoder/VocoderBase.h"

/**
 * @brief Abstract base class for models that predict per-phoneme
 * synthesis prosody (duration/pitch contour/voicing) from a phoneme
 * sequence.
 * @details Mirrors G2PModelBase's role for grapheme-to-phoneme
 * conversion: TinyTTSTools only depends on this interface (see
 * TinyTTSTools::setProsodyModel()), never on a concrete implementation
 * (e.g. ProsodyNeuralModel), so alternative or future per-language
 * implementations can be swapped in without engine changes.
 */
class ProsodyModelBase {
 public:
  virtual ~ProsodyModelBase() = default;

  /**
   * @brief Predict per-phoneme synthesis parameters for a phoneme
   * sequence.
   * @param phonemes The full phoneme sequence for one sayPhonemes() call
   * (ARPAbet symbols, plus the "SIL"/"SP" boundary tokens
   * TinyTTSTools::toPhonemes() inserts) -- the whole sequence is passed
   * at once (not one phoneme at a time) because prosody prediction
   * inherently needs neighboring-phoneme context (e.g. phrase-final
   * lengthening, upcoming stress).
   * @return One PhonemeSynthesisParams per input phoneme, same length and
   * order as `phonemes`, suitable for VocoderBase::sayPhonemesWithParams().
   */
  virtual std::vector<PhonemeSynthesisParams> predict(
      const std::vector<std::string>& phonemes) = 0;

  /// @return true if the model/weights are loaded and ready
  virtual operator bool() const { return initialized_; }

 protected:
  bool initialized_ = false;
};
