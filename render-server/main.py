from __future__ import annotations

import base64
import binascii
from contextlib import contextmanager
import os
import re
import secrets
import shutil
import sqlite3
import json
import logging
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Annotated

from fastapi import BackgroundTasks, FastAPI, File, Form, Header, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from image_engine import IMAGE_OUTPUT_DIR, active_image_engine_status, diagnose_huggingface_image_space, generate_image, image_engine_status, huggingface_image_engine_status
from video_engine import WAN_OUTPUT_DIR, generate_wan_video, validate_mp4_output, validate_reference_image, video_engine_status
from agnes_video import check_agnes_connection, generate_agnes_video
from story_engine import generate_story_plan, story_engine_status

logger = logging.getLogger(__name__)

APP_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = Path(os.getenv("RENDER_OUTPUT_DIR", str(APP_DIR / "outputs"))).resolve()
API_TOKEN = os.getenv("ESTUDIO_RENDER_TOKEN", "").strip()
FFMPEG = os.getenv("FFMPEG_PATH", "ffmpeg")
FFPROBE = os.getenv("FFPROBE_PATH", "ffprobe")
PIPER = os.getenv("PIPER_PATH", "piper")
PIPER_VOICES_DIR = Path(os.getenv("PIPER_VOICES_DIR", str(APP_DIR / "voices"))).resolve()
MAX_TTS_CHARACTERS = int(os.getenv("MAX_TTS_CHARACTERS", "6000"))
MAX_CLIPS = int(os.getenv("MAX_CLIPS", "160"))
MAX_CLIP_BYTES = int(os.getenv("MAX_CLIP_BYTES", str(500 * 1024 * 1024)))
ALLOWED_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm"}
ALLOWED_AUDIO_EXTENSIONS = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"}

app = FastAPI(title="Estúdio 2D Render Server", version="1.1.0")
_allowed_origins = [origin.strip() for origin in os.getenv("ESTUDIO_ALLOWED_ORIGINS", "*").split(",") if origin.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins or ["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept", "X-Story-API-Key"],
)

generation_jobs: dict[str, dict[str, object]] = {}
generation_jobs_lock = threading.Lock()
generation_download_tokens: dict[str, tuple[str, float]] = {}
MAX_ACTIVE_IMAGE_JOBS = max(1, int(os.getenv("MAX_ACTIVE_IMAGE_JOBS", "1")))
JOB_RETENTION_SECONDS = max(3600, int(os.getenv("JOB_RETENTION_SECONDS", "86400")))
GENERATION_DOWNLOAD_TTL_SECONDS = max(3600, int(os.getenv("GENERATION_DOWNLOAD_TTL_SECONDS", "604800")))
GENERATION_STATE_DB = Path(os.getenv("GENERATION_STATE_DB", str(OUTPUT_DIR / "generation_state.sqlite3"))).resolve()


@contextmanager
def _state_connection():
    GENERATION_STATE_DB.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(GENERATION_STATE_DB, timeout=10)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        with connection:
            yield connection
    finally:
        connection.close()


def persist_generation_job(job_id: str) -> None:
    with generation_jobs_lock:
        job = generation_jobs.get(job_id)
        snapshot = dict(job) if job is not None else None
    if snapshot is None:
        return
    with _state_connection() as connection:
        connection.execute(
            "INSERT INTO generation_jobs(job_id, payload) VALUES (?, ?) "
            "ON CONFLICT(job_id) DO UPDATE SET payload=excluded.payload",
            (job_id, json.dumps(snapshot)),
        )


def persist_download_grant(filename: str) -> None:
    with generation_jobs_lock:
        grant = generation_download_tokens.get(filename)
    if grant is None:
        return
    with _state_connection() as connection:
        connection.execute(
            "INSERT INTO generation_download_tokens(filename, token, expires_at) VALUES (?, ?, ?) "
            "ON CONFLICT(filename) DO UPDATE SET token=excluded.token, expires_at=excluded.expires_at",
            (filename, grant[0], grant[1]),
        )


def initialize_generation_state() -> None:
    now = time.time()
    with _state_connection() as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS generation_jobs (job_id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS generation_download_tokens "
            "(filename TEXT PRIMARY KEY, token TEXT NOT NULL, expires_at REAL NOT NULL)"
        )
        stale_job_ids: list[str] = []
        for job_id, payload in connection.execute("SELECT job_id, payload FROM generation_jobs").fetchall():
            try:
                job = json.loads(payload)
                if not isinstance(job, dict):
                    stale_job_ids.append(job_id)
                    continue
                created_at = float(job.get("created_at", now))
                if now - created_at > JOB_RETENTION_SECONDS:
                    stale_job_ids.append(job_id)
                    continue
                if job.get("status") in {"queued", "running"}:
                    job.update({
                        "status": "failed",
                        "progress": 0.0,
                        "message": "O servidor reiniciou antes de concluir esta tarefa. Inicie uma nova geração.",
                        "error": "generation_interrupted_by_server_restart",
                    })
                    connection.execute(
                        "UPDATE generation_jobs SET payload=? WHERE job_id=?",
                        (json.dumps(job), job_id),
                    )
                generation_jobs[job_id] = job
            except (TypeError, ValueError, json.JSONDecodeError):
                stale_job_ids.append(job_id)
        if stale_job_ids:
            connection.executemany(
                "DELETE FROM generation_jobs WHERE job_id=?",
                [(job_id,) for job_id in stale_job_ids],
            )
        for filename, token, expires_at in connection.execute(
            "SELECT filename, token, expires_at FROM generation_download_tokens WHERE expires_at >= ?",
            (now,),
        ):
            generation_download_tokens[filename] = (token, float(expires_at))
        connection.execute("DELETE FROM generation_download_tokens WHERE expires_at < ?", (now,))


