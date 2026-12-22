"""A result belongs to what it was started with, not to whatever is open in
the window when it arrives (audit 2026-12-22, findings 4 and 5)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest


@pytest.fixture
def window(monkeypatch, tmp_path, process_events):
    import config
    from ui.main_window import MainWindow

    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(config, "_config", config.Config())

    win = MainWindow()
    monkeypatch.setattr(win.recipe_run, "start", lambda *_a, **_k: None)
    yield win
    win._last_persist_ok = True
    win.close()
    process_events()


def _media(tmp_path, name):
    media = tmp_path / name
    media.write_bytes(b"\0" * 64)
    return str(media)


def _result(text):
    from transcriber import Segment, TranscriptionResult

    return TranscriptionResult(segments=[Segment(0.0, 1.0, text)], language="en", duration=1.0)


def _stored(text, **kwargs):
    from core.history import get_history_store

    return get_history_store().add(_result(text), **kwargs)


def _record(record_id):
    from core.history import get_history_store

    return get_history_store().get_record(record_id)


def _start(window, monkeypatch, path):
    """Start transcribing *path*; returns the captured callbacks."""
    calls = {}
    monkeypatch.setattr(window, "_ensure_file_asr_models", lambda _r: True)
    monkeypatch.setattr(window.transcriber, "transcribe", lambda **kw: calls.update(kw))
    window.file_selector.set_file(path)
    window._start_transcription()
    return calls


def test_a_result_is_saved_with_the_file_it_was_started_with(window, monkeypatch, tmp_path):
    a, b = _media(tmp_path, "a.mp3"), _media(tmp_path, "b.mp3")
    other = _stored("text of b", source_path=b, source_name="b.mp3")
    calls = _start(window, monkeypatch, a)
    model = calls["model_name"]

    window._open_record_view(other)
    assert window._source_filepath == b
    window.youtube_panel.set_result({"titles": ["b"]})
    combo = window.model_combo
    combo.setCurrentIndex((combo.currentIndex() + 1) % combo.count())
    calls["on_finished"](_result("text of a"))

    new_id = window._last_record_id
    assert new_id not in (None, other)
    record = _record(new_id)
    assert record["source_path"] == a and record["source_name"] == "a.mp3"
    assert record["model"] == model
    assert window._source_filepath == a and window.file_selector.get_file() == a
    assert not window.youtube_panel.has_content()
    assert _record(other)["payload"]["segments"][0]["text"] == "text of b"


def test_an_open_edit_of_the_other_record_is_saved_to_it(window, monkeypatch, tmp_path):
    a = _media(tmp_path, "a.mp3")
    other = _stored("text of b", source_path="", source_name="b")
    calls = _start(window, monkeypatch, a)
    window._open_record_view(other)
    left = []
    original = window._prepare_leave
    monkeypatch.setattr(window, "_prepare_leave", lambda **kw: (
        left.append((window._last_record_id, window._source_filepath)), original(**kw))[1])
    calls["on_finished"](_result("text of a"))
    assert left[0] == (other, None)          # still the other record's window state
    assert _record(window._last_record_id)["source_path"] == a


def test_a_recording_that_ends_during_a_transcription_goes_to_the_queue(window, monkeypatch, tmp_path):
    a, rec = _media(tmp_path, "a.mp3"), _media(tmp_path, "REC_1.wav")
    _start(window, monkeypatch, a)
    monkeypatch.setattr(window.transcriber, "is_busy", lambda: True)
    window._on_recording_ready(rec)
    assert window._source_filepath == a
    assert [i.filepath for i in window.batch_panel.processor.items] == [rec]


def _live_segment(window, text):
    from core.live.contracts import SegmentState
    from transcriber import Segment

    monkey = SimpleNamespace(segment_id=text, state=SegmentState.FINAL, segment=Segment(0.0, 1.0, text))
    window.live_view.accept_update = lambda _u: None
    window.live_session.on_segment_update(monkey)


def test_live_checkpoints_leave_the_open_record_alone(window):
    other = _stored("text of b", source_path="", source_name="b")
    window.live_session.checkpoint.start(source_name="Live", model_name="m")
    window._open_record_view(other)
    _live_segment(window, "live words")

    live_id = window.live_session.checkpoint.history_record_id
    assert live_id is not None and window._last_record_id == other
    window.transcript_view._result = _result("edited b")
    window._on_transcript_changed("replace_all")
    assert _record(other)["payload"]["segments"][0]["text"] == "edited b"
    assert _record(live_id)["payload"]["segments"][0]["text"] == "live words"

    window._on_live_finished(_result("live words, final"), "")
    assert window._last_record_id == live_id
    assert _record(live_id)["payload"]["segments"][0]["text"] == "live words, final"
    assert _record(other)["payload"]["segments"][0]["text"] == "edited b"
