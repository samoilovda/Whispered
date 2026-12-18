#!/usr/bin/env python3
"""Public ASR benchmark harness (2026-12): prepare datasets, run models in isolation, generate report.

Datasets (all public, downloaded as test-split Parquet only, temp files removed):
- Russian short:  FLEURS ru_ru test (200), Golos 10h crowd test (200)
- Russian long:   bond005/rulibrispeech test (4 x ~3.5-4.5 min sequential LibriVox audiobook blocks)
- English short:  LibriSpeech test-clean (200), test-other (200), FLEURS en_us test (200)
- English long:   distil-whisper/tedlium-long-form test (4 full TED talks)
- Stability:      60s speech + 300s silence + 60s speech (ru and en)

Usage:
    .venv-bench/bin/python tools/bench_asr_public.py prepare --out output/bench/asr_public
    .venv-bench/bin/python tools/bench_asr_public.py run-all --out output/bench/asr_public
    .venv-bench/bin/python tools/bench_asr_public.py report --out output/bench/asr_public
"""

from __future__ import annotations

import argparse
import gc
import io
import json
import platform
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import bench_asr_engines as bench

DEFAULT_SEED = 20261202
SR = bench.SR

BENCH_MODELS = [
    "whisper-large-v3",
    "whisper-large-v3-turbo",
    "whisper-mlx-large-v3",
    "whisper-mlx-turbo",
    "gigaam-v3-e2e-rnnt",
    "gigaam-v4",
    "qwen3-asr-1.7b",
    "qwen3-asr-0.6b",
    "cohere-transcribe",
]

DATASET_ORDER = [
    "fleurs_ru",
    "golos_ru",
    "ru_long",
    "librispeech_clean",
    "librispeech_other",
    "fleurs_en",
    "en_long",
]