def prune_generation_state() -> None:
    now = time.time()
    active_timeout_seconds = max(900, int(os.getenv("ACTIVE_JOB_TIMEOUT_SECONDS", "2700")))
    timed_out_jobs: list[str] = []
    with generation_jobs_lock:
        for job_id, job in generation_jobs.items():
            if job.get("status") not in {"queued", "running"}:
                continue
            created_at = float(job.get("created_at", now))
            if now - created_at > active_timeout_seconds:
                job.update({
                    "status": "failed",
                    "progress": 0.0,
                    "message": "A tarefa demorou mais que o limite de segurança e foi liberada. Inicie uma nova geração.",
                    "error": "generation_job_timeout",
                })
                timed_out_jobs.append(job_id)
        expired_jobs = [
            job_id for job_id, job in generation_jobs.items()
            if job.get("status") in {"completed", "failed", "cancelled"}
            and now - float(job.get("created_at", now)) > JOB_RETENTION_SECONDS
        ]
        for job_id in expired_jobs:
            generation_jobs.pop(job_id, None)
        expired_tokens = [name for name, grant in generation_download_tokens.items() if grant[1] < now]
        for name in expired_tokens:
            generation_download_tokens.pop(name, None)
    if timed_out_jobs or expired_jobs or expired_tokens:
        with _state_connection() as connection:
            for job_id in timed_out_jobs:
                with generation_jobs_lock:
                    snapshot = dict(generation_jobs[job_id])
                connection.execute(
                    "UPDATE generation_jobs SET payload=? WHERE job_id=?",
                    (json.dumps(snapshot), job_id),
                )
            if expired_jobs:
                connection.executemany("DELETE FROM generation_jobs WHERE job_id=?", [(job_id,) for job_id in expired_jobs])
            if expired_tokens:
                connection.executemany("DELETE FROM generation_download_tokens WHERE filename=?", [(name,) for name in expired_tokens])


initialize_generation_state()


class StoryGenerationRequest(BaseModel):
    idea: str = Field(min_length=1, max_length=700)
    genre: str = Field(min_length=1, max_length=40)
    duration: str = Field(min_length=1, max_length=40)
    character: str = Field(default="Personagem principal a definir", max_length=3000)


class ImageGenerationRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    prompt: str = Field(min_length=1, max_length=12000)
    negative_prompt: str | None = Field(default=None, alias="negativePrompt", max_length=4000)
    width: int = Field(default=1024, ge=512, le=1024)
    height: int = Field(default=576, ge=512, le=1024)
    seed: int | None = None
    reference_image_uris: list[str] = Field(default_factory=list, alias="referenceImageUris")
    reference_image_base64: str | None = Field(default=None, alias="referenceImageBase64", max_length=24_000_000)


def run_image_generation_job(job_id: str, payload: ImageGenerationRequest, reference_image_bytes: bytes | None = None) -> None:
    with generation_jobs_lock:
        generation_jobs[job_id].update({"status": "running", "message": "Carregando o motor de imagem e gerando a cena."})
    persist_generation_job(job_id)
    try:
        output = generate_image(
            prompt=payload.prompt.strip(),
            negative_prompt=payload.negative_prompt,
            width=payload.width,
            height=payload.height,
            seed=payload.seed,
            reference_image_bytes=reference_image_bytes,
        )
        # generate_image já normaliza e grava PNG válido com Pillow; validação MP4 é exclusiva do pipeline de vídeo.
        download_token = secrets.token_urlsafe(32)
        with generation_jobs_lock:
            generation_download_tokens[output.name] = (download_token, time.time() + GENERATION_DOWNLOAD_TTL_SECONDS)
            generation_jobs[job_id].update({
                "status": "completed",
                "progress": 1.0,
                "message": "Imagem gerada.",
                "output_url": "/v1/files/" + output.name + "?token=" + download_token,
            })
        persist_download_grant(output.name)
        persist_generation_job(job_id)
    except Exception as error:
        with generation_jobs_lock:
            generation_jobs[job_id].update({
                "status": "failed",
                "progress": 0.0,
                "message": "A geração de imagem falhou.",
                "error": str(error)[:1200],
            })
        persist_generation_job(job_id)


class VideoGenerationRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    prompt: str = Field(min_length=1, max_length=12000)
    image_base64: str = Field(alias="imageBase64", min_length=100, max_length=24_000_000)
    duration_seconds: float = Field(default=4.0, alias="durationSeconds", ge=1.0, le=5.0, allow_inf_nan=False)
    seed: int | None = None


def video_generation_completion_message(engine_status: dict[str, object]) -> str:
    if engine_status.get("status") == "ready_motion_only":
        return (
            "Clipe criado com movimento de câmera sobre uma imagem estática. "
            "Este modo não gera movimentos corporais por IA."
        )
    if engine_status.get("model") == "Wan2.2 TI2V 5B":
        return "Clipe animado com Wan2.2: movimento gerado por IA."
    if engine_status.get("model") == "agnes-video-2.5-flash":
        return "Clipe gerado por IA usando Agnes Video 2.5 Flash. Se a fila estiver cheia, a geração informa a falha sem acionar outro provedor automaticamente."
    if engine_status.get("status") == "remote_space_ready" and "Wan 2.2" in str(engine_status.get("model", "")):
        return "Clipe animado por IA com Wan 2.2 remoto. A disponibilidade depende da fila e da cota gratuita do Hugging Face."
    return "Clipe de vídeo concluído. Consulte as capacidades do motor para identificar o modo usado."


