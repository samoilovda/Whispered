# Whispered: сейчас
Обновлено 12.12.2026 (автовыбор GigaAM v4 для русского). Правило: при старте прочти, при уходе обнови — замени устаревшее, не дописывай хвостом.

<!-- board -->
Состояние: зелёный — поддержка, только поломки
В работе: автовыбор движка — русский сам идёт в GigaAM v4 (PR `feat/gigaam-auto-ru`), не выпущено
Влиты, не выпущены: GigaAM v4, headless CLI (PR #6), Cohere Transcribe 2 (PR #7)
Проверить: автовыбор и окно «скачать GigaAM» в собранном .app; исправления PR №7 на Apple Silicon
Ждёт владельца: выпуск 0.17.0 и замена сборки в /Applications
<!-- /board -->

## Что это и где работает
Офлайн-приложение PyQt6 для транскрибации аудио/видео (whisper.cpp, диаризация, локальные LLM через LM Studio, YouTube-пакет). Основная платформа — macOS, Linux из исходников, Windows preview. Крутится у владельца локально; выкладка — релизы GitHub (`release.yml`, см. `docs/agents/build.md`). Режим портфеля: поддержка, только поломки.

## В работе
- 12.12 **`feat/gigaam-auto-ru`**: новый режим движка `auto`, он же по умолчанию. Русский (заданный явно или найденный Whisper'ом с p ≥ 0,65) идёт в GigaAM v4, если модель скачана; остальные языки, перевод и сомнительное определение остаются на Whisper. Модели нет — Whisper и строка в прогрессе; GUI один раз предлагает скачать (отказ запоминается в `gigaam_auto_offer_declined`), CLI качает с `--download`. Конфиги схемы <2 с `whisper` переводятся в `auto`. Явный `gigaam-v4` + `auto`: сомнительный нерусский результат (латиница при пробе без Whisper) уходит в Whisper. Live на Whisper. Живой прогон CLI на синтезированной речи (`say`): русский → GigaAM, испанский → Whisper. Ловушка: Whisper определил синтезированный испанский как `en` — на результат движка не влияет. В .app не проверялось.
- `feat/headless-cli`: `python -m whispered_cli` запускает общий пакетный ASR без Qt. Форматы, коды возврата и шаги LM Studio — в `docs/HEADLESS_CLI.md`. Проверено 09.12: pytest 1615 + tests_qt 764 зелёные, реальный прогон Whisper и GigaAM на коротком файле. Диаризация и LLM-шаги вживую не гонялись. Влит в main (PR #6), релиз не выпускался.
- `79fa316` (02.12, не выпущено): **GigaAM v4 — второй движок** (с 12.12 выбирается сам для русского, см. выше). `core/asr_engines.py`: whisper.cpp и GigaAM v4 на onnxruntime (`istupakov/gigaam-v4-onnx`, ~950 МБ, качается по запросу). Защиты от пауз/повторов/титров общие. Live всегда на GGML Whisper. ru_long: whisper.cpp 9,34%, GigaAM v4 4,32%, в 3 раза быстрее. Локальная сборка в `/Applications`. Следующий шаг — выпуск 0.17.0 по слову владельца.
- 10.12 **`feat/cohere-engine`** (PR №7): Cohere Transcribe 2 через mlx-audio 0.6.10 (Nano / 2B, clean/verbatim). Исправлены замечания ревью: офлайн-диаризация, сохранение повторов в verbatim, переход на Whisper при сомнительном автоопределении, SHA-256 вне GUI-потока, повтор CLI с Whisper, снимки очереди, освобождение MLX перед диаризацией, CPU/GPU, инструкция сборки и склейка zh/ja. Замеры — `docs/ASR_COHERE_2026-12.ru.md`. В этом проходе MLX и сборку `.app` не запускали. Ловушка: без `mx.set_cache_limit` процесс растёт до 9–12 ГБ.
- CoreML для GigaAM отклонён 02.12 (замер, M4 Pro, ru_long 14,2 мин): CPU 10,3 с (RTF 0,012); CoreML для энкодера медленнее в 2–2,5 раза (Neural Engine 19,9 с, GPU 23,6 с, ALL 26,2 с), WER тот же 4,30%; формат MLProgram на этой модели не грузится. Не возвращаться без новой версии onnxruntime или своей конвертации в CoreML.
- MLX-Whisper отклонён 02.12 (на длинном русском 13,3% против 9,3%, +400 МБ к приложению); полная версия с MLX сохранена в ветке `feat/mlx-gigaam-engines` (`c878ed7`). Worktree `~/Projects/worktrees/whispered-engines` и `whispered-asr-bench` (бенчмарк, `bench/asr-2026-12`, не закоммичен) — убрать по слову владельца.
- **v0.16.1** опубликован 02.12 (`f0228fd`): MP3 и WAV не 16 кГц теперь конвертируются до поиска пауз — в 0.16.0 защита от пауз на MP3 молча не работала. Локальная сборка с исправлением стоит в `/Applications`.
- Выпуск **v0.16.0** опубликован 02.12 (тег на `a5d5504`, macOS/Windows/Linux), локальная сборка стоит в `/Applications`. Самоподписанного сертификата «Whispered Local Signing» в связке ключей нет — сборка ad-hoc, как и 0.15.
- Тест `test_no_config_field_is_read_by_a_name_it_does_not_have` падает локально из-за старой копии в `.claude/worktrees/jolly-northcutt-b987d9` (в CI зелёный).
- Защита от длинных пауз (`1c69e9a`, 02.12: длинные паузы ≥20 с вырезаются до Whisper, страж зацикливаний с одним повтором при temperature 0.4, отсев «Субтитры создавал…»; `core/long_pause.py`, `domain/repetition_guard.py`). На реальной записи с 5-мин паузой: было 152 одинаковых сегмента подряд, стало ≤2. Открытых PR нет. Worktree `~/Projects/worktrees/whispered-long-pause` (уже в main) можно убрать.
- 08.12: замер контекста Gemma 4 12B (§5.10, безопасно ~50k) закоммичен; план исправлений аудита 27.10 — в Корзине (заменён аудитом 04.11).
- Worktree: `.claude/worktrees/llm-package-dc0431` (ветка `stelve/llm-package-dc0431`, уже в main, чистый), `lucid-payne-a8c084` (уже в main), `jolly-northcutt-b987d9` (`fix/ci-host-dependent-tests`, +4 коммита вне main, есть неотслеживаемый `.venv`). Что с ними делать — (проверить).

## Следующий шаг
Только по поломке. Иначе — ничего. Перед сменой: решить судьбу незакоммиченных docs и `fix/ci-host-dependent-tests` (проверить, нужен ли ещё).

## Ждёт владельца
- Выпуск 0.17.0 (GigaAM-автовыбор, CLI, Cohere) и замена сборки в `/Applications`.
- Решение по незакоммиченным `LLM_RESEARCH.ru.md` и плану аудита 27.10 (коммитить или выбросить) — (проверить, чьи они).
- Уборка старых worktree (удаление — только с его словом).

## Ловушки
- Слой-импорты проверяет `tests/test_layer_imports.py` (domain/application/core не импортируют ui и PyQt6).
- `word_timestamps=False` в обычном потоке: `True` склеивает кириллические слова.
- Любая правка LLM-шага, `prompts/`, `lm_client` — сначала `docs/LLM_RESEARCH.ru.md`.
- Офлайн-first: сеть только в перечисленных в AGENTS.md случаях (LM Studio, YouTube, SSH push на сервер владельца).
- Не читать и не коммитить `private_plans/`, пользовательские записи и тексты.
- Скрипт, меняющий `get_config()` в памяти, сохранится при любом `save_config()`: восстановить конфиг.
- Один шаг = один коммит. `tests/` и lint на системном python, mypy и `tests_qt/` через `.venv/bin/python`.

## Где подробности
`AGENTS.md` (правила и карта документов), `ROADMAP.md`, `TESTING.md`, `docs/AUDIT_2026-11-04.ru.md` (открытые дефекты), `docs/agents/*.md`, `docs/HERMES_PUSH.md`, `docs/YOUTUBE_UPLOAD.ru.md`.
