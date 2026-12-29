"""Audio transcription module for AJA Gateway.

Transcribes Telegram voice notes and audio messages using Google Gemini
multimodal audio or OpenAI Whisper, with automatic fallback and local saving.
"""
import asyncio
import base64
import logging
import os
import threading
from typing import Optional
import aiohttp
import contextlib

logger = logging.getLogger(__name__)


async def transcribe_telegram_audio(
    audio_bytes: bytes,
    mime_type: str = "audio/ogg",
    filename: Optional[str] = None,
) -> Optional[str]:
    """Transcribe inbound audio bytes into text.

    When ``AJA_STT_PREFER_LOCAL=1``, tries local ``faster-whisper`` first.
    Otherwise (or on fallback) tries Gemini Multimodal Audio, OpenAI Whisper
    API, and local ``openai-whisper``.
    Returns transcript string on success, or None if transcription is unavailable.
    """
    if not audio_bytes:
        return None

    # 0. Opt-in local-first faster-whisper (zero cloud egress / API cost)
    prefer_local = os.getenv("AJA_STT_PREFER_LOCAL", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    suffix = _audio_suffix(mime_type, filename)
    if prefer_local:
        try:
            transcript = await asyncio.to_thread(
                _transcribe_with_faster_whisper, audio_bytes, suffix=suffix
            )
            if transcript:
                return transcript
        except Exception as e:
            logger.debug("Local faster-whisper transcription failed: %s", e)

    # 1. Try Google Gemini Multimodal Audio
    gemini_key = (
        os.getenv("GOOGLE_API_KEY")
        or os.getenv("GEMINI_API_KEY")
        or os.getenv("AI_KEY")
    )
    if gemini_key:
        try:
            transcript = await _transcribe_with_gemini(audio_bytes, mime_type, gemini_key)
            if transcript:
                return transcript
        except Exception as e:
            logger.warning("Gemini audio transcription failed: %s", e)

    # 2. Try OpenAI Whisper API
    openai_key = os.getenv("OPENAI_API_KEY")
    if openai_key:
        try:
            transcript = await _transcribe_with_whisper(
                audio_bytes, openai_key, filename or "voice.ogg"
            )
            if transcript:
                return transcript
        except Exception as e:
            logger.warning("OpenAI Whisper transcription failed: %s", e)

    # 3. Try Local Whisper if installed
    try:
        transcript = await asyncio.to_thread(
            _transcribe_with_local_whisper, audio_bytes, suffix=suffix
        )
        if transcript:
            return transcript
    except Exception:
        pass

    return None


# Platform-neutral alias used by the PWA API layer (and future surfaces).
transcribe_audio = transcribe_telegram_audio


def _audio_suffix(mime_type: str, filename: Optional[str] = None) -> str:
    """Return a container-accurate temp file extension for local STT engines."""
    norm_mime = (mime_type or "").lower()
    if "webm" in norm_mime:
        return ".webm"
    if "mp4" in norm_mime or "m4a" in norm_mime:
        return ".m4a"
    if "wav" in norm_mime:
        return ".wav"
    if "mp3" in norm_mime or "mpeg" in norm_mime:
        return ".mp3"
    if "ogg" in norm_mime or "oga" in norm_mime:
        return ".ogg"
    if filename:
        ext = os.path.splitext(filename)[1].lower()
        if ext in (".webm", ".m4a", ".mp4", ".wav", ".mp3", ".ogg", ".oga"):
            return ext
    return ".ogg"


async def _transcribe_with_gemini(
    audio_bytes: bytes, mime_type: str, api_key: str
) -> Optional[str]:
    """Transcribes audio using Gemini 2.5 Flash multimodal input."""
    # Ensure mime_type is valid for Gemini (audio/ogg, audio/webm, audio/mp3, audio/wav, audio/mp4)
    norm_mime = mime_type.lower()
    if "webm" in norm_mime:
        norm_mime = "audio/webm"
    elif "ogg" in norm_mime or "oga" in norm_mime:
        norm_mime = "audio/ogg"
    elif "mp3" in norm_mime or "mpeg" in norm_mime:
        norm_mime = "audio/mp3"
    elif "wav" in norm_mime:
        norm_mime = "audio/wav"
    elif "m4a" in norm_mime or "mp4" in norm_mime:
        norm_mime = "audio/mp4"
    else:
        norm_mime = "audio/ogg"

    b64_audio = base64.b64encode(audio_bytes).decode("utf-8")
    url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
    headers = {"x-goog-api-key": api_key}

    payload = {
        "contents": [
            {
                "parts": [
                    {
                        "inline_data": {
                            "mime_type": norm_mime,
                            "data": b64_audio,
                        }
                    },
                    {
                        "text": (
                            "Transcribe this audio precisely into text. "
                            "Output ONLY the spoken words with appropriate punctuation and capitalization. "
                            "Do not include any prefixes, quotes, explanations, or commentary."
                        )
                    },
                ]
            }
        ],
        "generationConfig": {
            "temperature": 0.0,
        },
    }

    timeout = aiohttp.ClientTimeout(total=25)
    async with (
        aiohttp.ClientSession(timeout=timeout) as session,
        session.post(url, headers=headers, json=payload) as resp,
    ):
        if resp.status != 200:
            body = await resp.text()
            logger.warning("Gemini transcription HTTP %s: %s", resp.status, body[:200])
            return None
        data = await resp.json()
        candidates = data.get("candidates") or []
        if candidates:
            parts = candidates[0].get("content", {}).get("parts", [])
            if parts:
                return parts[0].get("text", "").strip()
    return None


async def _transcribe_with_whisper(
    audio_bytes: bytes, api_key: str, filename: str
) -> Optional[str]:
    """Transcribes audio using OpenAI Whisper API endpoint."""
    url = "https://api.openai.com/v1/audio/transcriptions"
    headers = {"Authorization": f"Bearer {api_key}"}

    data = aiohttp.FormData()
    data.add_field("model", "whisper-1")
    data.add_field(
        "file",
        audio_bytes,
        filename=filename,
        content_type="application/octet-stream",
    )

    timeout = aiohttp.ClientTimeout(total=30)
    async with (
        aiohttp.ClientSession(timeout=timeout) as session,
        session.post(url, headers=headers, data=data) as resp,
    ):
        if resp.status != 200:
            body = await resp.text()
            logger.warning("Whisper transcription HTTP %s: %s", resp.status, body[:200])
            return None
        result = await resp.json()
        return result.get("text", "").strip()


_FASTER_WHISPER_MODEL = None
_FASTER_WHISPER_MODEL_NAME: Optional[str] = None
_FASTER_WHISPER_LOCK = threading.Lock()


def _get_local_faster_whisper_model(model_name: Optional[str] = None):
    global _FASTER_WHISPER_MODEL, _FASTER_WHISPER_MODEL_NAME
    chosen = (model_name or os.getenv("AJA_STT_LOCAL_MODEL", "base")).strip() or "base"
    if _FASTER_WHISPER_MODEL is None or chosen != _FASTER_WHISPER_MODEL_NAME:
        with _FASTER_WHISPER_LOCK:
            if _FASTER_WHISPER_MODEL is None or chosen != _FASTER_WHISPER_MODEL_NAME:
                from faster_whisper import WhisperModel  # raises ImportError if absent

                _FASTER_WHISPER_MODEL = WhisperModel(chosen)
                _FASTER_WHISPER_MODEL_NAME = chosen
    return _FASTER_WHISPER_MODEL


def _transcribe_with_faster_whisper(
    audio_bytes: bytes,
    model_name: Optional[str] = None,
    suffix: str = ".ogg",
) -> Optional[str]:
    """Transcribe audio bytes using locally installed faster-whisper."""
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp.write(audio_bytes)
        tmp_path = tmp.name

    try:
        model = _get_local_faster_whisper_model(model_name=model_name)
        segments, _info = model.transcribe(tmp_path)
        parts = [
            str(getattr(seg, "text", "") or "").strip()
            for seg in (segments or [])
        ]
        text = " ".join(p for p in parts if p).strip()
        return text or None
    finally:
        with contextlib.suppress(OSError):
            os.remove(tmp_path)


_LOCAL_WHISPER_MODEL = None
_WHISPER_LOCK = threading.Lock()


def _get_local_whisper_model():
    global _LOCAL_WHISPER_MODEL
    if _LOCAL_WHISPER_MODEL is None:
        with _WHISPER_LOCK:
            if _LOCAL_WHISPER_MODEL is None:
                import whisper  # raises ImportError if not installed
                _LOCAL_WHISPER_MODEL = whisper.load_model("base")
    return _LOCAL_WHISPER_MODEL


def _transcribe_with_local_whisper(
    audio_bytes: bytes,
    suffix: str = ".ogg",
) -> Optional[str]:
    """Fallback to locally installed whisper package if present."""
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp.write(audio_bytes)
        tmp_path = tmp.name

    try:
        model = _get_local_whisper_model()
        result = model.transcribe(tmp_path)
        return result.get("text", "").strip()
    finally:
        with contextlib.suppress(OSError):
            os.remove(tmp_path)