def run_video_generation_job(job_id: str, payload: VideoGenerationRequest, image_bytes: bytes) -> None:
    with generation_jobs_lock:
        generation_jobs[job_id].update({"status": "running", "message": "Preparando a imagem e criando o clipe de vídeo."})
    persist_generation_job(job_id)
    try:
        engine_status = video_engine_status()
        if engine_status.get("status") == "agnes_configured_unverified":
            WAN_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
            reference_name = "agnes-ref-" + uuid.uuid4().hex + ".png"
            reference_path = WAN_OUTPUT_DIR / reference_name
            from PIL import Image
            import io
            with Image.open(io.BytesIO(image_bytes)) as source:
                width, height = source.size
                aspect_ratio = "9:16" if height > width else ("16:9" if width > height else "1:1")
                source.convert("RGB").save(reference_path, format="PNG")
            reference_token = secrets.token_urlsafe(32)
            expires_at = time.time() + 1800
            with generation_jobs_lock:
                generation_download_tokens[reference_name] = (reference_token, expires_at)
            persist_download_grant(reference_name)
            public_base = os.getenv("APP_PUBLIC_BASE_URL", "https://estudio-2d-render-n83m.onrender.com").rstrip("/")
            reference_url = public_base + "/v1/files/" + reference_name + "?token=" + reference_token
            try:
                output = generate_agnes_video(
                    prompt=payload.prompt.strip(),
                    image_url=reference_url,
                    duration_seconds=payload.duration_seconds,
                    seed=payload.seed,
                    aspect_ratio=aspect_ratio,
                )
            finally:
                reference_path.unlink(missing_ok=True)
                with generation_jobs_lock:
                    generation_download_tokens.pop(reference_name, None)
                with _state_connection() as connection:
                    connection.execute("DELETE FROM generation_download_tokens WHERE filename=?", (reference_name,))
        else:
            output = generate_wan_video(
                prompt=payload.prompt.strip(),
                image_bytes=image_bytes,
                duration_seconds=payload.duration_seconds,
                seed=payload.seed,
            )
        download_token = secrets.token_urlsafe(32)
        with generation_jobs_lock:
            generation_download_tokens[output.name] = (download_token, time.time() + GENERATION_DOWNLOAD_TTL_SECONDS)
            generation_jobs[job_id].update({
                "status": "completed",
                "progress": 1.0,
                "message": video_generation_completion_message(engine_status),
                "output_url": "/v1/files/" + output.name + "?token=" + download_token,
            })
        persist_download_grant(output.name)
        persist_generation_job(job_id)
    except Exception as error:
        logger.exception("Video generation job %s failed", job_id)
        with generation_jobs_lock:
            generation_jobs[job_id].update({
                "status": "failed",
                "progress": 0.0,
                "message": "A geração de vídeo falhou.",
                "error": str(error)[:1600],
            })
        persist_generation_job(job_id)


class RenderResponse(BaseModel):
    id: str
    filename: str
    download_url: str
    message: str


class TTSRequest(BaseModel):
    text: str
    voice: str
    duration_seconds: float = 4.0
    length_scale: float = Field(default=1.18, ge=0.8, le=2.0)


class TTSResponse(BaseModel):
    id: str
    download_url: str
    voice: str


class TTSBatchRequest(BaseModel):
    segments: list[TTSRequest]


def require_token(authorization: str | None) -> None:
    if not API_TOKEN:
        raise HTTPException(status_code=503, detail="Configure ESTUDIO_RENDER_TOKEN antes de iniciar o servidor.")
    supplied = authorization or ""
    expected = f"Bearer {API_TOKEN}"
    if not secrets.compare_digest(supplied, expected):
        raise HTTPException(status_code=401, detail="Token de renderização inválido.")


def safe_extension(filename: str | None) -> str:
    extension = Path(filename or "").suffix.lower()
    if extension not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=415, detail=f"Formato não aceito: {extension or 'sem extensão'}. Use MP4, MOV, MKV ou WebM.")
    return extension


def safe_audio_extension(filename: str | None) -> str:
    extension = Path(filename or "").suffix.lower()
    if extension not in ALLOWED_AUDIO_EXTENSIONS:
        raise HTTPException(status_code=415, detail=f"Áudio não aceito: {extension or 'sem extensão'}. Use MP3, WAV, M4A, AAC, OGG ou FLAC.")
    return extension


async def save_audio_upload(upload: UploadFile | None, target: Path) -> Path | None:
    if upload is None:
        return None
    safe_audio_extension(upload.filename)
    total = 0
    with target.open("wb") as output:
        while True:
            chunk = await upload.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_CLIP_BYTES:
                raise HTTPException(status_code=413, detail="O arquivo de áudio excede o limite de 500 MB.")
            output.write(chunk)
    await upload.close()
    if total == 0:
        raise HTTPException(status_code=400, detail="O arquivo de áudio está vazio.")
    return target


