"""Headless CLI contracts with synthetic media and zero network requests."""

import json
import os
import signal
import subprocess
import sys
import textwrap
import time
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

import whispered_cli


@pytest.fixture
def isolated_cli(tmp_path, monkeypatch):
    import config

    directory = tmp_path / "models"
    directory.mkdir()
    monkeypatch.setattr("core.paths.models_dir", lambda: directory)
    monkeypatch.setattr(config, "get_config", lambda: config.Config(default_model="tiny"))
    return directory


@pytest.mark.parametrize("options", [
    [],
    ["transcribe", "synthetic.wav", "--threads", "0"],
    ["transcribe", "synthetic.wav", "--model", "../tiny"],
    ["transcribe", "synthetic.wav", "--format", "srt", "--llm-steps", "clean"],
    ["clean", "synthetic.txt", "--llm-steps", "cover"],
])
def test_argument_errors(options, capsys):
    with pytest.raises(SystemExit, match="2"):
        whispered_cli.main(options)
    assert not capsys.readouterr().out


def test_import_without_qt(tmp_path):
    code = f"""
import sys
from pathlib import Path
import core.paths
core.paths.config_dir = lambda: Path({str(tmp_path)!r})
sys.modules['PyQt6'] = None
import whispered_cli
import application.steps
import article_generator
import book_pipeline
import text_processor
import application.style_examples
assert not any(name.startswith('PyQt6.') for name in sys.modules)
"""
    run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=10)
    assert run.returncode == 0, run.stderr


def test_missing_model_and_missing_input(isolated_cli, tmp_path, monkeypatch, capsys):
    def unexpected_download(*_args, **_kwargs):
        pytest.fail("CLI tried to download a model without --download")

    monkeypatch.setattr("core.model_repository.ModelRepository.ensure", unexpected_download)
    path = tmp_path / "synthetic.wav"
    assert whispered_cli.main(["transcribe", str(path)]) == 4
    assert "Input file not found" in capsys.readouterr().err
    path.touch()
    assert whispered_cli.main(["transcribe", str(path)]) == 3
    output = capsys.readouterr()
    assert "tiny" in output.err
    assert output.out == ""


def test_models_and_doctor_report_inventory(isolated_cli, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "core.lm_client", SimpleNamespace(
        LMStudioClient=lambda url: SimpleNamespace(probe=lambda: (False, "offline fixture")),
    ))
    monkeypatch.setattr(whispered_cli, "_module_available", lambda name: True)
    assert whispered_cli.main(["models"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert not report["engines"]["whisper"]["models"]["tiny"]
    assert "gigaam-v4" in report["engines"]
    assert "lm_studio" not in report

    assert whispered_cli.main(["doctor"]) == 3
    report = json.loads(capsys.readouterr().out)
    assert report["lm_studio"] == {"reachable": False, "error": "offline fixture"}

    (isolated_cli / "ggml-tiny.bin").write_bytes(b"fake")
    assert whispered_cli.main(["doctor"]) == 5
    assert json.loads(capsys.readouterr().out)["engines"]["whisper"]["models"]["tiny"]


def test_lm_studio_unavailable_preserves_transcript(isolated_cli, tmp_path, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "core.lm_client", SimpleNamespace(
        LMStudioClient=lambda url: SimpleNamespace(probe=lambda: (False, "offline fixture")),
    ))
    path = tmp_path / "synthetic.json"
    path.write_text(json.dumps({
        "language": "en", "duration": 2, "engine": "whisper.cpp", "model": "tiny",
        "segments": [{"text": "Synthetic line.", "start": 0, "end": 1, "speaker": "Speaker 1"}],
    }))
    assert whispered_cli.main(["clean", str(path), "--llm-steps", "summary"]) == 5
    output = capsys.readouterr()
    payload = json.loads(output.out)
    assert payload["schema"] == "whispered.cli/1"
    assert payload["text"] == "Synthetic line."
    assert payload["speakers"] == ["Speaker 1"]
    assert set(payload["steps"]) == {"clean", "summary"}
    assert payload["steps"]["clean"] == {"ok": False, "error": "offline fixture"}
    assert "offline fixture" in payload["llm_error"]
    assert "offline fixture" in output.err


def test_clean_and_summary_use_qt_free_registry(tmp_path):
    path = tmp_path / "synthetic.txt"
    path.write_text("Synthetic line.")
    code = f"""
import sys
import tempfile
from pathlib import Path

sys.modules['PyQt6'] = None
import core.paths
core.paths.config_dir = lambda: Path({str(tmp_path)!r})
tempfile.tempdir = {str(tmp_path)!r}

from core.lm_client import LMStudioClient
LMStudioClient.probe = lambda self: (True, 'synthetic-llm')
LMStudioClient.check_connection = lambda self: True
def reply(self, **options):
    assert self._model == 'synthetic-llm'
    if options.get('max_tokens') == 4096:
        return '# Example summary'
    if options.get('max_tokens') == 1024:
        return '{{"topics": ["example"]}}'
    return 'Synthetic line.'
LMStudioClient.chat_completion = reply

from whispered_cli import main
raise SystemExit(main(['clean', {str(path)!r}, '--llm-steps', 'summary', '--quiet']))
"""
    run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=10)
    assert run.returncode == 0, run.stderr
    payload = json.loads(run.stdout)
    assert payload["steps"] == {
        "clean": {"ok": True, "text": "Synthetic line."},
        "summary": {"ok": True, "text": "# Example summary"},
    }
    assert not list(tmp_path.glob("whispered-llm-*"))


@pytest.fixture
def fake_engine_command(tmp_path):
    """A fake pywhispercpp package visible to both the CLI and its spawn child."""
    package = tmp_path / "pywhispercpp"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "model.py").write_text(textwrap.dedent("""
        import os
        import time
        from pathlib import Path
        from types import SimpleNamespace

        class Model:
            def __init__(self, model, **_kwargs):
                path = Path(model)
                assert path.is_absolute() and path.is_file()
                os.write(1, b"native diagnostic" + bytes([10]))
                marker = os.environ.get("WHISPERED_TEST_CHILD_PID")
                if marker:
                    Path(marker).write_text(str(os.getpid()))
                    time.sleep(30)

            def transcribe(self, _source, **params):
                assert not params.get("token_timestamps")
                assert params["n_threads"] == 2
                return [
                    SimpleNamespace(t0=0, t1=50, text="Synthetic"),
                    SimpleNamespace(t0=51, t1=100, text="line."),
                ]
        """))
    models = tmp_path / "models"
    models.mkdir()
    (models / "ggml-tiny.bin").write_bytes(b"fake")
    (tmp_path / "sitecustomize.py").write_text(textwrap.dedent(f"""
        import sys
        import tempfile
        from pathlib import Path
        import core.paths
        sys.modules['PyQt6'] = None
        core.paths.config_dir = lambda: Path({str(tmp_path)!r})
        core.paths.models_dir = lambda: Path({str(models)!r})
        tempfile.tempdir = {str(tmp_path)!r}
        """))
    source = tmp_path / "synthetic.wav"
    with wave.open(str(source), "wb") as handle:
        handle.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        handle.writeframes(b"\x01\x00" * 16000)
    env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(tmp_path), str(Path.cwd()))))
    cmd = [sys.executable, "-m", "whispered_cli", "transcribe", str(source),
           "--model", "tiny", "--language", "en", "--engine", "whisper", "--threads", "2"]
    return cmd, env


