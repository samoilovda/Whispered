# LLM package: format (v1)

A recording of a meeting or a stream, transcribed for language models and
pipelines (Claude, Codex, Creatio, Clarus, the YouTube upload) rather than
for a human reader. One command:

```bash
.venv/bin/python tools/llm_package.py "~/Documents/Zoom/2026-11-27 13.14.07 Den's Personal Meeting Room" --speaker ТонкиеМа=Роман
```

Input: a Zoom recording folder (or any file inside it), or a single media
file. Output: `<recording>/llm_package/` (`--out` to change; for a single
file `<name>.llm_package/` next to it).

```
llm_package/
├── transcript.md      read this first
├── transcript.json    segments, words with timings, confidence
├── meta.json          source, engine, parameters, filters, timings
├── speakers.json      speaker renames; edit and re-run to apply
└── frames/            screen frames, 0007_12-05.jpg = frame 7 at 12:05
```

Readers must check `schema` in both JSON files and refuse a major version
they do not know. Fields may be added within a version; none are removed or
renamed.

## How it is made

1. Zoom with "Record a separate audio file for each participant" puts one
   track per participant in `Audio Record/` (`audio<Name><index><magic>.m4a`,
   all tracks share t=0). Each track is transcribed on its own, so the speaker
   of a phrase is the owner of the track: no diarization, no mistakes in
   attribution. A single file is one track (`--diarize` labels speakers with
   the sherpa-onnx diarizer).
2. Silero VAD (local ONNX, `core/onnx_speech.py`) finds speech; padded windows
   keep pauses under 1.5 s inside (`domain/speech_windows.py`). Long silences
   are never sent to the recognizer: whisper invents text there.
3. Engine: `--engine whisper` (default, `large-v3-turbo`, see the engine
   comparison) gets the windows joined with 1 s gaps, `no_context` on (as
   `--max-context 0`), and a prompt naming the project terms; `--engine
   gigaam` (GigaAM v3 e2e-rnnt via `onnx-asr`) gets each window separately and
   returns real word timings and confidences.
4. Hallucination filter (`domain/hallucination.py`): subtitle credit lines
   ("Корректор А.Семкин", "Субтитры сделал…"), text on VAD silence, a phrase
   looped 3+ times, a segment repeated across segments. What it removed is in
   `meta.json → filters`.
5. Echo of one participant on another's track is removed when the text matches
   and the other track is louder (`core/multitrack_bleed.py`).
6. Screen frames: a thumbnail every 2 s; a frame is kept when it differs from
   the last kept one by 2 % or more (accumulated, so slow scrolling counts),
   at most one per 12 s and 200 in total (`core/scene_frames.py`).

## transcript.md

```markdown
# 2026-11-27 13.14.07 Den's Personal Meeting Room

- Источник: Zoom, раздельные дорожки участников (2)
- Длительность: 25:12
- Участники: Den, Роман
- Распознавание: whisper.cpp large-v3-turbo, VAD silero, фильтр галлюцинаций
- Пометки: `[? … ?]` — распознано неуверенно, сверяйте по аудио; `![Экран мм:сс](frames/…)` — кадр экрана с этого момента
- Подробно: `transcript.json` (слова с таймкодами и уверенностью), `meta.json`

[00:02] Den: Так, мы обратную связь с тобой записываем по лендингу…

![Экран 10:36](frames/0031_10-36.jpg)

[10:40] Роман: Сверху первая часть, первый блок, первый экран…
```

- One paragraph per speaker turn: `[мм:сс] Имя: текст` (`[ч:мм:сс]` when the
  recording is an hour or longer), a blank line between paragraphs. A new
  paragraph also starts after a pause of 2 s or ~40 s of speech
  (`domain/paragraphs.py`).
- `[? … ?]` marks unsure text: with GigaAM, words with confidence < 0.5; with
  whisper, whole segments with confidence < 0.70 (whisper gives no per-word
  confidence in this flow).
- A frame line comes before the paragraph during which the frame appeared.
- Parse a line with `^\[(\d+:)?\d\d:\d\d\] ([^:]+): (.*)$`.

## transcript.json