def probe_video_dimensions(video_path: Path) -> tuple[int, int]:
    executable = shutil.which(FFPROBE)
    if not executable:
        raise HTTPException(status_code=503, detail="FFprobe não encontrado para identificar o formato dos vídeos.")
    try:
        result = subprocess.run(
            [executable, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "json", str(video_path)],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise HTTPException(status_code=504, detail="Não foi possível identificar o formato do vídeo a tempo.") from error
    if result.returncode != 0:
        raise HTTPException(status_code=422, detail="Não foi possível ler as dimensões do primeiro clipe.")
    try:
        streams = json.loads(result.stdout).get("streams", [])
        width, height = int(streams[0]["width"]), int(streams[0]["height"])
    except (ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError) as error:
        raise HTTPException(status_code=422, detail="O primeiro clipe não contém dimensões de vídeo válidas.") from error
    if width <= 0 or height <= 0:
        raise HTTPException(status_code=422, detail="O primeiro clipe tem dimensões inválidas.")
    return width, height


def probe_video_duration(video_path: Path) -> float:
    executable = shutil.which(FFPROBE)
    if not executable:
        raise HTTPException(status_code=503, detail="FFprobe não encontrado para medir a duração dos clipes.")
    try:
        result = subprocess.run(
            [executable, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(video_path)],
            capture_output=True, text=True, timeout=20, check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise HTTPException(status_code=504, detail="Não foi possível medir a duração do clipe a tempo.") from error
    try:
        duration = float(result.stdout.strip())
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=422, detail="Não foi possível ler a duração de um dos clipes.") from error
    if result.returncode != 0 or not (duration > 0):
        raise HTTPException(status_code=422, detail="Um dos clipes tem duração inválida.")
    return duration


def build_crossfade_filter(durations: list[float], transition_seconds: float = 0.4) -> tuple[str, str] | None:
    """Cria uma cadeia de dissoluções suaves; retorna None para um único clipe."""
    if len(durations) < 2:
        return None
    if any(duration <= 0 for duration in durations):
        raise ValueError("As durações dos clipes devem ser positivas.")
    fade = min(transition_seconds, min(durations) / 3)
    if fade <= 0:
        raise ValueError("A duração da transição deve ser positiva.")
    filters = []
    previous_label = "0:v"
    elapsed = durations[0]
    for index, duration in enumerate(durations[1:], start=1):
        output_label = f"v{index}"
        offset = max(0.0, elapsed - fade)
        filters.append(
            f"[{previous_label}][{index}:v]xfade=transition=fade:duration={fade:.3f}:offset={offset:.3f}[{output_label}]"
        )
        previous_label = output_label
        elapsed += duration - fade
    return ";".join(filters), f"[{previous_label}]"


def run_ffmpeg(arguments: list[str]) -> None:
    try:
        result = subprocess.run(
            [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *arguments],
            capture_output=True,
            text=True,
            timeout=60 * 60,
            check=False,
        )
    except FileNotFoundError as error:
        raise HTTPException(status_code=503, detail="FFmpeg não encontrado. Instale FFmpeg e adicione-o ao PATH.") from error
    except subprocess.TimeoutExpired as error:
        raise HTTPException(status_code=504, detail="A montagem excedeu o limite de uma hora.") from error
    if result.returncode != 0:
        detail = (result.stderr or "Falha desconhecida no FFmpeg")[-1800:]
        raise HTTPException(status_code=422, detail=f"FFmpeg não conseguiu montar os clipes: {detail}")


@app.get("/v1/capabilities")
def generation_capabilities(authorization: Annotated[str | None, Header()] = None) -> dict[str, object]:
    """Informa recursos realmente instalados; não anuncia motores fictícios."""
    require_token(authorization)
    piper_available = shutil.which(PIPER) is not None
    voices = available_piper_voices()
    gpus = available_nvidia_gpus()
    return {
        "product": "Estúdio 2D",
        "api_version": "v1",
        "hardware": {
            "nvidia_gpus": gpus,
            "gpu_detection": "available" if gpus else "not_detected",
            "note": "A detecção NVIDIA não confirma compatibilidade com um modelo; requisitos de VRAM e CUDA ainda precisam ser validados.",
        },
        "engines": {
            "story": story_engine_status(),
            "image": active_image_engine_status(),
            "image_local": image_engine_status(),
            "image_remote": huggingface_image_engine_status(),
            "video": video_engine_status(),
            "audio": {
                "available": piper_available and bool(voices),
                "status": "ready" if piper_available and voices else "not_configured",
                "engine": "Piper local",
                "voices": voices,
                "message": "Voz local disponível." if piper_available and voices else "Instale o Piper e ao menos um modelo .onnx para ativar a voz.",
            },
            "render": {
                "available": shutil.which(FFMPEG) is not None,
                "status": "ready" if shutil.which(FFMPEG) is not None else "not_configured",
            },
        },
    }


@app.get("/v1/diagnostics/image-provider")
def diagnose_image_provider(authorization: Annotated[str | None, Header()] = None) -> dict[str, object]:
    """Checks remote image provider connectivity and API metadata without generating an image."""
    require_token(authorization)
    return diagnose_huggingface_image_space()



@app.get("/v1/diagnostics/agnes")
def diagnose_agnes_provider(authorization: Annotated[str | None, Header()] = None) -> dict[str, object]:
    """Verifica a chave Agnes via GET /models; não gera vídeo nem altera a configuração."""
    require_token(authorization)
    return check_agnes_connection()


@app.post("/v1/stories/generate")
def request_story_generation(
    payload: StoryGenerationRequest,
    authorization: Annotated[str | None, Header()] = None,
    story_api_key: Annotated[str | None, Header(alias="X-Story-API-Key")] = None,
) -> dict[str, object]:
    """Gera roteiro com chave OpenRouter fornecida pelo aparelho ou chave privada do servidor."""
    require_token(authorization)
    if not payload.idea.strip():
        raise HTTPException(status_code=400, detail="Informe a ideia da animação.")
    effective_key = (story_api_key or "").strip()
    if not story_engine_status(bool(effective_key) or None)["available"]:
        raise HTTPException(status_code=503, detail="Configure uma chave OpenRouter no aplicativo ou no ambiente privado do servidor para gerar roteiros por IA.")
    try:
        return generate_story_plan(payload.idea, payload.genre, payload.duration, payload.character, api_key=effective_key or None)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except RuntimeError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error


@app.post("/v1/generations/images")
def request_image_generation(
    payload: ImageGenerationRequest,
    background_tasks: BackgroundTasks,
    authorization: Annotated[str | None, Header()] = None,
) -> dict[str, object]:
    """Enfileira geração de imagem quando o motor local ou remoto está configurado."""
    require_token(authorization)
    if not payload.prompt.strip():
        raise HTTPException(status_code=400, detail="Informe um prompt de imagem.")
    if payload.width % 8 or payload.height % 8:
        raise HTTPException(status_code=400, detail="Largura e altura precisam ser múltiplos de 8.")
    if payload.reference_image_uris:
        raise HTTPException(status_code=422, detail="Envie a imagem de referência no campo referenceImageBase64, não uma URI local do aparelho.")
    reference_image_bytes = None
    if payload.reference_image_base64:
        try:
            reference_image_bytes = base64.b64decode(payload.reference_image_base64, validate=True)
        except (binascii.Error, ValueError) as error:
            raise HTTPException(status_code=400, detail="A imagem de referência não está em Base64 válido.") from error
        if not reference_image_bytes or len(reference_image_bytes) > 18 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="A imagem de referência deve ter até 18 MB.")
        try:
            validate_reference_image(reference_image_bytes)
        except ValueError as error:
            raise HTTPException(status_code=415, detail=str(error)) from error
    status = image_engine_status()
    if not status["available"]:
        status = huggingface_image_engine_status()
    if not status["available"]:
        combined = active_image_engine_status()
        raise HTTPException(status_code=503, detail=str(combined["message"]) + " Consulte /v1/capabilities.")
    prune_generation_state()
    job_id = uuid.uuid4().hex
    with generation_jobs_lock:
        active_jobs = sum(1 for job in generation_jobs.values() if job.get("status") in {"queued", "running"})
        if active_jobs >= MAX_ACTIVE_IMAGE_JOBS:
            raise HTTPException(status_code=429, detail="O motor de imagem já está ocupado. Aguarde a tarefa atual terminar.")
        generation_jobs[job_id] = {
            "status": "queued",
            "progress": 0.0,
            "message": "Aguardando o motor de imagem.",
            "created_at": time.time(),
        }
    persist_generation_job(job_id)
    background_tasks.add_task(run_image_generation_job, job_id, payload, reference_image_bytes)
    return {"job_id": job_id, "status": "queued", "progress": 0.0, "message": "Geração adicionada à fila."}


