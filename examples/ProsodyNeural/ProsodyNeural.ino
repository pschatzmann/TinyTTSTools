/*
 * Prosody Neural Example
 *
 * Demonstrates ProsodyNeuralModel: a small bidirectional-GRU model,
 * trained offline on forced-aligned real speech (see setup/prosody-en/),
 * that predicts per-phoneme PITCH CONTOUR (f0StartRatio/MidRatio/EndRatio)
 * for every phoneme, plus DURATION and VOICING for vowels only --
 * duration nudged into one of three fixed lengths (short/medium/long,
 * where long is exactly the vocoder's own default, unscaled) rather than
 * applied as the model's raw continuous prediction. Consonants keep the
 * vocoder's own default duration/voicing untouched -- applying either to
 * consonants distorted them badly enough in real listening tests
 * ("planks" rendered as "pschanks") to be worth avoiding entirely; see
 * setup/prosody-en/README.md's "Currently shipped model" section for the
 * specifics. Without it, every phoneme synthesizes with the vocoder's own
 * flat defaults (PhonemeSynthesisParams{}); with it,
 * TinyTTSTools::sayPhonemes() predicts real per-phoneme pitch contour,
 * and (for vowels) duration/voicing, first and routes through
 * sayPhonemesWithParams().
 *
 * Wired here into BOTH FormantVocoder and PSOLAVocoder -- the model only
 * ever fills PhonemeSynthesisParams, so it works identically with either
 * vocoder; formants themselves are untouched (still FormantRules.h for
 * FormantVocoder, still the recordings for PSOLAVocoder).
 */
#include "AudioTools.h"
#include "TinyTTSTools.h"
#include "TinyTTSTools/Basic/TTSExampleUtils.h"
#include "TinyTTSTools/SoundDictionary/ArpabetWAVDictionary.h"
#include "TinyTTSTools/Vocoder/PSOLAVocoder.h"
#include "TinyTTSTools/Prosody/ProsodyNeuralModel.h"
#include "TinyTTSTools/Data/neural/ProsodyNeuralWeightsEN_data.h"

G2PDictionaryAndRulesModel g2pFormant;
G2PDictionaryAndRulesModel g2pPsola;
FormantVocoder formantSynth(8000);
PSOLAVocoder psolaSynth(ArpabetWAVDictionary);
I2SStream out;  // AudioTools: output via i2s
//CsvOutput<int16_t> out;  // Test with CSV to see waveforms

TinyTTSTools ttsFormant(g2pFormant, formantSynth, out);
TinyTTSTools ttsPsola(g2pPsola, psolaSynth, out);

ProsodyNeuralModel prosody;

const char* text =
    "The quick brown fox jumps over the lazy dog, then quietly whispers: 'Really?'";

void setup() {
  TTSExample::waitForSerial();
  TTSExample::beginI2S(out, ttsFormant.getConfig());

  if (!ttsFormant.begin() || !ttsPsola.begin()) {
    Serial.println("Failed to initialize TTS!");
    return;
  }

  Serial.println("Loading prosody neural weights...");
  if (!prosody.begin(PROSODY_NEURAL_MODEL_WEIGHTS_EN, PROSODY_NEURAL_MODEL_WEIGHTS_EN_LEN)) {
    Serial.println("Failed to load prosody weights! Speaking with flat default prosody only.");
  } else {
    Serial.println("Loaded.");
  }

  Serial.println("Prosody Neural Example");
  Serial.println("=======================");
  Serial.println();
}

void loop() {
  Serial.println("FormantVocoder, flat/default prosody:");
  ttsFormant.setProsodyModel(nullptr);
  ttsFormant.say(text);
  delay(3000);

  Serial.println("FormantVocoder, predicted prosody (pitch always, vowel duration+voicing):");
  ttsFormant.setProsodyModel(&prosody);
  ttsFormant.say(text);
  delay(3000);

  Serial.println("PSOLAVocoder, flat/default prosody:");
  ttsPsola.setProsodyModel(nullptr);
  ttsPsola.say(text);
  delay(3000);

  Serial.println("PSOLAVocoder, predicted prosody (pitch always, vowel duration+voicing):");
  ttsPsola.setProsodyModel(&prosody);
  ttsPsola.say(text);
  delay(5000);
}
