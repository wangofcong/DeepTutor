"""OpenAI-compatible transcription server backed by FunASR SenseVoiceSmall.

DeepTutor (and any other OpenAI-compatible client) sends multipart audio to
``POST /v1/audio/transcriptions``.  FunASR only accepts local audio paths, so
every upload is first normalized to 16 kHz mono PCM WAV with FFmpeg.  That also
lets the endpoint accept the WebM/Opus recordings produced by browser
MediaRecorder without requiring the client to convert them.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import wave
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import PlainTextResponse

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("sensevoice")

MODEL_ID = os.getenv("SENSEVOICE_MODEL_ID", "iic/SenseVoiceSmall")
VAD_ID = os.getenv("SENSEVOICE_VAD_ID", "iic/speech_fsmn_vad_zh-cn-16k-common-pytorch")
CACHE_DIR = Path(os.getenv("MODELSCOPE_CACHE", "/models"))
MODEL_NAME = os.getenv("SENSEVOICE_MODEL_NAME", "SenseVoiceSmall")
DEVICE = os.getenv("SENSEVOICE_DEVICE", "cpu")
THREADS = int(os.getenv("SENSEVOICE_THREADS", "4"))
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "50"))
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024

_MODEL: Any = None
_MODEL_LOCK = threading.Lock()
_INFER_LOCK = threading.Lock()


def _model_paths() -> dict[str, str]:
    """Return the paths frozen into the image at build time.

    Keeping the resolved paths in a small JSON file avoids depending on
    ModelScope's cache layout and lets the container start without network
    access.
    """
    manifest = CACHE_DIR / "model_paths.json"
    if manifest.exists():
        paths = json.loads(manifest.read_text(encoding="utf-8"))
        if MODEL_ID in paths and VAD_ID in paths:
            return paths
    # Development fallback: download on first start if the image was built
    # without the pre-download layer.
    from modelscope import snapshot_download

    paths = {
        model_id: snapshot_download(model_id, cache_dir=str(CACHE_DIR))
        for model_id in (MODEL_ID, VAD_ID)
    }
    manifest.write_text(json.dumps(paths), encoding="utf-8")
    return paths


def _load_model() -> Any:
    global _MODEL
    if _MODEL is not None:
        return _MODEL
    with _MODEL_LOCK:
        if _MODEL is not None:
            return _MODEL
        from funasr import AutoModel

        paths = _model_paths()
        logger.info(
            "loading %s device=%s threads=%d model=%s vad=%s",
            MODEL_NAME,
            DEVICE,
            THREADS,
            paths[MODEL_ID],
            paths[VAD_ID],
        )
        _MODEL = AutoModel(
            model=paths[MODEL_ID],
            vad_model=paths[VAD_ID],
            vad_kwargs={"max_single_segment_time": 30000},
            device=DEVICE,
            ncpu=THREADS,
            disable_update=True,
        )
        logger.info("%s ready", MODEL_NAME)
        return _MODEL


@asynccontextmanager
async def lifespan(_: FastAPI):
    # Load eagerly so the health check only passes once the first request can
    # actually be served.
    await asyncio.to_thread(_load_model)
    yield


app = FastAPI(
    title="SenseVoice OpenAI-compatible STT",
    version="1.0.0",
    lifespan=lifespan,
)


def _normalize_language(value: str | None) -> str:
    """Map OpenAI language codes onto SenseVoice's supported set."""
    language = (value or "auto").strip().lower().replace("_", "-")
    if language.startswith("zh"):
        return "zh"
    if language.startswith("en"):
        return "en"
    if language.startswith(("yue", "cantonese")):
        return "yue"
    if language.startswith("ja"):
        return "ja"
    if language.startswith("ko"):
        return "ko"
    return language if language in {"auto", "zh", "en", "yue", "ja", "ko"} else "auto"