def _resample_mono_16k(audio_bytes: bytes) -> Tuple[Any, float]:
    """Decode audio bytes (flac/wav/mp3/ogg) to 16 kHz mono float32 numpy array."""
    import numpy as np
    import soundfile as sf
    from scipy.signal import resample_poly

    data, sr = sf.read(io.BytesIO(audio_bytes), dtype="float32", always_2d=False)
    if data.ndim > 1:
        data = data.mean(axis=1)
    if sr != SR:
        from math import gcd
        g = gcd(int(sr), SR)
        data = resample_poly(data, SR // g, int(sr) // g).astype(np.float32)
    return data, len(data) / SR


def _fetch_parquet_files(dataset: str, config: str, split: str) -> List[Dict[str, Any]]:
    u = (
        f"https://datasets-server.huggingface.co/parquet?"
        f"dataset={urllib.parse.quote(dataset)}"
        f"&config={urllib.parse.quote(config)}"
        f"&split={urllib.parse.quote(split)}"
    )
    with urllib.request.urlopen(u, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    files = [f for f in data.get("parquet_files", []) if f.get("split") == split]
    if not files:
        raise RuntimeError(f"No parquet files found for {dataset}/{config}/{split}")
    return files


def _download_parquet(file_info: Dict[str, Any], tmp_dir: Path) -> Path:
    from huggingface_hub import hf_hub_download

    url = str(file_info["url"])
    # URL format: https://huggingface.co/datasets/<repo>/resolve/<rev>/<path>
    marker = "/resolve/"
    if marker in url:
        rest = url.split(marker, 1)[1]
        rev_enc, rel_path = rest.split("/", 1)
        revision = urllib.parse.unquote(rev_enc)
        filename = urllib.parse.unquote(rel_path)
        local = hf_hub_download(
            repo_id=str(file_info["dataset"]),
            filename=filename,
            repo_type="dataset",
            revision=revision,
            cache_dir=str(tmp_dir),
        )
        return Path(local)
    # Fallback direct streaming download via requests
    import requests

    dst = tmp_dir / f"{file_info['filename']}"
    with requests.get(url, stream=True, timeout=300) as resp:
        resp.raise_for_status()
        with dst.open("wb") as out:
            for chunk in resp.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    out.write(chunk)
    return dst


def _read_parquet_columns(file_infos: Sequence[Dict[str, Any]], columns: Sequence[str], tmp_dir: Path) -> List[Dict[str, Any]]:
    import shutil
    import pyarrow.parquet as pq

    rows: List[Dict[str, Any]] = []
    for idx, info in enumerate(file_infos):
        part_cache = tmp_dir / f"dl_{idx}"
        part_cache.mkdir(parents=True, exist_ok=True)
        try:
            local = _download_parquet(info, part_cache)
            table = pq.read_table(local, columns=list(columns))
            for batch in table.to_batches(max_chunksize=256):
                d = batch.to_pydict()
                n = len(next(iter(d.values()))) if d else 0
                for i in range(n):
                    rows.append({k: d[k][i] for k in columns})
        finally:
            shutil.rmtree(part_cache, ignore_errors=True)
    return rows


def _extract_audio_bytes(audio_cell: Any) -> bytes:
    if isinstance(audio_cell, dict):
        if audio_cell.get("bytes") is not None:
            return bytes(audio_cell["bytes"])
        if audio_cell.get("path"):
            return Path(audio_cell["path"]).read_bytes()
    raise ValueError(f"Unsupported audio cell: {type(audio_cell)}")


def _save_short_dataset(
    out: Path,
    key: str,
    rows: List[Dict[str, Any]],
    *,
    text_col: str,
    id_col: Optional[str],
    count: int,
    seed: int,
    meta: Dict[str, Any],
) -> Dict[str, Any]:
    # Filter rows with non-empty text
    valid_indices = [
        i for i, r in enumerate(rows)
        if str(r.get(text_col) or "").strip()
    ]
    chosen_pos = bench.select_subset_indices(len(valid_indices), count, seed)
    chosen = [valid_indices[p] for p in chosen_pos]

    ds_dir = out / "data" / key
    ds_dir.mkdir(parents=True, exist_ok=True)
    items: List[Dict[str, Any]] = []
    total_dur = 0.0
    for idx in chosen:
        r = rows[idx]
        item_id = str(r[id_col]) if id_col and r.get(id_col) is not None else f"row_{idx}"
        safe_id = item_id.replace("/", "_")
        wav_path = ds_dir / f"{safe_id}.wav"
        text = str(r[text_col]).strip()
        samples, dur = _resample_mono_16k(_extract_audio_bytes(r["audio"]))
        bench.write_wav(wav_path, samples)
        total_dur += dur
        items.append({
            "id": item_id,
            "row_index": idx,
            "wav": str(wav_path.relative_to(out)),
            "duration": round(dur, 3),
            "ref": text,
        })
    return {
        **meta,
        "count": len(items),
        "total_duration": round(total_dur, 2),
        "ids": [it["id"] for it in items],
        "items": items,
    }


def _build_concat_clip(
    rows: List[Dict[str, Any]],
    start_idx: int,
    target_seconds: float,
    text_col: str,
    gap_seconds: float = 0.25,
) -> Tuple[Any, str, List[int], float]:
    import numpy as np

    gap = np.zeros(int(gap_seconds * SR), dtype=np.float32)
    parts: List[Any] = []
    texts: List[str] = []
    used: List[int] = []
    dur = 0.0
    i = start_idx
    while i < len(rows) and dur < target_seconds:
        txt = str(rows[i].get(text_col) or "").strip()
        if txt:
            samples, d = _resample_mono_16k(_extract_audio_bytes(rows[i]["audio"]))
            if parts:
                parts.append(gap)
                dur += gap_seconds
            parts.append(samples)
            texts.append(txt)
            used.append(i)
            dur += d
        i += 1
    audio = np.concatenate(parts) if parts else np.zeros(0, dtype=np.float32)
    return audio, " ".join(texts), used, len(audio) / SR


def _build_silence_fixture(
    out: Path,
    key: str,
    language: str,
    speech_a: Tuple[Any, str, List[int]],
    speech_b: Tuple[Any, str, List[int]],
    silence_seconds: float = 300.0,
    source_desc: str = "",
) -> Dict[str, Any]:
    import numpy as np

    audio_a, text_a, ids_a = speech_a
    audio_b, text_b, ids_b = speech_b
    silence = np.zeros(int(silence_seconds * SR), dtype=np.float32)
    combined = np.concatenate([audio_a, silence, audio_b])
    dur_a = len(audio_a) / SR
    dur_b = len(audio_b) / SR
    ds_dir = out / "data" / key
    ds_dir.mkdir(parents=True, exist_ok=True)
    wav_path = ds_dir / f"{key}.wav"
    bench.write_wav(wav_path, combined)
    return {
        "source": source_desc,
        "language": language,
        "kind": "silence_stability",
        "wav": str(wav_path.relative_to(out)),
        "silence_start": round(dur_a, 3),
        "silence_end": round(dur_a + silence_seconds, 3),
        "total_duration": round(dur_a + silence_seconds + dur_b, 3),
        "ref": f"{text_a} {text_b}".strip(),
        "speech_a_ids": [str(x) for x in ids_a],
        "speech_b_ids": [str(x) for x in ids_b],
    }


def cmd_prepare(args: argparse.Namespace) -> None:
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    seed = int(args.seed)
    n_short = int(args.short_count)
    datasets_meta: Dict[str, Dict[str, Any]] = {}

    with tempfile.TemporaryDirectory(prefix="asr_bench_dl_") as tmp:
        tmp_dir = Path(tmp)

        # 1. FLEURS ru_ru test
        print("[1/7] Preparing FLEURS ru_ru test...", file=sys.stderr)
        urls = _fetch_parquet_files("google/fleurs", "ru_ru", "test")
        rows = _read_parquet_columns(urls, ["id", "audio", "raw_transcription"], tmp_dir)
        datasets_meta["fleurs_ru"] = _save_short_dataset(
            out, "fleurs_ru", rows, text_col="raw_transcription", id_col="id",
            count=n_short, seed=seed,
            meta={
                "source": "google/fleurs", "config": "ru_ru", "split": "test",
                "language": "ru", "kind": "short", "license": "CC-BY-4.0",
            },
        )
        del rows
        gc.collect()

        # 2. Golos 10h crowd test
        print("[2/7] Preparing Golos ru test (bond005/sberdevices_golos_10h_crowd)...", file=sys.stderr)
        urls = _fetch_parquet_files("bond005/sberdevices_golos_10h_crowd", "default", "test")
        rows = _read_parquet_columns(urls, ["audio", "transcription"], tmp_dir)
        datasets_meta["golos_ru"] = _save_short_dataset(
            out, "golos_ru", rows, text_col="transcription", id_col=None,
            count=n_short, seed=seed + 1,
            meta={
                "source": "bond005/sberdevices_golos_10h_crowd", "config": "default", "split": "test",
                "language": "ru", "kind": "short", "license": "CC-BY-4.0 / SberDevices Golos",
            },
        )
        del rows
        gc.collect()

        # 3. Russian long-form + silence_ru from bond005/rulibrispeech test
        print("[3/7] Preparing Russian long-form + silence_ru (bond005/rulibrispeech test)...", file=sys.stderr)
        urls = _fetch_parquet_files("bond005/rulibrispeech", "default", "test")
        rows = _read_parquet_columns(urls, ["audio", "transcription"], tmp_dir)
        ds_dir = out / "data" / "ru_long"
        ds_dir.mkdir(parents=True, exist_ok=True)
        ru_long_items: List[Dict[str, Any]] = []
        total_dur = 0.0
        for idx_clip, start_off in enumerate([0, 300, 650, 1000], start=1):
            audio, ref, used, dur = _build_concat_clip(rows, start_off, target_seconds=210.0, text_col="transcription")
            clip_id = f"rulibrispeech_test_{idx_clip}_off{start_off}"
            wav_path = ds_dir / f"{clip_id}.wav"
            bench.write_wav(wav_path, audio)
            total_dur += dur
            ru_long_items.append({
                "id": clip_id,
                "row_indices": used,
                "wav": str(wav_path.relative_to(out)),
                "duration": round(dur, 3),
                "ref": ref,
            })
        datasets_meta["ru_long"] = {
            "source": "bond005/rulibrispeech",
            "config": "default",
            "split": "test",
            "language": "ru",
            "kind": "long",
            "license": "LibriVox Public Domain (CC0) / Apache-2.0 dataset",
            "note": "4 contiguous sequential LibriVox audiobook blocks (~3.5-4 min each, 0.25s natural inter-utterance gaps)",
            "count": len(ru_long_items),
            "total_duration": round(total_dur, 2),
            "ids": [it["id"] for it in ru_long_items],
            "items": ru_long_items,
        }
        # Synthetic silence_ru: 60s speech + 300s silence + 60s speech (disjoint offsets 180 and 500)
        a_wav, a_txt, a_ids, _ = _build_concat_clip(rows, 180, target_seconds=60.0, text_col="transcription")
        b_wav, b_txt, b_ids, _ = _build_concat_clip(rows, 500, target_seconds=60.0, text_col="transcription")
        datasets_meta["silence_ru"] = _build_silence_fixture(
            out, "silence_ru", "ru",
            (a_wav, a_txt, a_ids), (b_wav, b_txt, b_ids),
            silence_seconds=300.0,
            source_desc="bond005/rulibrispeech test (60s + 300s silence + 60s)",
        )
        del rows
        gc.collect()

        # 4. LibriSpeech test-clean + silence_en
        print("[4/7] Preparing LibriSpeech test-clean + silence_en...", file=sys.stderr)
        urls = _fetch_parquet_files("openslr/librispeech_asr", "clean", "test")
        rows = _read_parquet_columns(urls, ["id", "audio", "text"], tmp_dir)
        datasets_meta["librispeech_clean"] = _save_short_dataset(
            out, "librispeech_clean", rows, text_col="text", id_col="id",
            count=n_short, seed=seed + 2,
            meta={
                "source": "openslr/librispeech_asr", "config": "clean", "split": "test",
                "language": "en", "kind": "short", "license": "CC-BY-4.0",
            },
        )
        # Pick unused consecutive rows for silence_en (60s + 300s + 60s)
        used_clean = set(it["row_index"] for it in datasets_meta["librispeech_clean"]["items"])
        unused_rows = [r for i, r in enumerate(rows) if i not in used_clean]
        a_wav, a_txt, a_ids, _ = _build_concat_clip(unused_rows, 0, target_seconds=60.0, text_col="text")
        b_wav, b_txt, b_ids, _ = _build_concat_clip(unused_rows, len(a_ids) + 5, target_seconds=60.0, text_col="text")
        datasets_meta["silence_en"] = _build_silence_fixture(
            out, "silence_en", "en",
            (a_wav, a_txt, [unused_rows[i]["id"] for i in a_ids]),
            (b_wav, b_txt, [unused_rows[i]["id"] for i in b_ids]),
            silence_seconds=300.0,
            source_desc="openslr/librispeech_asr clean test (60s + 300s silence + 60s)",
        )
        del rows, unused_rows
        gc.collect()

        # 5. LibriSpeech test-other
        print("[5/7] Preparing LibriSpeech test-other...", file=sys.stderr)
        urls = _fetch_parquet_files("openslr/librispeech_asr", "other", "test")
        rows = _read_parquet_columns(urls, ["id", "audio", "text"], tmp_dir)
        datasets_meta["librispeech_other"] = _save_short_dataset(
            out, "librispeech_other", rows, text_col="text", id_col="id",
            count=n_short, seed=seed + 3,
            meta={
                "source": "openslr/librispeech_asr", "config": "other", "split": "test",
                "language": "en", "kind": "short", "license": "CC-BY-4.0",
            },
        )
        del rows
        gc.collect()

        # 6. FLEURS en_us test
        print("[6/7] Preparing FLEURS en_us test...", file=sys.stderr)
        urls = _fetch_parquet_files("google/fleurs", "en_us", "test")
        rows = _read_parquet_columns(urls, ["id", "audio", "raw_transcription"], tmp_dir)
        datasets_meta["fleurs_en"] = _save_short_dataset(
            out, "fleurs_en", rows, text_col="raw_transcription", id_col="id",
            count=n_short, seed=seed + 4,
            meta={
                "source": "google/fleurs", "config": "en_us", "split": "test",
                "language": "en", "kind": "short", "license": "CC-BY-4.0",
            },
        )
        del rows
        gc.collect()

        # 7. English long-form: TED-LIUM long-form test (pick 4 talks closest to 3-7 min)
        print("[7/7] Preparing English long-form (distil-whisper/tedlium-long-form test)...", file=sys.stderr)
        urls = _fetch_parquet_files("distil-whisper/tedlium-long-form", "default", "test")
        rows = _read_parquet_columns(urls, ["speaker_id", "audio", "text"], tmp_dir)
        decoded_talks: List[Tuple[float, str, Any, str]] = []
        for idx_r, r in enumerate(rows):
            samples, dur = _resample_mono_16k(_extract_audio_bytes(r["audio"]))
            spk = str(r.get("speaker_id") or f"talk_{idx_r}")
            decoded_talks.append((dur, spk, samples, str(r["text"]).strip()))
        # Sort by duration and pick 4 shortest full talks (typically ~5-10 min each, authentic full-talk refs)
        decoded_talks.sort(key=lambda x: x[0])
        selected_talks = decoded_talks[:4]
        ds_dir = out / "data" / "en_long"
        ds_dir.mkdir(parents=True, exist_ok=True)
        en_long_items: List[Dict[str, Any]] = []
        total_dur = 0.0
        for dur, spk, samples, ref in selected_talks:
            safe_id = f"tedlium_{spk}".replace("/", "_")
            wav_path = ds_dir / f"{safe_id}.wav"
            bench.write_wav(wav_path, samples)
            total_dur += dur
            en_long_items.append({
                "id": safe_id,
                "speaker_id": spk,
                "wav": str(wav_path.relative_to(out)),
                "duration": round(dur, 3),
                "ref": ref,
            })
        datasets_meta["en_long"] = {
            "source": "distil-whisper/tedlium-long-form",
            "config": "default",
            "split": "test",
            "language": "en",
            "kind": "long",
            "license": "CC-BY-NC-ND-3.0 (TED-LIUM Release 3)",
            "note": "4 shortest full talks from TED-LIUM release3 test split",
            "count": len(en_long_items),
            "total_duration": round(total_dur, 2),
            "ids": [it["id"] for it in en_long_items],
            "items": en_long_items,
        }
        del rows, decoded_talks, selected_talks
        gc.collect()

    manifest = bench.build_public_manifest(seed=seed, datasets=datasets_meta)
    bench.save_manifest(out / "manifest.json", manifest)
    print("\nPrepared public manifest summary:", file=sys.stderr)
    for k, d in datasets_meta.items():
        cnt = d.get("count", 1)
        print(f"  {k:20s}: {cnt:4d} item(s), {d['total_duration']:7.1f}s ({d['language']})", file=sys.stderr)


def _read_wav_float32(path: Path) -> Any:
    import numpy as np
    import wave

    with wave.open(str(path), "rb") as wf:
        pcm = wf.readframes(wf.getnframes())
    return np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0


def _collect_versions() -> Dict[str, str]:
    import importlib.metadata as md

    pkgs = [
        "pywhispercpp", "mlx", "mlx-whisper", "mlx-audio",
        "torch", "torchaudio", "transformers", "onnxruntime",
        "onnx-asr", "sherpa-onnx", "jiwer", "whisper-normalizer",
    ]
    vers: Dict[str, str] = {"python": platform.python_version()}
    for p in pkgs:
        try:
            vers[p] = md.version(p)
        except md.PackageNotFoundError:
            vers[p] = "not installed"
    return vers


def cmd_eval_model(args: argparse.Namespace) -> None:
    """Evaluate a single model config across all datasets in an isolated process."""
    out = Path(args.out)
    manifest = bench.load_manifest(out / "manifest.json")
    cfg_name = args.config
    res_dir = out / "results"
    res_dir.mkdir(parents=True, exist_ok=True)
    res_path = res_dir / f"{cfg_name}.json"

    result: Dict[str, Any] = {
        "config": cfg_name,
        "meta": bench.CONFIGS[cfg_name],
        "english_normalizer": bench.english_normalizer_name(),
        "status": "ok",
        "error": None,
        "backend": None,
        "load_seconds": None,
        "peak_rss_mb": None,
        "peak_gpu_mb": None,
        "datasets": {},
        "silence": {},
    }

    try:
        loaded = bench.load_engine(cfg_name, in_process_whisper=True)
        result["backend"] = loaded.backend
        result["load_seconds"] = round(loaded.load_seconds, 3)
        print(f"[{cfg_name}] loaded on {loaded.backend} in {loaded.load_seconds:.2f}s", file=sys.stderr, flush=True)
    except Exception as exc:
        result["status"] = "load_failed"
        result["error"] = f"{type(exc).__name__}: {exc}"
        res_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"[{cfg_name}] LOAD FAILED: {result['error']}", file=sys.stderr, flush=True)
        return

    # Evaluate accuracy/speed datasets
    for ds_key in DATASET_ORDER:
        ds = manifest["datasets"][ds_key]
        lang = ds["language"]
        if not bench.config_supports_language(cfg_name, lang):
            result["datasets"][ds_key] = {"status": "unsupported_language", "language": lang}
            print(f"[{cfg_name}] {ds_key}: skipped (unsupported language {lang})", file=sys.stderr, flush=True)
            continue

        agg = {
            "ref_words": 0, "sub": 0, "del": 0, "ins": 0,
            "ref_chars": 0, "char_errors": 0,
            "decode_seconds": 0.0, "audio_seconds": 0.0, "items": 0,
        }
        hyps_text: List[str] = []
        t_ds = time.monotonic()
        errors_in_ds: List[str] = []
        for idx, item in enumerate(ds["items"]):
            wav = out / item["wav"]
            samples = _read_wav_float32(wav)
            try:
                hyp = bench.run_config(cfg_name, wav, samples, language=lang, loaded=loaded, raw_whisper=True)
            except Exception as exc:
                errors_in_ds.append(f"{item['id']}: {type(exc).__name__}: {exc}")
                continue
            hyps_text.append(hyp.text)
            s = bench.score_pair(item["ref"], hyp.text, language=lang)
            for k in ("ref_words", "sub", "del", "ins", "ref_chars", "char_errors"):
                agg[k] += s[k]
            agg["decode_seconds"] += hyp.seconds
            agg["audio_seconds"] += float(item["duration"])
            agg["items"] += 1
            if (idx + 1) % 50 == 0 or (ds["kind"] == "long"):
                print(
                    f"  [{cfg_name}] {ds_key}: {idx + 1}/{len(ds['items'])} "
                    f"({time.monotonic() - t_ds:.1f}s wall)",
                    file=sys.stderr, flush=True,
                )

        word_errs = agg["sub"] + agg["del"] + agg["ins"]
        punc = bench.detect_punctuation_and_case(hyps_text)
        result["datasets"][ds_key] = {
            "status": "ok" if not errors_in_ds else "partial_error",
            "errors": errors_in_ds[:5],
            "language": lang,
            "items": agg["items"],
            "ref_words": agg["ref_words"],
            "sub": agg["sub"],
            "del": agg["del"],
            "ins": agg["ins"],
            "wer": round(word_errs / agg["ref_words"], 4) if agg["ref_words"] else None,
            "cer": round(agg["char_errors"] / agg["ref_chars"], 4) if agg["ref_chars"] else None,
            "audio_seconds": round(agg["audio_seconds"], 2),
            "decode_seconds": round(agg["decode_seconds"], 2),
            "rtf": round(agg["decode_seconds"] / agg["audio_seconds"], 4) if agg["audio_seconds"] else None,
            "punctuation_case": punc,
        }
        print(
            f"[{cfg_name}] {ds_key}: WER={result['datasets'][ds_key]['wer']} "
            f"CER={result['datasets'][ds_key]['cer']} RTF={result['datasets'][ds_key]['rtf']}",
            file=sys.stderr, flush=True,
        )

    # Evaluate silence stability fixtures (ru and en)
    for sil_key in ("silence_ru", "silence_en"):
        sil = manifest["datasets"][sil_key]
        lang = sil["language"]
        if not bench.config_supports_language(cfg_name, lang):
            result["silence"][sil_key] = {"status": "unsupported_language", "language": lang}
            continue
        wav = out / sil["wav"]
        samples = _read_wav_float32(wav)
        try:
            hyp = bench.run_config(cfg_name, wav, samples, language=lang, loaded=loaded, raw_whisper=True)
            metrics = bench.silence_hallucination_metrics(
                hyp.segments,
                silence_start=float(sil["silence_start"]),
                silence_end=float(sil["silence_end"]),
                full_text=hyp.text,
                language=lang,
            )
            s = bench.score_pair(sil["ref"], hyp.text, language=lang)
            w_err = s["sub"] + s["del"] + s["ins"]
            entry: Dict[str, Any] = {
                "status": "ok",
                "decode_seconds": round(hyp.seconds, 2),
                "rtf": round(hyp.seconds / float(sil["total_duration"]), 4),
                "total_segments": len(hyp.segments),
                "wer_full": round(w_err / s["ref_words"], 4) if s["ref_words"] else None,
                **metrics,
            }
            # For whisper.cpp, also record Whispered's guarded app pipeline on the same file
            if bench.CONFIGS[cfg_name]["engine"] == "whisper":
                try:
                    guarded = bench.run_config(cfg_name, wav, samples, language=lang, loaded=None, raw_whisper=False)
                    g_metrics = bench.silence_hallucination_metrics(
                        guarded.segments,
                        silence_start=float(sil["silence_start"]),
                        silence_end=float(sil["silence_end"]),
                        full_text=guarded.text,
                        language=lang,
                    )
                    entry["app_guarded_pipeline"] = {
                        "decode_seconds": round(guarded.seconds, 2),
                        "total_segments": len(guarded.segments),
                        **g_metrics,
                    }
                except Exception as exc_g:
                    entry["app_guarded_pipeline"] = {"error": f"{type(exc_g).__name__}: {exc_g}"}
            result["silence"][sil_key] = entry
            print(
                f"[{cfg_name}] {sil_key}: segs_in_silence={metrics['segments_in_silence']} "
                f"max_repeat={metrics['max_consecutive_repeat']} rtf={entry['rtf']}",
                file=sys.stderr, flush=True,
            )
        except Exception as exc:
            result["silence"][sil_key] = {"status": "error", "error": f"{type(exc).__name__}: {exc}"}

    rss_mb = round(bench._peak_rss_bytes() / (1024 * 1024), 1)
    gpu_b = bench._gpu_peak_bytes(bench.CONFIGS[cfg_name]["engine"])
    result["peak_rss_mb"] = rss_mb
    result["peak_gpu_mb"] = round(gpu_b / (1024 * 1024), 1) if gpu_b is not None else None

    res_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        f"[{cfg_name}] DONE. peak_rss={rss_mb} MB, peak_gpu={result['peak_gpu_mb']} MB",
        file=sys.stderr, flush=True,
    )


