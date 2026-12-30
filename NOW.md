# Whispered: сейчас
Обновлено 22.12.2026 (правки по аудиту, ветка `fix/audit-1222`). Правило: при старте прочти, при уходе обнови — замени устаревшее, не дописывай хвостом.

<!-- board -->
Состояние: зелёный — поддержка, только поломки
Выпущено 12.12: v0.20.0 — русский сам идёт в GigaAM v4, Cohere Transcribe 2, headless CLI; сборка в /Applications заменена
Проверить: руками в 0.20.0 — окно «скачать GigaAM» и расшифровку русского файла; Cohere в .app на Apple Silicon
Откат: ~/Applications-backup/Whispered-0.16.1.app
<!-- /board -->

## Что это и где работает
Офлайн-приложение PyQt6 для транскрибации аудио/видео (whisper.cpp, GigaAM v4, Cohere Transcribe 2, диаризация, локальные LLM через LM Studio, YouTube-пакет). Основная платформа — macOS, Linux из исходников, Windows preview. Крутится у владельца локально; выкладка — релизы GitHub (`release.yml`, см. `docs/agents/build.md`). Режим портфеля: поддержка, только поломки.

## Текущее состояние
- **Правки по аудиту 22.12** (`fix/audit-1222`, не выпущены): запись при ошибке диска сохраняется (`REC_….partial.wav`), «Стоп» всегда завершает; импорт проекта строже; результат и правки не уходят в чужую запись (расшифровка, Live, очередь); очередь без истории пишет txt/srt в папку; отмена не оставляет звук во временной папке; папка наблюдения не ставит готовое заново (миграция базы v19, только новая таблица); EDL по настоящей частоте кадров; потерянные записи предлагаются при старте (`ui/recording_recovery_controller.py`); битый `config.json` не стирает ключи. На живом приложении не проверялось.
- **Версии транскрипта 30.12** (`fix/versions-dialog-record`, не выпущено): окно «Версии» закрывается вместе со своей записью, а версию одной записи нельзя восстановить поверх другой. В установленной 0.20.0 ошибка есть: перед «Восстановить» проверяй, что открыта та же запись.
- **v0.20.0** выпущен 12.12 (тег на `caa34d1`, macOS/Windows/Linux, `docs/release-notes/v0.20.0.md`; номер 0.20 выбрал владелец). Внутри:
  - режим движка `auto` по умолчанию (PR #8): русский — заданный явно или найденный Whisper'ом с p ≥ 0,65 без пометки «не уверен» — идёт в GigaAM v4, если модель скачана; остальные языки, перевод и сомнительное определение — Whisper. Модели нет — Whisper и строка в прогрессе; GUI один раз предлагает скачать (отказ — `gigaam_auto_offer_declined`), в Настройках → Транскрипция кнопка «Скачать GigaAM v4» (PR #9), CLI — `--download`. Конфиги схемы <2 с `whisper` → `auto`. Явный `gigaam-v4` + `auto`: сомнительный нерусский результат уходит в Whisper. Live на Whisper;
  - GigaAM v4 (onnxruntime, `istupakov/gigaam-v4-onnx`, ~950 МБ по запросу). ru_long: whisper.cpp 9,34%, GigaAM v4 4,32%, в 3 раза быстрее;
  - Cohere Transcribe 2 через mlx-audio 0.6.10 (PR #7, замеры `docs/ASR_COHERE_2026-12.ru.md`). Ловушка: без `mx.set_cache_limit` процесс растёт до 9–12 ГБ;
  - headless CLI `python -m whispered_cli` (PR #6, `docs/HEADLESS_CLI.md`). Диаризация и LLM-шаги из CLI вживую не гонялись.
- Сборка 0.20.0 из релиза стоит в `/Applications` (sha256 сверен, запускается, лог чистый, onnxruntime внутри). Прежняя 0.16.1 — `~/Applications-backup/` (удалить по слову владельца). pywhispercpp в .app берётся из внешнего `~/Library/Application Support/Whispered/lib` (он выигрывает у встроенного). Живая расшифровка в самом .app не гонялась; из исходников CLI на синтезированной речи: русский → GigaAM, испанский → Whisper (Whisper назвал испанский `en`).
- Отклонено 02.12: CoreML для GigaAM (медленнее CPU в 2–2,5 раза, WER тот же; не возвращаться без новой onnxruntime или своей конвертации), MLX-Whisper (13,3% против 9,3% на длинном русском, +400 МБ; ветка `feat/mlx-gigaam-engines`, `c878ed7`).
- Защита от длинных пауз (0.16.x): паузы ≥20 с вырезаются до Whisper, страж зацикливаний, отсев «Субтитры создавал…» (`core/long_pause.py`, `domain/repetition_guard.py`).
- Тест `test_no_config_field_is_read_by_a_name_it_does_not_have` падает локально из-за старой копии в `.claude/worktrees/jolly-northcutt-b987d9` (в CI зелёный).
- Worktree: `.claude/worktrees/llm-package-dc0431`, `lucid-payne-a8c084` (уже в main), `jolly-northcutt-b987d9` (`fix/ci-host-dependent-tests`, +4 коммита вне main, неотслеживаемый `.venv`); `~/Projects/worktrees/whispered-engines`, `whispered-asr-bench` (бенчмарк не закоммичен), `whispered-long-pause` (в main).
- Самоподписанного сертификата «Whispered Local Signing» нет — сборки ad-hoc.

## Следующий шаг
Только по поломке. Иначе — ничего. Перед сменой: решить судьбу незакоммиченных docs и `fix/ci-host-dependent-tests` (проверить, нужен ли ещё).

## Ждёт владельца
- Удалить бэкап 0.16.1 из `~/Applications-backup/`, когда 0.20.0 устроит.
- Решение по незакоммиченным `LLM_RESEARCH.ru.md` и плану аудита 27.10 (коммитить или выбросить) — (проверить, чьи они).
- Уборка старых worktree (удаление — только с его словом).

## Ловушки
- `tests/` и `tests_qt/` запускать отдельными командами: вместе заглушки Qt ломают настоящие тесты.
- Слой-импорты проверяет `tests/test_layer_imports.py` (domain/application/core не импортируют ui и PyQt6).
- `word_timestamps=False` в обычном потоке: `True` склеивает кириллические слова.
- Любая правка LLM-шага, `prompts/`, `lm_client` — сначала `docs/LLM_RESEARCH.ru.md`.
- Офлайн-first: сеть только в перечисленных в AGENTS.md случаях (LM Studio, YouTube, SSH push на сервер владельца).
- Не читать и не коммитить `private_plans/`, пользовательские записи и тексты.
- Скрипт, меняющий `get_config()` в памяти, сохранится при любом `save_config()`: восстановить конфиг.
- tests_qt: окно «скачать GigaAM» глушит autouse-фикстура в `tests_qt/conftest.py`; тесты самого окна — с меткой `gigaam_offer`.
- Один шаг = один коммит. Lint и тесты — `.venv/bin/python` из основного checkout (в системном python нет numpy и ruff).

## Где подробности
`AGENTS.md` (правила и карта документов), `ROADMAP.md`, `TESTING.md`, `docs/AUDIT_2026-11-04.ru.md` (открытые дефекты), `docs/agents/*.md`, `docs/HERMES_PUSH.md`, `docs/YOUTUBE_UPLOAD.ru.md`.
