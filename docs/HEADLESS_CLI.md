# Whispered headless CLI

Run from the Whispered source directory with Python 3.11 and the dependencies
for the selected engine. The CLI runs without PyQt6 or a display. FFmpeg is
needed for inputs other than 16 kHz mono PCM WAV.

```sh
python -m whispered_cli models
python -m whispered_cli doctor
python -m whispered_cli transcribe recording.wav --engine auto --language auto --download
python -m whispered_cli transcribe recording.wav --engine whisper --model tiny --language auto --quiet
python -m whispered_cli transcribe recording.mp4 --engine gigaam-v4 --language ru --diarize --speakers 2 --out transcript.json
python -m whispered_cli transcribe recording.wav --engine cohere-t2 --language es --download
python -m whispered_cli transcribe recording.wav --format srt --out recording.srt
python -m whispered_cli clean transcript.json --llm-steps summary --out processed.json
python -m whispered_cli transcribe recording.wav --llm-steps clean,summary
```

Run each subcommand with `--help` for its options. The CLI reads the existing
configuration for engine, Whisper model, language, performance and LM Studio.
`--model` also selects the local Whisper fallback for GigaAM. Use
`--download` to fetch missing models for the requested engine and diarization
from the existing verified model manifest. GigaAM can use an already installed
Whisper model as a fallback. `--speakers` enables diarization and specifies an
exact speaker count. With `--diarize` alone, the configured count is used,
which defaults to automatic detection.

`--engine auto` (the default for new and pre-0.17 configurations) uses GigaAM
v4 for Russian speech and Whisper for everything else. With `--language auto`
the Whisper model detects the language first; only a confident `ru`
(probability ≥ 0.65) switches to GigaAM. Translation always stays on Whisper.
If GigaAM v4 is not downloaded, Russian goes to Whisper with a progress note;
add `--download` to fetch GigaAM v4 (~950 MB) as well.

Cohere Transcribe 2 runs on Apple Silicon macOS. Set the variant and mode in
Settings or through `cohere_variant` and `cohere_transcript_mode` in the existing
configuration. The defaults are `cohere-t2-nano` and `clean`. With
`--language auto`, the model named by `--model` detects the language and
transcribes recordings outside Cohere's supported languages, including Russian.

Output goes to stdout or `--out`. Progress and diagnostics use stderr.
`--quiet` suppresses progress. The default JSON envelope uses
`"schema": "whispered.cli/1"` and carries the absolute input path, duration
and segment timestamps in seconds, language, actual engine and model,
transcript text, optional speaker labels, step results, timings in seconds,
and the application version.

`clean` accepts UTF-8 text, CLI JSON, or a Whispered transcript JSON export.
The supported LLM steps are `clean`, `summary`, `article`, `insights`,
`youtube_package`, and `book`. They use the loaded model at
`Config.lm_studio_url` and return their results under `steps` in JSON.
`youtube_package` generates metadata locally. LLM processing uses temporary
artifacts and leaves the app's history and configuration alone. The cover
step requires the desktop renderer.

| Exit | Meaning |
| --- | --- |
| 0 | Success |
| 2 | Invalid arguments or unrecognized transcript input |
| 3 | Required model missing or invalid |
| 4 | Transcription, dependency or I/O failure |
| 5 | LM Studio or an LLM step failed. The JSON still contains the transcript and `llm_error` when processing steps. |
| 130 / 143 | Cancelled by SIGINT / SIGTERM |