def test_fake_engine_pipeline(fake_engine_command, tmp_path):
    cmd, env = fake_engine_command
    run = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=15)
    assert run.returncode == 0, run.stderr
    payload = json.loads(run.stdout)
    assert set(payload) == {"schema", "input", "duration", "language", "engine",
                            "model", "segments", "text", "steps", "timings", "version"}
    assert payload["schema"] == "whispered.cli/1"
    assert payload["engine"] == "whisper.cpp"
    assert payload["model"] == "tiny"
    assert payload["duration"] == 1
    assert payload["segments"] == [{"start": 0, "end": 1, "text": "Synthetic line."}]
    assert payload["text"] == "Synthetic line."
    assert "native diagnostic" in run.stderr
    assert "Transcribing audio" in run.stderr

    output = tmp_path / "result.srt"
    run = subprocess.run(cmd + ["--quiet", "--format", "srt", "--out", str(output)],
                         env=env, capture_output=True, text=True, timeout=15)
    assert run.returncode == 0, run.stderr
    assert run.stdout == run.stderr == ""
    assert output.read_text() == "1\n00:00:00,000 --> 00:00:01,000\nSynthetic line.\n\n"


@pytest.mark.skipif(os.name != "posix", reason="POSIX child and signal checks")
@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_signal_reaps_spawn_child(fake_engine_command, tmp_path, signum):
    cmd, env = fake_engine_command
    marker = tmp_path / "child-pid"
    env["WHISPERED_TEST_CHILD_PID"] = str(marker)
    with subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and proc.poll() is None and not marker.exists():
                time.sleep(0.02)
            assert marker.exists()
            proc.send_signal(signum)
            stdout, stderr = proc.communicate(timeout=5)
            assert proc.returncode == 128 + signum, stderr
            assert stdout == ""
            assert "Cancelled" in stderr
            with pytest.raises(ProcessLookupError):
                os.kill(int(marker.read_text()), 0)
            assert not list(tmp_path.glob("whispered-*"))
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)


@pytest.mark.parametrize(
    ("language", "present", "download", "expected", "fetched"),
    [
        ("auto", True, False, "whisper", False),   # Whisper still detects the language
        ("ru", True, False, "gigaam-v4", False),   # explicit Russian needs only GigaAM
        ("ru", False, False, "whisper", False),    # missing GigaAM: Whisper, with a hint
        ("ru", False, True, "gigaam-v4", True),    # --download fetches GigaAM
        ("auto", False, True, "whisper", True),
        ("es", False, True, "whisper", False),     # other languages never need GigaAM
    ],
)
def test_auto_engine_prepares_gigaam_for_russian(
    isolated_cli, monkeypatch, language, present, download, expected, fetched,
):
    prepared = []
    messages = []
    monkeypatch.setattr(whispered_cli, "has_local_model", lambda *_a, **_kw: present)
    monkeypatch.setattr(whispered_cli, "_prepare_models", lambda model, engine, *a, **kw: prepared.append(engine))
    engine = whispered_cli._prepare_auto_engine(
        "tiny", language, isolated_cli, download, lambda _pct, msg: messages.append(msg), lambda: False,
    )
    assert engine == expected
    assert (prepared == ["gigaam-v4"]) is fetched
    if not present and not download and language == "ru":
        assert any("--download" in message for message in messages)