@app.get("/v1/jobs/{job_id}")
def get_generation_job(job_id: str, authorization: Annotated[str | None, Header()] = None) -> dict[str, object]:
    require_token(authorization)
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise HTTPException(status_code=404, detail="Tarefa não encontrada.")
    prune_generation_state()
    with generation_jobs_lock:
        job = generation_jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Tarefa não encontrada ou servidor reiniciado.")
        return {"job_id": job_id, **job}


@app.get("/v1/files/{filename}")
def download_generated_media(
    filename: str,
    token: Annotated[str | None, Query()] = None,
    authorization: Annotated[str | None, Header()] = None,
) -> FileResponse:
    if not re.fullmatch(r"(?:image(?:-hf|-cloudflare)?-[a-f0-9]{32}\.png|agnes-ref-[a-f0-9]{32}\.png|video-[a-f0-9]{32}\.mp4)", filename):
        raise HTTPException(status_code=404, detail="Arquivo gerado não encontrado.")
    if authorization:
        require_token(authorization)
    else:
        with generation_jobs_lock:
            grant = generation_download_tokens.get(filename)
        if not token or not grant or grant[1] < time.time() or not secrets.compare_digest(token, grant[0]):
            raise HTTPException(status_code=401, detail="Link de arquivo inválido ou expirado.")
    media_dir = WAN_OUTPUT_DIR if filename.startswith(("video-", "agnes-ref-")) else IMAGE_OUTPUT_DIR
    media_path = media_dir / filename
    if not media_path.is_file():
        raise HTTPException(status_code=404, detail="Arquivo gerado não encontrado ou já removido.")
    media_type = "video/mp4" if filename.startswith("video-") else "image/png"
    return FileResponse(media_path, media_type=media_type, filename=filename, headers={"Cache-Control": "private, no-store"})


@app.post("/v1/generations/videos")
def request_video_generation(
    payload: VideoGenerationRequest,
    background_tasks: BackgroundTasks,
    authorization: Annotated[str | None, Header()] = None,
) -> dict[str, object]:
    """Enfileira animação de cena usando Agnes Flash, Wan2.2, HF ou fallback quando configurados."""
    require_token(authorization)
    status = video_engine_status()
    if not status["available"]:
        raise HTTPException(status_code=503, detail=str(status["message"]) + " Consulte /v1/capabilities.")
    if not payload.prompt.strip():
        raise HTTPException(status_code=400, detail="Informe um prompt de animação.")
    encoded = payload.image_base64
    if encoded.startswith("data:") and "," in encoded:
        encoded = encoded.split(",", 1)[1]
    try:
        image_bytes = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as error:
        raise HTTPException(status_code=400, detail="A imagem de referência não está em Base64 válido.") from error
    if not image_bytes or len(image_bytes) > 18 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="A imagem de referência deve ter até 18 MB.")
    try:
        validate_reference_image(image_bytes)
    except ValueError as error:
        raise HTTPException(status_code=415, detail=str(error)) from error
    prune_generation_state()
    job_id = uuid.uuid4().hex
    with generation_jobs_lock:
        active_jobs = sum(1 for job in generation_jobs.values() if job.get("status") in {"queued", "running"})
        if active_jobs >= MAX_ACTIVE_IMAGE_JOBS:
            raise HTTPException(status_code=429, detail="O motor de mídia já está ocupado. Aguarde a tarefa atual terminar.")
        generation_jobs[job_id] = {
            "status": "queued",
            "progress": 0.0,
            "message": "Aguardando o motor de vídeo.",
            "created_at": time.time(),
        }
    persist_generation_job(job_id)
    background_tasks.add_task(run_video_generation_job, job_id, payload, image_bytes)
    return {"job_id": job_id, "status": "queued", "progress": 0.0, "message": "Animação adicionada à fila."}


@app.get("/healthz")
def public_health_check() -> dict[str, bool]:
    """Health check público mínimo para o provedor de hospedagem; não revela estado nem exige segredo."""
    return {"ok": True}


