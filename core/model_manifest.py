"""
Whispered – Model Manifest
Versioned registry of all binary assets the application downloads.

Rules:
- All URLs must point to an immutable revision (commit SHA or tagged blob),
  not to a mutable "main" branch pointer.
- sha256 is a lowercase hex string of the full file hash.
- size_bytes is the uncompressed file size in bytes.
- filename is the local storage name (without directory).

Adding a new model:
1. Download the file once, compute sha256 and size.
2. Pin the URL to a commit SHA.
3. Add a ModelEntry here.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class ModelEntry:
    """Descriptor for a single downloadable binary asset."""

    key: str
    """Short identifier used by callers (e.g. 'whisper-tiny')."""

    url: str
    """Immutable download URL (must contain a commit SHA or digest)."""

    size_bytes: int
    """Expected file size in bytes; 0 means unknown (size check skipped)."""

    sha256: str
    """Expected SHA-256 hex digest; empty string means verification skipped."""

    license: str
    """SPDX identifier or short description of the distribution license."""

    filename: str
    """Local filename to store the asset under (without directory path)."""

    extra: dict = field(default_factory=dict, compare=False)
    """Optional metadata (e.g. source repo, architecture)."""


# ---------------------------------------------------------------------------
# Whisper / faster-whisper GGML models (downloaded by the app on first use)
# ---------------------------------------------------------------------------
# NOTE: sha256 and size_bytes come from the pinned commit's LFS metadata.
# An entry with an empty sha256 or size_bytes=0 makes ModelRepository skip
# that check and emit a warning.
# ---------------------------------------------------------------------------

VAD_MODEL_KEY = "vad-silero"

MANIFEST: dict[str, ModelEntry] = {
    VAD_MODEL_KEY: ModelEntry(
        key=VAD_MODEL_KEY,
        url=(
            "https://huggingface.co/ggml-org/whisper-vad/resolve/"
            "e5614ed76a5dd4b03fad5068c89efcd2617a9d1e/ggml-silero-v5.1.2.bin"
        ),
        size_bytes=885_098,
        sha256="29940d98d42b91fbd05ce489f3ecf7c72f0a42f027e4875919a28fb4c04ea2cf",
        license="MIT",
        filename="ggml-silero-v5.1.2.bin",
    ),
    # Whisper GGML models served by ggerganov/whisper.cpp on Hugging Face.
    # Pinned to commit 5359861c (main on 2026-10-09); sizes and sha256 are
    # the LFS metadata of that commit (tiny, large-v3-turbo and its q5_0/q8_0 re-hashed locally).
    "whisper-tiny": ModelEntry(
        key="whisper-tiny",
        url=(
            "https://huggingface.co/ggerganov/whisper.cpp/resolve/"
            "5359861c739e955e79d9a303bcbc70fb988958b1/ggml-tiny.bin"
        ),
        size_bytes=77_691_713,
        sha256="be07e048e1e599ad46341c8d2a135645097a538221678b7acdd1b1919c6e1b21",
        license="MIT",
        filename="ggml-tiny.bin",
    ),
    "whisper-tiny-en": ModelEntry(
        key="whisper-tiny-en",
        url=(
            "https://huggingface.co/ggerganov/whisper.cpp/resolve/"
            "5359861c739e955e79d9a303bcbc70fb988958b1/ggml-tiny.en.bin"
        ),
        size_bytes=77_704_715,
        sha256="921e4cf8686fdd993dcd081a5da5b6c365bfde1162e72b08d75ac75289920b1f",
        license="MIT",
        filename="ggml-tiny.en.bin",
    ),
    "whisper-base": ModelEntry(
        key="whisper-base",
        url=(
            "https://huggingface.co/ggerganov/whisper.cpp/resolve/"
            "5359861c739e955e79d9a303bcbc70fb988958b1/ggml-base.bin"
        ),
        size_bytes=147_951_465,
        sha256="60ed5bc3dd14eea856493d334349b405782ddcaf0028d4b5df4088345fba2efe",
        license="MIT",
        filename="ggml-base.bin",
    ),
    "whisper-base-en": ModelEntry(
        key="whisper-base-en",
        url=(
            "https://huggingface.co/ggerganov/whisper.cpp/resolve/"
            "5359861c739e955e79d9a303bcbc70fb988958b1/ggml-base.en.bin"
        ),
        size_bytes=147_964_211,
        sha256="a03779c86df3323075f5e796cb2ce5029f00ec8869eee3fdfb897afe36c6d002",
        license="MIT",
        filename="ggml-base.en.bin",
    ),
    "whisper-small": ModelEntry(
        key="whisper-small",
        url=(
            "https://huggingface.co/ggerganov/whisper.cpp/resolve/"
            "5359861c739e955e79d9a303bcbc70fb988958b1/ggml-small.bin"
        ),
        size_bytes=487_601_967,
        sha256="1be3a9b2063867b937e64e2ec7483364a79917e157fa98c5d94b5c1fffea987b",
        license="MIT",
        filename="ggml-small.bin",
    ),
    "whisper-small-en": ModelEntry(
        key="whisper-small-en",
        url=(
            "https://huggingface.co/ggerganov/whisper.cpp/resolve/"
            "5359861c739e955e79d9a303bcbc70fb988958b1/ggml-small.en.bin"
        ),
        size_bytes=487_614_201,
        sha256="c6138d6d58ecc8322097e0f987c32f1be8bb0a18532a3f88f734d1bbf9c41e5d",
        license="MIT",
        filename="ggml-small.en.bin",
    ),
    "whisper-medium": ModelEntry(
        key="whisper-medium",
        url=(
            "https://huggingface.co/ggerganov/whisper.cpp/resolve/"
            "5359861c739e955e79d9a303bcbc70fb988958b1/ggml-medium.bin"
        ),
        size_bytes=1_533_763_059,
        sha256="6c14d5adee5f86394037b4e4e8b59f1673b6cee10e3cf0b11bbdbee79c156208",
        license="MIT",
        filename="ggml-medium.bin",
    ),
    "whisper-medium-en": ModelEntry(
        key="whisper-medium-en",
        url=(
            "https://huggingface.co/ggerganov/whisper.cpp/resolve/"
            "5359861c739e955e79d9a303bcbc70fb988958b1/ggml-medium.en.bin"
        ),
        size_bytes=1_533_774_781,
        sha256="cc37e93478338ec7700281a7ac30a10128929eb8f427dda2e865faa8f6da4356",
        license="MIT",
        filename="ggml-medium.en.bin",
    ),
    "whisper-large-v3": ModelEntry(
        key="whisper-large-v3",
        url=(
            "https://huggingface.co/ggerganov/whisper.cpp/resolve/"
            "5359861c739e955e79d9a303bcbc70fb988958b1/ggml-large-v3.bin"
        ),
        size_bytes=3_095_033_483,
        sha256="64d182b440b98d5203c4f9bd541544d84c605196c4f7b845dfa11fb23594d1e2",
        license="MIT",
        filename="ggml-large-v3.bin",
    ),
    "whisper-large-v3-turbo": ModelEntry(
        key="whisper-large-v3-turbo",
        url=(
            "https://huggingface.co/ggerganov/whisper.cpp/resolve/"
            "5359861c739e955e79d9a303bcbc70fb988958b1/ggml-large-v3-turbo.bin"
        ),
        size_bytes=1_624_555_275,
        sha256="1fc70f774d38eb169993ac391eea357ef47c88757ef72ee5943879b7e8e2bc69",
        license="MIT",
        filename="ggml-large-v3-turbo.bin",
    ),
    "whisper-large-v3-turbo-q5_0": ModelEntry(
        key="whisper-large-v3-turbo-q5_0",
        url=(
            "https://huggingface.co/ggerganov/whisper.cpp/resolve/"
            "5359861c739e955e79d9a303bcbc70fb988958b1/ggml-large-v3-turbo-q5_0.bin"
        ),
        size_bytes=574_041_195,
        sha256="394221709cd5ad1f40c46e6031ca61bce88931e6e088c188294c6d5a55ffa7e2",
        license="MIT",
        filename="ggml-large-v3-turbo-q5_0.bin",
    ),
    "whisper-large-v3-turbo-q8_0": ModelEntry(
        key="whisper-large-v3-turbo-q8_0",
        url=(
            "https://huggingface.co/ggerganov/whisper.cpp/resolve/"
            "5359861c739e955e79d9a303bcbc70fb988958b1/ggml-large-v3-turbo-q8_0.bin"
        ),
        size_bytes=874_188_075,
        sha256="317eb69c11673c9de1e1f0d459b253999804ec71ac4c23c17ecf5fbe24e259a1",
        license="MIT",
        filename="ggml-large-v3-turbo-q8_0.bin",
    ),
    # Speaker diarization (diarizer.py, sherpa-onnx). Public, ungated ONNX
    # exports by the sherpa-onnx author; the same files as the k2-fsa
    # GitHub release assets (sha256 checked against both).
    "diarization-segmentation": ModelEntry(
        key="diarization-segmentation",
        url=(
            "https://huggingface.co/csukuangfj/sherpa-onnx-pyannote-segmentation-3-0/resolve/"
            "9403a6902bb58e3d5ae8c7e77c3422de279db2e0/model.onnx"
        ),
        size_bytes=5_992_913,
        sha256="220ad67ca923bef2fa91f2390c786097bf305bceb5e261d4af67b38e938e1079",
        license="MIT",
        filename="diarization-pyannote-segmentation-3.0.onnx",
        extra={"source": "pyannote/segmentation-3.0"},
    ),
    "diarization-embedding": ModelEntry(
        key="diarization-embedding",
        url=(
            "https://huggingface.co/csukuangfj/speaker-embedding-models/resolve/"
            "0743f301363dec56491a490f6d6cbc9d67f9a3bf/nemo_en_titanet_small.onnx"
        ),
        size_bytes=40_257_283,
        sha256="ad4a1802485d8b34c722d2a9d04249662f2ece5d28a7a039063ca22f515a789e",
        license="CC-BY-4.0",
        filename="diarization-nemo-titanet-small.onnx",
        extra={"source": "nvidia/speakerverification_titanet_small"},
    ),
    # -----------------------------------------------------------------------
    # GigaAM v4 E2E RNN-T ONNX (istupakov/gigaam-v4-onnx, MIT, derived from
    # ai-sage/GigaAM-v4 MIT) + Silero VAD ONNX for long-form windowing.
    # Runs on onnxruntime (already bundled) with zero PyTorch dependency.
    # -----------------------------------------------------------------------
    "gigaam-v4-config": ModelEntry(
        key="gigaam-v4-config",
        url=(
            "https://huggingface.co/istupakov/gigaam-v4-onnx/resolve/"
            "a1aca9f54f4e6bb5703836d8978548e2fdab1583/config.json"
        ),
        size_bytes=136,
        sha256="b59c9ed104261ee91ae634e545cded67dd351c9cb80613b54d1fcdd7965eb1a3",
        license="MIT",
        filename="gigaam-v4-onnx/config.json",
        extra={"source": "ai-sage/GigaAM-v4", "repo": "istupakov/gigaam-v4-onnx"},
    ),
    "gigaam-v4-vocab": ModelEntry(
        key="gigaam-v4-vocab",
        url=(
            "https://huggingface.co/istupakov/gigaam-v4-onnx/resolve/"
            "a1aca9f54f4e6bb5703836d8978548e2fdab1583/v4_rnnt_e2e_vocab.txt"
        ),
        size_bytes=9_982,
        sha256="4af4f59269ff664ea6a55838b12fa0cb5e07bd5e019202b4d38b3fbc9275e923",
        license="MIT",
        filename="gigaam-v4-onnx/v4_rnnt_e2e_vocab.txt",
        extra={"source": "ai-sage/GigaAM-v4", "repo": "istupakov/gigaam-v4-onnx"},
    ),
    "gigaam-v4-encoder": ModelEntry(
        key="gigaam-v4-encoder",
        url=(
            "https://huggingface.co/istupakov/gigaam-v4-onnx/resolve/"
            "a1aca9f54f4e6bb5703836d8978548e2fdab1583/v4_rnnt_encoder.onnx"
        ),
        size_bytes=939_673_492,
        sha256="3dce39d09c3a79ab0843b27fd9d413c85dd68ab3670104e539be34631ce7c8ca",
        license="MIT",
        filename="gigaam-v4-onnx/v4_rnnt_encoder.onnx",
        extra={"source": "ai-sage/GigaAM-v4", "repo": "istupakov/gigaam-v4-onnx"},
    ),
    "gigaam-v4-decoder": ModelEntry(
        key="gigaam-v4-decoder",
        url=(
            "https://huggingface.co/istupakov/gigaam-v4-onnx/resolve/"
            "a1aca9f54f4e6bb5703836d8978548e2fdab1583/v4_rnnt_e2e_decoder.onnx"
        ),
        size_bytes=4_602_041,
        sha256="96f20b9d08dc73cade6fff548d430a531927fb427ed630a8fbf5d6cfc5256852",
        license="MIT",
        filename="gigaam-v4-onnx/v4_rnnt_e2e_decoder.onnx",
        extra={"source": "ai-sage/GigaAM-v4", "repo": "istupakov/gigaam-v4-onnx"},
    ),
    "gigaam-v4-joint": ModelEntry(
        key="gigaam-v4-joint",
        url=(
            "https://huggingface.co/istupakov/gigaam-v4-onnx/resolve/"
            "a1aca9f54f4e6bb5703836d8978548e2fdab1583/v4_rnnt_e2e_joint.onnx"
        ),
        size_bytes=2_713_303,
        sha256="9e7bc2bd45894466793dfae330a332b9cd1b8ec4ba00b270fe3cc2d71bbf7d55",
        license="MIT",
        filename="gigaam-v4-onnx/v4_rnnt_e2e_joint.onnx",
        extra={"source": "ai-sage/GigaAM-v4", "repo": "istupakov/gigaam-v4-onnx"},
    ),
    "silero-vad-onnx": ModelEntry(
        key="silero-vad-onnx",
        url=(
            "https://huggingface.co/istupakov/silero-vad-onnx/resolve/"
            "b3e3ee3cce4c11ceb63b1a0b229d916069c1ddf6/silero_vad.onnx"
        ),
        size_bytes=2_327_524,
        sha256="1a153a22f4509e292a94e67d6f9b85e8deb25b4988682b7e174c65279d8788e3",
        license="MIT",
        filename="silero_vad.onnx",
        extra={"source": "snakers4/silero-vad", "repo": "istupakov/silero-vad-onnx"},
    ),
}

GIGAAM_V4_BUNDLE_KEYS: tuple[str, ...] = (
    "gigaam-v4-config",
    "gigaam-v4-vocab",
    "gigaam-v4-encoder",
    "gigaam-v4-decoder",
    "gigaam-v4-joint",
    "silero-vad-onnx",
)

def whisper_entry(model_name: str) -> "ModelEntry | None":
    """The manifest entry for whisper model *model_name* (``"tiny"``,
    ``"large-v3-turbo-q8_0"``…), matched by its ``ggml-<name>.bin`` file."""
    filename = f"ggml-{model_name}.bin"
    return next((e for e in MANIFEST.values() if e.key.startswith("whisper-") and e.filename == filename), None)


def gigaam_v4_entries() -> list[ModelEntry]:
    """Return the manifest entries for the GigaAM v4 E2E RNN-T ONNX bundle."""
    return [MANIFEST[k] for k in GIGAAM_V4_BUNDLE_KEYS if k in MANIFEST]


def gigaam_v4_dir_name() -> str:
    """Subdirectory name inside ``models_dir`` for GigaAM v4 ONNX weights."""
    return "gigaam-v4-onnx"
