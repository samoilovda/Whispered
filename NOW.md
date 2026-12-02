# Whispered: сейчас
Обновлено 02.12.2026 (кем: сессия штаба). Правило: при старте прочти, при уходе обнови — замени устаревшее, не дописывай хвостом.

<!-- board -->
Состояние: зелёный — поддержка, только поломки
Ждём:
- Денис: незакоммиченные `LLM_RESEARCH.ru.md` и план аудита 27.10 — коммитить или выбросить
<!-- /board -->

## Что это и где работает
Офлайн-приложение PyQt6 для транскрибации аудио/видео (whisper.cpp, диаризация, локальные LLM через LM Studio, YouTube-пакет). Основная платформа — macOS, Linux из исходников, Windows preview. Крутится у владельца локально; выкладка — релизы GitHub (`release.yml`, см. `docs/agents/build.md`). Режим портфеля: поддержка, только поломки.

## В работе
- `main` = `1c69e9a` (02.12: длинные паузы ≥20 с вырезаются до Whisper, страж зацикливаний с одним повтором при temperature 0.4, отсев «Субтитры создавал…»; `core/long_pause.py`, `domain/repetition_guard.py`). На реальной записи с 5-мин паузой: было 152 одинаковых сегмента подряд, стало ≤2. Открытых PR нет. Worktree `~/Projects/worktrees/whispered-long-pause` (уже в main) можно убрать.
- Незакоммичено (не моё, не трогать): изменён `docs/LLM_RESEARCH.ru.md` (+27 строк), новый `docs/AUDIT_2026-10-27_FIX_PLAN.ru.md`.
- Worktree: `.claude/worktrees/llm-package-dc0431` (ветка `stelve/llm-package-dc0431`, уже в main, чистый), `lucid-payne-a8c084` (уже в main), `jolly-northcutt-b987d9` (`fix/ci-host-dependent-tests`, +4 коммита вне main, есть неотслеживаемый `.venv`). Что с ними делать — (проверить).

## Следующий шаг
Только по поломке. Иначе — ничего. Перед сменой: решить судьбу незакоммиченных docs и `fix/ci-host-dependent-tests` (проверить, нужен ли ещё).

## Ждёт владельца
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