def cmd_run_all(args: argparse.Namespace) -> None:
    out = Path(args.out)
    models = args.models.split(",") if args.models else BENCH_MODELS
    for cfg in models:
        res_path = out / "results" / f"{cfg}.json"
        if res_path.is_file() and not args.force:
            print(f"=== Skipping {cfg} (already exists: {res_path}) ===", file=sys.stderr)
            continue
        print(f"\n=== Running {cfg} in isolated subprocess ===", file=sys.stderr, flush=True)
        cmd = [sys.executable, str(Path(__file__).resolve()), "eval-model", "--config", cfg, "--out", str(out)]
        proc = subprocess.run(cmd)
        if proc.returncode != 0:
            print(f"!!! {cfg} exited with code {proc.returncode}", file=sys.stderr)


def _fmt_pct(val: Optional[float]) -> str:
    if val is None:
        return "—"
    return f"{val * 100:.2f}%"


def _fmt_num(val: Optional[float], digits: int = 3) -> str:
    if val is None:
        return "—"
    return f"{val:.{digits}f}"


def _avg_rtf(ds_map: Dict[str, Any]) -> Optional[float]:
    dec = sum(d.get("decode_seconds", 0.0) for d in ds_map.values() if d.get("status") == "ok")
    aud = sum(d.get("audio_seconds", 0.0) for d in ds_map.values() if d.get("status") == "ok")
    return round(dec / aud, 4) if aud > 0 else None