```json
{
  "schema": "whispered.llm_package.transcript/1",
  "title": "…",
  "language": "ru",
  "duration": 1511.808,
  "speakers": [
    {"id": "track_1", "name": "Den", "zoom_name": "Den", "source_file": "audioDen21965228236.m4a"},
    {"id": "track_2", "name": "Роман", "zoom_name": "ТонкиеМа", "source_file": "audioТонкиеМа11965228236.m4a"}
  ],
  "segments": [
    {
      "id": 1, "start": 2.2, "end": 9.8,
      "speaker": "track_1", "speaker_name": "Den",
      "text": "Так, мы обратную связь…",
      "confidence": 0.91,
      "unsure": false,
      "word_timing": "interpolated",
      "words": [{"text": "Так,", "start": 2.2, "end": 2.5, "confidence": 0.91}]
    }
  ],
  "frames": [{"time": 636.0, "file": "frames/0031_10-36.jpg"}]
}
```

- Times are seconds from the start of the recording (the Zoom mix and video
  share it), three decimals.
- `segments` are sorted by `start`. Segments of different speakers may
  overlap: that is real simultaneous speech, kept as is.
- `speaker` is stable (`track_N` in the order of `Audio Record/` file names);
  `speaker_name` is the display name after renames.
- `confidence` is 0..1 or `null`. With whisper it is the segment's token
  probability mean; with GigaAM, the geometric mean of its words'.
- `word_timing`: `"model"` — word times from the engine (GigaAM);
  `"interpolated"` — spread over the segment by word length (whisper: its
  word timestamps glue Cyrillic words, so they stay off). Do not cut video on
  interpolated times; use them to find the place.
- `unsure` — the segment, or with model word timing any of its words, is below
  the threshold.

## meta.json

```json
{
  "schema": "whispered.llm_package.meta/1",
  "created_at": "2026-11-27T12:40:00+00:00",
  "title": "…",
  "source": {
    "kind": "zoom_multitrack",
    "root": "/Users/…/2026-11-27 13.14.07 Den's Personal Meeting Room",
    "mixed_audio": "audio1965228236.m4a",
    "video": "video1965228236.mp4",
    "tracks": [{"speaker": "track_1", "name": "Den", "zoom_name": "Den", "file": "…",
                "duration": 1511.808, "speech_seconds": 405.0, "windows": 52,
                "segments": 99, "asr_seconds": 21.8}]
  },
  "duration": 1511.808,
  "language": "ru",
  "engine": {"name": "whisper", "model": "large-v3-turbo", "params": {"vad": {"backend": "silero", "…": "…"}}},
  "filters": {"dropped_credit_lines": 0, "dropped_on_silence": 0, "dropped_repeated_segments": 0,
              "collapsed_loops": 0, "examples": [], "bleed_suppressed_seconds": 0.0},
  "frames": {"count": 73, "seconds": 16.0, "error": null},
  "timings": {"pipeline_seconds": 70.0},
  "generator": {"app": "Whispered", "tool": "tools/llm_package.py", "commit": "a60635a"},
  "files": {"transcript_md": "transcript.md", "transcript_json": "transcript.json",
            "frames": ["frames/0001_00-00.jpg"], "speakers": "speakers.json"}
}
```

`source.kind` is `zoom_multitrack` or `single_file`. `root` is an absolute
local path: do not publish `meta.json` as is.

## speakers.json

`{"Den": "Денис", "ТонкиеМа": "Роман"}` — Zoom name (or `track_N` for a
single file) to display name. Written after every run with the names in use;
edit it and run again, or pass `--speaker ТонкиеМа=Роман`.

## For Creatio and Clarus

- Speaker attribution in a Zoom package is exact: take `speaker` from
  `transcript.json` instead of diarizing again. Map a speaker to the video
  layout by `zoom_name`.
- Subtitles and reels need word times: run with `--engine gigaam`
  (`word_timing: "model"`), or keep re-aligning in Creatio when the package
  says `interpolated`.
- Read `meta.json → engine` before comparing two packages: different engines
  differ in punctuation, fillers ("э-э" — GigaAM keeps them) and numbers.
- Text in `[? … ?]` and segments with `unsure: true` are the ones to check by
  ear before quoting a person.

## Requirements

- ffmpeg; Silero VAD `silero_vad.onnx` (models folder, `Config.silero_vad_onnx_path`
  or the Hugging Face cache, repo `istupakov/silero-vad-onnx`); without it an
  energy VAD is used and `meta.json` says `"backend": "energy"`.
- `--engine gigaam`: `pip install 'onnx-asr>=0.12'` and the
  `istupakov/gigaam-v3-onnx` model in the Hugging Face cache or
  `<models>/gigaam-v3-onnx/`. Nothing is downloaded by the tool.