@app.get("/health")
def health(authorization: Annotated[str | None, Header()] = None) -> dict[str, str | bool]:
    require_token(authorization)
    return {"ok": True, "ffmpeg_available": shutil.which(FFMPEG) is not None, "token_configured": True}


def available_nvidia_gpus() -> list[dict[str, str]]:
    """Detecta GPUs NVIDIA e métricas reportadas pelo driver, sem exigir CUDA."""
    executable = shutil.which("nvidia-smi")
    if not executable:
        return []
    try:
        result = subprocess.run(
            [
                executable,
                "--query-gpu=name,memory.total,memory.free,driver_version",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if result.returncode != 0:
        return []
    gpus: list[dict[str, str]] = []
    for line in result.stdout.splitlines():
        parts = [part.strip() for part in line.split(",", maxsplit=3)]
        if len(parts) == 4 and parts[0]:
            gpus.append({
                "name": parts[0],
                "memory_total_mb": parts[1],
                "memory_free_mb": parts[2],
                "driver_version": parts[3],
            })
    return gpus


def available_piper_voices() -> list[str]:
    if not PIPER_VOICES_DIR.is_dir():
        return []
    return sorted(path.stem for path in PIPER_VOICES_DIR.glob("*.onnx") if path.is_file())


TINY_PTBR_VOICES = {"ptbr-tiny-f": "F", "ptbr-tiny-m": "M"}
_tiny_ptbr_voice = None
_tiny_ptbr_voice_lock = threading.Lock()


def synthesize_tts_file(text: str, voice: str, output_file: Path, length_scale: float = 1.18) -> None:
    if voice in TINY_PTBR_VOICES:
        global _tiny_ptbr_voice
        if _tiny_ptbr_voice is None:
            with _tiny_ptbr_voice_lock:
                if _tiny_ptbr_voice is None:
                    from tiny_voca_ptbr import Voice as TinyPtbrVoice
                    model_path = Path("/opt/tiny-voca-ptbr-kokoro/model/tiny-voca-ptbr.onnx")
                    _tiny_ptbr_voice = TinyPtbrVoice(model_path, threads=1)
        import soundfile as sf
        audio, _ = _tiny_ptbr_voice.speak(
            text, TINY_PTBR_VOICES[voice],
            speed=1.0 / max(0.8, min(2.0, length_scale)),
        )
        sf.write(str(output_file), audio, _tiny_ptbr_voice.sample_rate, subtype="PCM_16")
        return

    model = (PIPER_VOICES_DIR / (voice + ".onnx")).resolve()
    if model.parent != PIPER_VOICES_DIR or not model.is_file():
        raise FileNotFoundError("Modelo de voz não encontrado: " + voice)
    executable = shutil.which(PIPER)
    if not executable:
        raise RuntimeError("O motor Piper não está instalado neste servidor.")
    result = subprocess.run(
        [executable, "--model", str(model), "--length_scale", str(length_scale), "--output_file", str(output_file)],
        input=text, capture_output=True, text=True, timeout=180, check=False,
    )
    if result.returncode != 0 or not output_file.is_file() or output_file.stat().st_size == 0:
        raise RuntimeError((result.stderr or "Falha desconhecida no Piper")[-1200:])


@app.get("/tts/voices")
def list_tts_voices(authorization: Annotated[str | None, Header()] = None) -> dict[str, object]:
    require_token(authorization)
    voices = available_piper_voices() + ["ptbr-tiny-f"]
    return {"voices": voices, "engine": "Piper + Tiny Voca PT-BR"}


@app.post("/tts")
def generate_tts(payload: TTSRequest, authorization: Annotated[str | None, Header()] = None) -> TTSResponse:
    require_token(authorization)
    text = payload.text.strip()
    voice = payload.voice.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Informe o texto que será narrado.")
    if len(text) > MAX_TTS_CHARACTERS:
        raise HTTPException(status_code=413, detail=f"O texto excede o limite de {MAX_TTS_CHARACTERS} caracteres.")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", voice):
        raise HTTPException(status_code=400, detail="Identificador de voz inválido.")
    if voice not in TINY_PTBR_VOICES:
        model = (PIPER_VOICES_DIR / (voice + ".onnx")).resolve()
        if model.parent != PIPER_VOICES_DIR or not model.is_file():
            raise HTTPException(status_code=404, detail="Voz não encontrada. Atualize o catálogo de vozes.")
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    tts_id = uuid.uuid4().hex
    output_file = OUTPUT_DIR / ("tts-" + tts_id + ".wav")
    try:
        synthesize_tts_file(text, voice, output_file, payload.length_scale)
    except subprocess.TimeoutExpired as error:
        output_file.unlink(missing_ok=True)
        raise HTTPException(status_code=504, detail="A geração de voz excedeu três minutos.") from error
    except Exception as error:
        output_file.unlink(missing_ok=True)
        raise HTTPException(status_code=422, detail="Não foi possível gerar a voz: " + str(error)[-1200:])
    return TTSResponse(id=tts_id, download_url="/tts/" + tts_id, voice=voice)


def tts_fit_tempo(speech_duration: float, target_duration: float) -> float:
    """Avoid silently truncating narration when it cannot fit a scene."""
    if target_duration <= 0 or speech_duration < 0:
        raise ValueError("Duração de áudio inválida.")
    max_speed = 1.15
    if speech_duration > target_duration * max_speed + 0.05:
        raise ValueError(
            "A narração ficou longa demais para esta cena e seria cortada. "
            "Reduza o texto da cena e tente gerar o áudio novamente."
        )
    return min(max_speed, max(1.0, speech_duration / target_duration))

@app.post("/tts/batch")
def generate_tts_batch(payload: TTSBatchRequest, authorization: Annotated[str | None, Header()] = None) -> TTSResponse:
    require_token(authorization)
    if not payload.segments or len(payload.segments) > MAX_CLIPS:
        raise HTTPException(status_code=400, detail=f"Envie entre 1 e {MAX_CLIPS} falas.")
    for index, segment in enumerate(payload.segments, start=1):
        if not segment.text.strip():
            raise HTTPException(
                status_code=400,
                detail=f"A cena {index} está sem narração. Preencha o texto do narrador em todas as cenas.",
            )
        if not 0.5 <= segment.duration_seconds <= 60:
            raise HTTPException(status_code=400, detail="A duração de cada cena deve ficar entre 0,5 e 60 segundos.")
        if len(segment.text) > MAX_TTS_CHARACTERS:
            raise HTTPException(status_code=413, detail="Uma das falas excede o limite de caracteres.")
        if segment.text.strip():
            if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", segment.voice.strip()):
                raise HTTPException(status_code=400, detail="Identificador de voz inválido.")
            if segment.voice.strip() not in TINY_PTBR_VOICES:
                model = (PIPER_VOICES_DIR / (segment.voice.strip() + ".onnx")).resolve()
                if model.parent != PIPER_VOICES_DIR or not model.is_file():
                    raise HTTPException(status_code=404, detail="Modelo de voz não encontrado: " + segment.voice)
    executable = shutil.which(PIPER)
    if not executable:
        raise HTTPException(status_code=503, detail="O motor Piper não está instalado neste servidor.")
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    batch_id = uuid.uuid4().hex
    temporary_dir = Path(tempfile.mkdtemp(prefix="tts-batch-", dir=OUTPUT_DIR))
    try:
        segment_files: list[Path] = []
        for index, segment in enumerate(payload.segments):
            audio_file = temporary_dir / ("segment-" + str(index).zfill(3) + ".wav")
            if segment.text.strip():
                try:
                    synthesize_tts_file(segment.text.strip(), segment.voice.strip(), audio_file, segment.length_scale)
                except Exception as error:
                    audio_file.unlink(missing_ok=True)
                    raise HTTPException(status_code=422, detail="Falha ao gerar fala " + str(index + 1) + ": " + str(error)[-1200:])
                try:
                    import wave
                    with wave.open(str(audio_file), "rb") as wav_file:
                        speech_duration = wav_file.getnframes() / float(wav_file.getframerate())
                except (wave.Error, OSError, ZeroDivisionError, EOFError):
                    speech_duration = segment.duration_seconds
                # Não corta silenciosamente o fim da narração: só acelera até 15%.
                try:
                    tempo = tts_fit_tempo(speech_duration, segment.duration_seconds)
                except ValueError as error:
                    raise HTTPException(
                        status_code=422,
                        detail="Narração da cena " + str(index + 1) + ": " + str(error),
                    ) from error
                audio_filter = f"aresample=22050,atempo={tempo:.4f},apad,atrim=duration={segment.duration_seconds:.3f},aformat=sample_fmts=s16:channel_layouts=mono"
                fitted_file = temporary_dir / ("fitted-" + str(index).zfill(3) + ".wav")
                run_ffmpeg(["-i", str(audio_file), "-af", audio_filter, "-ar", "22050", "-ac", "1", str(fitted_file)])
            else:
                fitted_file = temporary_dir / ("silence-" + str(index).zfill(3) + ".wav")
                run_ffmpeg(["-f", "lavfi", "-i", "anullsrc=r=22050:cl=mono", "-t", f"{segment.duration_seconds:.3f}", "-c:a", "pcm_s16le", str(fitted_file)])
            segment_files.append(fitted_file)
        output_file = OUTPUT_DIR / ("tts-" + batch_id + ".wav")
        concat_list = temporary_dir / "audio-segments.txt"
        concat_list.write_text("".join("file '" + path.as_posix() + "'\n" for path in segment_files), encoding="utf-8")
        run_ffmpeg(["-f", "concat", "-safe", "0", "-i", str(concat_list), "-c:a", "pcm_s16le", str(output_file)])
        return TTSResponse(id=batch_id, download_url="/tts/" + batch_id, voice="multiple")
    finally:
        shutil.rmtree(temporary_dir, ignore_errors=True)

@app.get("/tts/{tts_id}")
def download_tts(tts_id: str, authorization: Annotated[str | None, Header()] = None) -> FileResponse:
    require_token(authorization)
    if not re.fullmatch(r"[a-f0-9]{32}", tts_id):
        raise HTTPException(status_code=404, detail="Áudio não encontrado.")
    audio_file = OUTPUT_DIR / ("tts-" + tts_id + ".wav")
    if not audio_file.is_file():
        raise HTTPException(status_code=404, detail="Áudio não encontrado ou já removido.")
    return FileResponse(audio_file, media_type="audio/wav", filename="narracao-" + tts_id + ".wav", headers={"Cache-Control": "private, no-store"})


@app.post("/render", response_model=RenderResponse)
async def render_video(
    clips: Annotated[list[UploadFile], File(description="Clipes ordenados na sequência desejada")],
    narration: Annotated[UploadFile | None, File(description="Narração opcional")] = None,
    music: Annotated[UploadFile | None, File(description="Música de fundo opcional")] = None,
    project_name: Annotated[str, Form()] = "Estudio-2D",
    authorization: Annotated[str | None, Header()] = None,
) -> RenderResponse:
    require_token(authorization)
    if not clips:
        raise HTTPException(status_code=400, detail="Envie pelo menos um clipe.")
    if len(clips) > MAX_CLIPS:
        raise HTTPException(status_code=413, detail=f"Limite de {MAX_CLIPS} clipes por montagem.")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    render_id = uuid.uuid4().hex
    output_file = OUTPUT_DIR / f"{render_id}.mp4"
    normalized_name = re.sub(r"[^a-zA-Z0-9_-]+", "-", project_name).strip("-_")[:48] or "Estudio-2D"

    try:
        with tempfile.TemporaryDirectory(prefix="estudio2d-") as temp_dir:
            temp_path = Path(temp_dir)
            normalized_files: list[Path] = []
            target_width, target_height = 576, 1024

            for index, upload in enumerate(clips):
                extension = safe_extension(upload.filename)
                source = temp_path / f"source-{index:03d}{extension}"
                total = 0
                with source.open("wb") as target:
                    while True:
                        chunk = await upload.read(1024 * 1024)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > MAX_CLIP_BYTES:
                            raise HTTPException(status_code=413, detail=f"O clipe {index + 1} excede o limite de 500 MB.")
                        target.write(chunk)
                await upload.close()
                if total == 0:
                    raise HTTPException(status_code=400, detail=f"O clipe {index + 1} está vazio.")

                if index == 0:
                    source_width, source_height = probe_video_dimensions(source)
                    if source_height > source_width:
                        target_width, target_height = 576, 1024
                    elif source_width > source_height:
                        target_width, target_height = 1024, 576
                    else:
                        target_width, target_height = 768, 768

                normalized = temp_path / f"normalized-{index:03d}.mp4"
                video_filter = (
                    f"scale={target_width}:{target_height}:force_original_aspect_ratio=decrease,"
                    f"pad={target_width}:{target_height}:(ow-iw)/2:(oh-ih)/2,"
                    "setsar=1,fps=30,format=yuv420p"
                )
                run_ffmpeg([
                    "-i", str(source),
                    "-map", "0:v:0",
                    "-vf", video_filter,
                    "-an",
                    "-c:v", "libx264",
                    "-preset", "veryfast",
                    "-crf", "20",
                    "-movflags", "+faststart",
                    str(normalized),
                ])
                normalized_files.append(normalized)

            narration_path = await save_audio_upload(narration, temp_path / f"narration{safe_audio_extension(narration.filename)}") if narration else None
            music_path = await save_audio_upload(music, temp_path / f"music{safe_audio_extension(music.filename)}") if music else None

            joined_video = temp_path / "joined-video.mp4"
            if len(normalized_files) > 1:
                durations = [probe_video_duration(path) for path in normalized_files]
                transition_graph = build_crossfade_filter(durations)
            else:
                transition_graph = None

            if transition_graph:
                filter_graph, output_label = transition_graph
                ffmpeg_inputs = []
                for path in normalized_files:
                    ffmpeg_inputs.extend(["-i", str(path)])
                run_ffmpeg([
                    *ffmpeg_inputs,
                    "-filter_complex", filter_graph,
                    "-map", output_label,
                    "-an",
                    "-c:v", "libx264",
                    "-preset", "veryfast",
                    "-crf", "20",
                    "-pix_fmt", "yuv420p",
                    "-movflags", "+faststart",
                    str(joined_video),
                ])
            else:
                concat_list = temp_path / "clips.txt"
                concat_list.write_text(
                    "".join(f"file '{path.as_posix()}'\n" for path in normalized_files),
                    encoding="utf-8",
                )
                run_ffmpeg([
                    "-f", "concat",
                    "-safe", "0",
                    "-i", str(concat_list),
                    "-c", "copy",
                    "-movflags", "+faststart",
                    str(joined_video),
                ])
            if narration_path or music_path:
                audio_inputs = ["-i", str(joined_video)]
                if narration_path:
                    audio_inputs.extend(["-i", str(narration_path)])
                if music_path:
                    audio_inputs.extend(["-i", str(music_path)])

                if narration_path and music_path:
                    audio_filter = "[1:a]volume=1.0[narr];[2:a]volume=0.18[bg];[bg][1:a]sidechaincompress=threshold=0.08:ratio=8:attack=20:release=450[ducked];[narr][ducked]amix=inputs=2:duration=longest:dropout_transition=2,apad[aout]"
                elif narration_path:
                    audio_filter = "[1:a]volume=1.0,apad[aout]"
                else:
                    audio_filter = "[1:a]volume=0.18,apad[aout]"

                run_ffmpeg([
                    *audio_inputs,
                    "-filter_complex", audio_filter,
                    "-map", "0:v:0",
                    "-map", "[aout]",
                    "-c:v", "copy",
                    "-c:a", "aac",
                    "-b:a", "192k",
                    "-shortest",
                    "-movflags", "+faststart",
                    str(output_file),
                ])
            else:
                shutil.copy2(joined_video, output_file)

        try:
            validate_mp4_output(output_file)
        except RuntimeError as error:
            raise HTTPException(status_code=500, detail="O FFmpeg não produziu um MP4 final válido.") from error
        return RenderResponse(
            id=render_id,
            filename=f"{normalized_name}.mp4",
            download_url=f"/render/{render_id}",
            message="Vídeo montado com as cenas" + (" e áudio mixado." if narration_path or music_path else ". Você pode adicionar narração e música na montagem."),
        )
    except Exception:
        output_file.unlink(missing_ok=True)
        raise


@app.get("/render/{render_id}")
def download_render(render_id: str, authorization: Annotated[str | None, Header()] = None) -> FileResponse:
    require_token(authorization)
    if not re.fullmatch(r"[a-f0-9]{32}", render_id):
        raise HTTPException(status_code=404, detail="Vídeo não encontrado.")
    output_file = OUTPUT_DIR / f"{render_id}.mp4"
    if not output_file.is_file():
        raise HTTPException(status_code=404, detail="Vídeo não encontrado ou já removido.")
    return FileResponse(output_file, media_type="video/mp4", filename=f"estudio-2d-{render_id}.mp4", headers={"Cache-Control": "private, no-store"})