def _punct_summary(ds_map: Dict[str, Any]) -> str:
    p_vals = [d["punctuation_case"]["has_punctuation"] for d in ds_map.values() if d.get("status") == "ok" and "punctuation_case" in d]
    c_vals = [d["punctuation_case"]["has_casing"] for d in ds_map.values() if d.get("status") == "ok" and "punctuation_case" in d]
    if not p_vals:
        return "—"
    p = "да" if any(p_vals) else "нет"
    c = "да" if any(c_vals) else "нет"
    return f"пункт: {p}, рег: {c}"


def _silence_summary(sil_map: Dict[str, Any]) -> str:
    parts: List[str] = []
    for k, tag in (("silence_ru", "ru"), ("silence_en", "en")):
        s = sil_map.get(k)
        if not s or s.get("status") != "ok":
            continue
        segs = s.get("segments_in_silence")
        seg_str = str(segs) if segs is not None else "n/a"
        rep = s.get("max_consecutive_repeat", 0)
        parts.append(f"{tag}: {seg_str} сегм., повтор×{rep}")
    return "; ".join(parts) if parts else "—"


def cmd_report(args: argparse.Namespace) -> None:
    out = Path(args.out)
    manifest = bench.load_manifest(out / "manifest.json")
    versions = _collect_versions()

    models_data: Dict[str, Any] = {}
    for cfg in BENCH_MODELS:
        p = out / "results" / f"{cfg}.json"
        if p.is_file():
            models_data[cfg] = json.loads(p.read_text(encoding="utf-8"))

    scores_payload = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "machine": {
            "platform": platform.platform(),
            "processor": platform.processor(),
            "chip": subprocess.check_output(["sysctl", "-n", "machdep.cpu.brand_string"], text=True).strip()
            if sys.platform == "darwin" else platform.machine(),
            "ram_gb": round(
                int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True).strip()) / (1024**3), 1
            ) if sys.platform == "darwin" else None,
        },
        "versions": versions,
        "english_normalizer": bench.english_normalizer_name(),
        "seed": manifest["seed"],
        "models": models_data,
    }
    (out / "scores.json").write_text(
        json.dumps(scores_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    lines: List[str] = [
        "# Публичный бенчмарк ASR-движков (2026-12)",
        "",
        f"- **Железо**: {scores_payload['machine']['chip']}, {scores_payload['machine']['ram_gb']} ГБ RAM ({scores_payload['machine']['platform']})",
        f"- **Seed выборки**: `{manifest['seed']}` (полный список ID: `output/bench/asr_public/manifest.json`)",
        "- **Нормализация RU**: Whisper `BasicTextNormalizer` + `ё→е` + удаление междометий (`э`, `мм`, `хм`), суммарный WER/CER через `jiwer`.",
        f"- **Нормализация EN**: `{scores_payload['english_normalizer']}`, суммарный WER/CER через `jiwer`.",
        "",
        "## Сводная таблица WER, скорости, памяти и тишины",
        "",
        "| Модель | FLEURS ru | Golos ru | ru long | LS clean | LS other | FLEURS en | en long | RTF (общ.) | Загрузка | Память (RSS / GPU) | Пункт./регистр | Тишина (60+300+60 с) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|",
    ]

    for cfg in BENCH_MODELS:
        m = models_data.get(cfg)
        if not m:
            continue
        ds = m.get("datasets", {})
        wers = [_fmt_pct(ds.get(k, {}).get("wer")) for k in DATASET_ORDER]
        rtf = _fmt_num(_avg_rtf(ds), 4)
        load_s = f"{m['load_seconds']:.2f} с" if m.get("load_seconds") is not None else "—"
        rss = f"{m['peak_rss_mb']:.0f} МБ" if m.get("peak_rss_mb") is not None else "—"
        gpu = f" / {m['peak_gpu_mb']:.0f} МБ" if m.get("peak_gpu_mb") is not None else ""
        mem = f"{rss}{gpu}" if m.get("status") == "ok" else "—"
        pc = _punct_summary(ds)
        sil = _silence_summary(m.get("silence", {}))
        lines.append(
            f"| `{cfg}` | " + " | ".join(wers) + f" | {rtf} | {load_s} | {mem} | {pc} | {sil} |"
        )

    # CER table
    lines += [
        "",
        "## Сводная таблица CER",
        "",
        "| Модель | FLEURS ru | Golos ru | ru long | LS clean | LS other | FLEURS en | en long |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for cfg in BENCH_MODELS:
        m = models_data.get(cfg)
        if not m:
            continue
        ds = m.get("datasets", {})
        cers = [_fmt_pct(ds.get(k, {}).get("cer")) for k in DATASET_ORDER]
        lines.append(f"| `{cfg}` | " + " | ".join(cers) + " |")

    # Per-dataset RTF table
    lines += [
        "",
        "## RTF по наборам (ниже = быстрее)",
        "",
        "| Модель | Бэкенд | Long-form режим | FLEURS ru | Golos ru | ru long | LS clean | LS other | FLEURS en | en long |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for cfg in BENCH_MODELS:
        m = models_data.get(cfg)
        if not m:
            continue
        ds = m.get("datasets", {})
        rtfs = [_fmt_num(ds.get(k, {}).get("rtf"), 4) for k in DATASET_ORDER]
        backend = m.get("backend") or "—"
        lf = bench.CONFIGS[cfg].get("long_form", "—")
        lines.append(f"| `{cfg}` | {backend} | `{lf}` | " + " | ".join(rtfs) + " |")

    # Whisper MLX vs whisper.cpp Metal comparison
    lines += [
        "",
        "## Whisper: MLX против whisper.cpp (Metal)",
        "",
        "Параметры декодирования приведены к `transcriber.py`: `condition_on_previous_text=False` (аналог `no_context=True`), `no_speech_threshold=0.6` (`no_speech_thold=0.6`), `temperature=0.0`, язык передаётся явно (`ru`/`en`), `word_timestamps=False`. Отличие без точного аналога: в `whisper.cpp` по умолчанию включён `temperature_inc=0.2` (fallback по `entropy_thold=2.4`), тогда как в `mlx_whisper` передача скаляра `temperature=0.0` отключает перебор температур; также `compression_ratio_threshold=2.4` (gzip) против `entropy_thold=2.4` (энтропия Шеннона). На тесте тишины ниже указаны сырые прогоны движков без внешнего вырезателя пауз Whispered (для справки приведён и прогон с защитой приложения `long_pause` + `repetition_guard`).",
        "",
        "| Пара | Набор | whisper.cpp WER | MLX WER | Δ WER (MLX − cpp) | whisper.cpp RTF | MLX RTF |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for cpp_name, mlx_name, pair_label in [
        ("whisper-large-v3", "whisper-mlx-large-v3", "large-v3"),
        ("whisper-large-v3-turbo", "whisper-mlx-turbo", "large-v3-turbo"),
    ]:
        mc = models_data.get(cpp_name)
        mm = models_data.get(mlx_name)
        if not (mc and mm):
            continue
        for k in DATASET_ORDER:
            wc = mc.get("datasets", {}).get(k, {}).get("wer")
            wm = mm.get("datasets", {}).get(k, {}).get("wer")
            rc = mc.get("datasets", {}).get(k, {}).get("rtf")
            rm = mm.get("datasets", {}).get(k, {}).get("rtf")
            diff = f"{(wm - wc) * 100:+.2f} п.п." if (wc is not None and wm is not None) else "—"
            lines.append(
                f"| {pair_label} | {k} | {_fmt_pct(wc)} | {_fmt_pct(wm)} | {diff} | {_fmt_num(rc, 4)} | {_fmt_num(rm, 4)} |"
            )

    # Silence details
    lines += [
        "",
        "## Устойчивость на тишине (60 с речи + 300 с тишины + 60 с речи)",
        "",
        "| Модель | ru: сегм. в паузе | ru: слов в паузе | ru: макс. повтор | ru: WER всего файла | en: сегм. в паузе | en: слов в паузе | en: макс. повтор | en: WER всего файла | Примечание |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for cfg in BENCH_MODELS:
        m = models_data.get(cfg)
        if not m:
            continue
        sr = m.get("silence", {}).get("silence_ru", {})
        se = m.get("silence", {}).get("silence_en", {})
        note_parts: List[str] = []
        if sr.get("repeated_line"):
            note_parts.append(f"ru повтор: «{sr['repeated_line'][:40]}»")
        if se.get("repeated_line"):
            note_parts.append(f"en повтор: «{se['repeated_line'][:40]}»")
        if sr.get("app_guarded_pipeline"):
            g = sr["app_guarded_pipeline"]
            note_parts.append(f"app-guard ru: {g.get('segments_in_silence')} сегм., ×{g.get('max_consecutive_repeat')}")
        if se.get("app_guarded_pipeline"):
            g = se["app_guarded_pipeline"]
            note_parts.append(f"app-guard en: {g.get('segments_in_silence')} сегм., ×{g.get('max_consecutive_repeat')}")

        def _v(d: Dict[str, Any], k: str) -> str:
            if d.get("status") != "ok":
                return "—"
            val = d.get(k)
            return "n/a" if val is None else str(val)

        lines.append(
            f"| `{cfg}` | {_v(sr, 'segments_in_silence')} | {_v(sr, 'words_in_silence')} | {_v(sr, 'max_consecutive_repeat')} | {_fmt_pct(sr.get('wer_full'))} "
            f"| {_v(se, 'segments_in_silence')} | {_v(se, 'words_in_silence')} | {_v(se, 'max_consecutive_repeat')} | {_fmt_pct(se.get('wer_full'))} "
            f"| {'; '.join(note_parts) or '—'} |"
        )

    # Datasets & licenses
    lines += [
        "",
        "## Наборы данных и лицензии",
        "",
        "| Ключ | Источник | Split | Язык | Кол-во | Длительность | Лицензия |",
        "|---|---|---|---|---:|---:|---|",
    ]
    for k, d in manifest["datasets"].items():
        lines.append(
            f"| `{k}` | `{d.get('source', '—')}` | `{d.get('split', 'synthetic')}` | {d['language']} "
            f"| {d.get('count', 1)} | {d['total_duration']:.1f} с | {d.get('license', '—')} |"
        )

    # Library versions & failures
    lines += [
        "",
        "## Версии библиотек (.venv-bench)",
        "",
        ", ".join(f"`{k}=={v}`" for k, v in versions.items()),
        "",
        "## Что не удалось / ограничения",
        "",
    ]
    for cfg in BENCH_MODELS:
        m = models_data.get(cfg)
        if not m:
            lines.append(f"- `{cfg}`: не запускалась.")
        elif m.get("status") != "ok":
            err_one = " ".join(str(m.get("error") or "").split())
            extra = ""
            if cfg == "cohere-transcribe":
                extra = " Также модель не поддерживает русский язык (только 14 языков: ar, de, el, en, es, fr, it, ja, ko, nl, pl, pt, vi, zh; лицензия Apache 2.0)."
            lines.append(f"- `{cfg}`: не удалось загрузить официальные веса — `{err_one}`.{extra}")
        else:
            unsup = [k for k, v in m.get("datasets", {}).items() if v.get("status") == "unsupported_language"]
            if unsup:
                lines.append(f"- `{cfg}`: не поддерживает язык для наборов {', '.join(f'`{u}`' for u in unsup)}.")

    # Private run command
    lines += [
        "",
        "## Команда для приватного прогона на ваших записях",
        "",
        "```bash",
        ".venv-bench/bin/python tools/bench_asr_engines.py run \\",
        '    --fragment "frag1|/path/to/recording_1.m4a|auto|180" \\',
        '    --fragment "frag2|/path/to/recording_2.wav|0|180" \\',
        "    --configs whisper-large-v3,whisper-large-v3-turbo,whisper-mlx-large-v3,whisper-mlx-turbo,gigaam-v3-e2e-rnnt,gigaam-v4,qwen3-asr-1.7b,qwen3-asr-0.6b \\",
        "    --language ru \\",
        "    --out output/bench/private_run",
        "",
        ".venv-bench/bin/python tools/bench_asr_engines.py score --out output/bench/private_run",
        "```",
    ]

    report_text = "\n".join(lines) + "\n"
    (out / "report.md").write_text(report_text, encoding="utf-8")
    print(f"Wrote {out / 'report.md'} and {out / 'scores.json'}", file=sys.stderr)


def main(argv: Optional[List[str]] = None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    pr = sub.add_parser("prepare")
    pr.add_argument("--out", default="output/bench/asr_public")
    pr.add_argument("--seed", type=int, default=DEFAULT_SEED)
    pr.add_argument("--short-count", type=int, default=200)

    em = sub.add_parser("eval-model")
    em.add_argument("--config", required=True)
    em.add_argument("--out", default="output/bench/asr_public")

    ra = sub.add_parser("run-all")
    ra.add_argument("--out", default="output/bench/asr_public")
    ra.add_argument("--models", help="comma-separated list of configs")
    ra.add_argument("--force", action="store_true")

    rp = sub.add_parser("report")
    rp.add_argument("--out", default="output/bench/asr_public")

    args = p.parse_args(argv)
    {
        "prepare": cmd_prepare,
        "eval-model": cmd_eval_model,
        "run-all": cmd_run_all,
        "report": cmd_report,
    }[args.cmd](args)


if __name__ == "__main__":
    main()
