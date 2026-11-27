"""Write the LLM package (``transcript.md``, ``transcript.json``,
``meta.json``; ``frames/`` is filled by ``core.scene_frames``).

Format: ``docs/LLM_PACKAGE.md``. Rendering lives in
``domain/llm_package.py``; this module only adds file IO and the
``speakers.json`` rename file that survives re-runs.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

from domain.llm_package import META_SCHEMA, PackageInput, render_json, render_markdown

SPEAKERS_FILE = "speakers.json"


@dataclass(frozen=True)
class PackageFiles:
    root: Path
    transcript_md: Path
    transcript_json: Path
    meta_json: Path


def _write_text(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _dump(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def read_speaker_names(out_dir: Path) -> Dict[str, str]:
    """Renames saved by an earlier run (Zoom name or track id -> name)."""
    path = Path(out_dir) / SPEAKERS_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if str(v).strip()}


def write_speaker_names(out_dir: Path, names: Dict[str, str]) -> None:
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    _write_text(Path(out_dir) / SPEAKERS_FILE, _dump(dict(sorted(names.items()))))


def write_package(out_dir: Path, pkg: PackageInput, meta: Dict[str, Any]) -> PackageFiles:
    """Write the three package files into ``out_dir`` (created if needed).

    ``meta`` is the caller's description of source, engine and parameters;
    the schema id, creation time and file list are added here.
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    files = PackageFiles(
        root=out,
        transcript_md=out / "transcript.md",
        transcript_json=out / "transcript.json",
        meta_json=out / "meta.json",
    )
    _write_text(files.transcript_md, render_markdown(pkg))
    _write_text(files.transcript_json, _dump(render_json(pkg)))
    full_meta: Dict[str, Any] = {
        "schema": META_SCHEMA,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "title": pkg.title,
        **meta,
        "files": {
            "transcript_md": files.transcript_md.name,
            "transcript_json": files.transcript_json.name,
            "frames": [f.file for f in sorted(pkg.frames, key=lambda f: f.time)],
            "speakers": SPEAKERS_FILE,
        },
    }
    _write_text(files.meta_json, _dump(full_meta))
    return files
