# TinyTTSTools Desktop CLI

A small command-line tool for synthesizing speech with TinyTTSTools on
desktop -- either played live through your speakers or written to a WAV
file -- without building/running a full `.ino` example. Mirrors the
sibling [TinyTTS](https://github.com/pschatzmann/TinyTTS) project's own
`desktop/` CLI, adapted to TinyTTSTools' G2P-model + Vocoder + Print
architecture.

Not part of the Arduino/ESP-IDF library surface at all -- nothing under
`src/` includes anything here, and it's only built when explicitly
requested (see below).

## Why this exists

Building and running an `.ino` example directly on desktop mostly works,
but has two rough edges this CLI avoids:
- The example's text is hard-coded in its `.ino` file -- there's no way to
  try your own text without editing and recompiling.
- The process never exits on its own (`loop()` repeats forever, matching
  real-hardware behavior), and every audio example uses `I2SStream`, so
  there's no built-in way to capture the output to a file instead of
  playing it live.

## Build

```bash
cd .. # repository root
mkdir -p build && cd build
cmake .. -DBUILD_DESKTOP_MAIN=ON
cmake --build . --target tinyttstools_desktop -j4
```

Produces `build/desktop/tinyttstools`.

## Usage

```
Usage: ./tinyttstools [options] [TEXT]

Input:
  TEXT                  Text to speak. If omitted (and --file isn't given),
                        read from stdin -- e.g. echo "hi" | ./tinyttstools
  -f, --file FILE       Read text from FILE instead.

Output:
  -o, --output FILE     Write synthesized audio to FILE as a WAV file,
                        instead of playing it.
  --stdout              Write WAV bytes to stdout instead of playing --
                        for piping, e.g. ./tinyttstools --stdout | aplay, or > out.wav
  --no-play             Skip playback (implied by -o/--stdout).

Voice:
  --language LANG       en | de | fr | es (default: en). Selects the small
                        built-in dictionary + rule-based G2P fallback for that
                        language. de/fr/es have no bundled audio recordings,
                        so --vocoder defaults to 'formant' for them unless
                        overridden.
  --vocoder NAME        formant | phoneme | diphone | psola (default: phoneme,
                        or formant when --language isn't en)
                        formant: procedural, no audio data, most robotic.
                        phoneme: pre-recorded samples (ArpabetWAVDictionary),
                        truncated (never stretched) to fit each phoneme's duration.
                        diphone: pre-recorded samples, most natural
                        (DiphoneWAVDictionary).
                        psola: same samples as 'phoneme', but re-synthesized
                        via TD-PSOLA to genuinely stretch/compress duration and
                        shift pitch (see --pitch) instead of only ever truncating.
  --pitch HZ            Override the synthesis pitch. Only audible with
                        --vocoder formant or psola.
  --speed FACTOR        Speaking-rate multiplier: 1.0 = normal (default),
                        2.0 = twice as fast, 0.5 = half speed. Slowing down
                        only genuinely stretches audio with --vocoder formant
                        or psola.
  --full-dict           Use the full compressed dictionary instead of the small
                        built-in one (see docs/TUTORIAL.md): the ~123k-word CMU
                        dictionary for English, or the OLaPh-derived dictionary
                        for --language de/fr/es.
  --neural              Add the neural GRU G2P fallback (~970KB-1.1MB weights,
                        depending on --language) for genuinely novel words
                        that the dictionary doesn't cover.
  --prosody             Predict per-phoneme pitch contour, plus duration
                        and voicing for vowels only (duration nudged
                        short/medium/long, where long is the vocoder's
                        own default, unchanged; consonants keep default
                        duration/voicing untouched), with a small trained
                        model instead of the vocoder's own flat defaults.
                        English only; works with any --vocoder. Ignored
                        together with --pitch/--speed.

  -h, --help            Show this help text.
```

## Examples

```bash
./tinyttstools "The quick brown fox"                       # play live
./tinyttstools --vocoder diphone "The quick brown fox"     # most natural voice
./tinyttstools --vocoder psola --prosody "The quick brown fox"  # natural timing/pitch
./tinyttstools -o fox.wav "The quick brown fox"            # capture to a file
echo "Hello there" | ./tinyttstools --stdout > hello.wav   # pipe-friendly
./tinyttstools --full-dict "supercalifragilisticexpialidocious"
./tinyttstools --neural "zephyrion"                        # novel word, no dictionary needed
```

## Notes

- Needs `ADD_AUDIO_TOOLS=ON` (the default) for `MiniAudioStream` playback.
- Fetches (or reuses a local sibling checkout of)
  [miniaudio](https://github.com/mackron/miniaudio) the first time it's
  configured -- see `CMakeLists.txt` for why (a single header, not vendored
  by arduino-audio-tools itself).
- `G2PDictionaryAndRulesModel`-equivalent composition (dictionary + rules,
  language-specific) is always used for text-to-phoneme conversion; add
  `--full-dict` for the larger dictionary tier and `--neural` for the
  neural fallback, both wired into this CLI.
