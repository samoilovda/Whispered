"""FFmpeg conversion of any media file to the 16 kHz mono WAV whisper reads.

Qt-free, so core/multitrack_audio.py and the batch transcriber share it.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import wave


class MediaConversionError(RuntimeError):
    """FFmpeg was available but could not produce a usable WAV file."""


class FFmpegUnavailableError(MediaConversionError):
    """No FFmpeg executable could be resolved for a required conversion."""


def convert_to_wav(input_path: str, *, _local_only: bool = False) -> str:
    """
    Convert audio/video file to WAV format using FFmpeg.
    Return a unique temporary WAV path or raise a diagnostic error.
    """
    from core.external_tools import resolve_tool
    ffmpeg = resolve_tool("ffmpeg")
    if not ffmpeg:
        raise FFmpegUnavailableError("FFmpeg is not installed")

    # Reserve a unique temporary filename.  A deterministic name here lets
    # concurrent transcriptions of equally named files overwrite each other.
    base_name = os.path.splitext(os.path.basename(input_path))[0]
    with tempfile.NamedTemporaryFile(suffix=".wav", prefix=f"{base_name}_", delete=False) as tmp:
        output_path = tmp.name

    error = "FFmpeg did not produce a usable WAV file"
    try:
        # Convert to 16kHz mono WAV (optimal for Whisper)
        result = subprocess.run([
            ffmpeg, '-y',
            *(['-nostdin', '-protocol_whitelist', 'file,pipe'] if _local_only else []),
            '-i', input_path,
            '-ar', '16000',  # 16kHz sample rate
            '-ac', '1',       # Mono
            '-c:a', 'pcm_s16le',  # 16-bit PCM
            output_path
        ], capture_output=True, text=True, timeout=3600)

        if (
            result.returncode == 0
            and os.path.exists(output_path)
            and os.path.getsize(output_path) > 44
        ):
            return output_path
        detail = (result.stderr or "").strip()[-600:]
        error = f"FFmpeg exited with code {result.returncode}"
        if detail:
            error += f": {detail}"
    except subprocess.TimeoutExpired:
        error = "FFmpeg conversion timed out after 3600 seconds"
    except Exception as exc:
        error = f"FFmpeg conversion failed: {exc}"

    # FFmpeg did not produce a usable file. Do not leave an empty reservation
    # in the system temporary directory.
    try:
        if os.path.exists(output_path):
            os.unlink(output_path)
    except OSError:
        pass

    raise MediaConversionError(error)


def wav_duration_seconds(path: str) -> float:
    with wave.open(path, "rb") as wf:
        return wf.getnframes() / float(wf.getframerate())


def probe_media_duration(path: str) -> float:
    """Duration in seconds of any ffprobe-readable media file (m4a, mp4, ...).

    Lazily resolves ffprobe — keeps this module importable in test
    processes where FFmpeg isn't necessarily on PATH and no track is
    actually being probed.
    """
    import json
    import subprocess

    from core.external_tools import resolve_tool
    ffprobe = resolve_tool("ffprobe")
    if not ffprobe:
        raise RuntimeError("ffprobe is not installed")
    result = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "json", path],
        capture_output=True, text=True, timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe failed for {path}: {(result.stderr or '').strip()[-400:]}")
    data = json.loads(result.stdout)
    return float(data["format"]["duration"])