def _to_wav16k(data: bytes, suffix: str) -> Path:
    """Decode any uploaded container to 16 kHz mono PCM WAV."""
    with tempfile.TemporaryDirectory(prefix="sensevoice-") as directory:
        source = Path(directory) / f"input{suffix}"
        target = Path(directory) / "output.wav"
        source.write_bytes(data)
        command = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-y",
            "-i",
            str(source),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            str(target),
        ]
        try:
            process = subprocess.run(
                command,
                capture_output=True,
                timeout=120,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ValueError("audio conversion timed out") from exc
        if process.returncode != 0 or not target.exists():
            detail = process.stderr.decode(errors="replace").strip()[:300]
            raise ValueError(detail or "FFmpeg could not decode the upload")
        # Copy out of the temporary directory before it is removed.
        descriptor, name = tempfile.mkstemp(prefix="sensevoice-", suffix=".wav")
        os.close(descriptor)
        permanent = Path(name)
        permanent.write_bytes(target.read_bytes())
        return permanent


def _wav_duration(path: Path) -> float:
    try:
        with wave.open(str(path), "rb") as handle:
            rate = handle.getframerate()
            return round(handle.getnframes() / rate, 3) if rate else 0.0
    except (wave.Error, OSError):
        return 0.0


def _transcribe(path: Path, language: str) -> tuple[str, str]:
    try:
        from funasr.utils.postprocess_utils import rich_transcription_postprocess
    except ImportError:  # Older FunASR releases keep the raw tag text.
        def rich_transcription_postprocess(value: str) -> str:
            return value

    model = _load_model()
    normalized = _normalize_language(language)
    # SenseVoice is not re-entrant; one inference at a time keeps CPU usage
    # predictable and avoids sharing decoder state across requests.
    with _INFER_LOCK:
        result = model.generate(
            input=str(path),
            cache={},
            language=normalized,
            use_itn=True,
            batch_size_s=60,
            merge_vad=True,
            merge_length_s=15,
        )
    raw = result[0].get("text", "") if result else ""
    text = rich_transcription_postprocess(raw)
    # rich_transcription_postprocess normally removes all <|...|> markers;
    # strip leftovers from older FunASR versions.
    text = re.sub(r"<\|[^|]*\|>", "", text).strip()
    return text, normalized


@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "model": MODEL_NAME, "loaded": _MODEL is not None}


@app.get("/v1/models")
def models() -> dict[str, Any]:
    return {
        "object": "list",
        "data": [
            {
                "id": MODEL_NAME,
                "object": "model",
                "created": 0,
                "owned_by": "local",
            }
        ],
    }


@app.post("/v1/audio/transcriptions")
async def transcriptions(
    file: UploadFile = File(...),
    model: str = Form(default=MODEL_NAME),
    language: str = Form(default="auto"),
    response_format: str = Form(default="json"),
    prompt: str = Form(default=""),  # accepted for OpenAI compatibility, unused
    temperature: float = Form(default=0.0),  # accepted for compatibility, unused
):
    del model, prompt, temperature  # SenseVoice has no prompt/temperature knobs.
    audio = await file.read()
    if not audio:
        raise HTTPException(status_code=400, detail="Empty audio upload.")
    if len(audio) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Audio exceeds the {MAX_UPLOAD_MB} MB upload limit.",
        )

    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in {
        ".wav",
        ".webm",
        ".mp3",
        ".m4a",
        ".mp4",
        ".ogg",
        ".oga",
        ".opus",
        ".flac",
        ".aac",
    }:
        suffix = ".bin"

    wav_path: Path | None = None
    try:
        wav_path = await asyncio.to_thread(_to_wav16k, audio, suffix)
        text, detected_language = await asyncio.to_thread(_transcribe, wav_path, language)
        duration = _wav_duration(wav_path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        if wav_path is not None:
            wav_path.unlink(missing_ok=True)

    fmt = (response_format or "json").strip().lower()
    if fmt == "text":
        return PlainTextResponse(text)
    if fmt == "verbose_json":
        return {
            "task": "transcribe",
            "language": detected_language,
            "duration": duration,
            "text": text,
            "segments": [
                {
                    "id": 0,
                    "seek": 0,
                    "start": 0.0,
                    "end": duration,
                    "text": text,
                    "tokens": [],
                    "temperature": 0.0,
                    "avg_logprob": 0.0,
                    "compression_ratio": 0.0,
                    "no_speech_prob": 0.0,
                }
            ],
        }
    if fmt in {"json", ""}:
        return {"text": text}
    raise HTTPException(
        status_code=400,
        detail=f"Unsupported response_format: {response_format}",
    )
