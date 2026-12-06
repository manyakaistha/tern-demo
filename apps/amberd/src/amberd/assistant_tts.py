"""Talkback: text-to-speech for the conversational assistant.

``POST /assistant/speak`` streams audio for a short piece of text (the reply's ``spoken_summary``).
Engines, best first (``engine: "auto"``):

1. ``elevenlabs``: streaming ElevenLabs TTS (low-latency model, mp3). Needs ``ELEVENLABS_API_KEY``.
   The key never leaves this process and is never logged.
2. ``kokoro``: local neural voice via the optional ``kokoro-onnx`` package plus its model files.
3. ``say``: macOS ``say`` rendered to mp3 with ffmpeg.
4. none: 503 with ``fallback: "browser"`` so the client uses ``speechSynthesis``.

The engine that served the audio is reported in ``X-Tern-TTS-Engine``. ``GET /assistant/speak/status`` reports what
would serve a request right now, without spending any ElevenLabs credits.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import functools
import importlib.util
import io
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
import wave
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

log = logging.getLogger(__name__)

MAX_CHARS = 1200  # bounds cost and latency; a spoken summary is a few sentences
MAX_BODY_BYTES = 16 * 1024
ENGINE_HEADER = "X-Tern-TTS-Engine"
VOICE_HEADER = "X-Tern-TTS-Voice"

# "Sarah": a premade ElevenLabs voice, soft and reassuring. Override with ELEVENLABS_VOICE_ID.
DEFAULT_VOICE_ID = "EXAVITQu4vr4xnSDxMaL"
# Flash v2.5 is ElevenLabs' lowest-latency model; override with ELEVENLABS_MODEL_ID.
DEFAULT_MODEL_ID = "eleven_flash_v2_5"
OUTPUT_FORMAT = "mp3_44100_64"
ELEVENLABS_URL = "https://api.elevenlabs.io/v1/text-to-speech/{voice_id}/stream"
CONNECT_TIMEOUT_S = 5.0
FIRST_BYTE_TIMEOUT_S = 8.0
TOTAL_TIMEOUT_S = 60.0
LOCAL_TIMEOUT_S = 25.0
# After an ElevenLabs failure, skip it for a while so every turn does not pay the failure latency.
ELEVENLABS_COOLDOWN_S = 30.0

DEFAULT_SAY_VOICE = "Samantha"
CLIENT_ENGINES = {"auto", "elevenlabs", "local"}

_elevenlabs_down_until = 0.0
_transport: Any = None  # tests swap in an httpx.MockTransport so no network call is made
_local_slots = asyncio.Semaphore(2)


class TtsUnavailable(Exception):
    """No engine could produce audio; the client should use browser speech."""


# ---------------------------------------------------------------- text preparation

_FENCE = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE = re.compile(r"`([^`]*)`")
_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_URL = re.compile(r"https?://\S+")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+", re.MULTILINE)
_BULLET = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s+", re.MULTILINE)
_QUOTE = re.compile(r"^\s*>\s?", re.MULTILINE)
_EMPHASIS = re.compile(r"(\*\*|__|\*|_|~~)(?=\S)(.+?)(?<=\S)\1", re.DOTALL)
_TABLE_RULE = re.compile(r"^\s*\|?[\s:|-]{3,}\|?\s*$", re.MULTILINE)
_SENTENCE_END = re.compile(r"[.!?](?=\s)")


def clean_text(text: Any, limit: int = MAX_CHARS) -> str:
    """Markdown out, whitespace collapsed, truncated at a sentence boundary. Returns "" when nothing speakable."""
    if not isinstance(text, str):
        return ""
    t = _FENCE.sub(" ", text)
    t = _IMAGE.sub(r"\1", t)
    t = _LINK.sub(r"\1", t)
    t = _URL.sub(" ", t)
    t = _INLINE_CODE.sub(r"\1", t)
    t = _TABLE_RULE.sub(" ", t)
    t = _HEADING.sub("", t)
    t = _QUOTE.sub("", t)
    t = _BULLET.sub("", t)
    for _ in range(2):  # nested emphasis such as **bold _and italic_**
        t = _EMPHASIS.sub(r"\2", t)
    t = t.replace("|", ", ")
    t = re.sub(r"[*_#~`]+", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) <= limit:
        return t
    cut = t[:limit]
    ends = [m.end() for m in _SENTENCE_END.finditer(cut)]
    if ends and ends[-1] > limit // 2:
        return cut[: ends[-1]].strip()
    return cut.rsplit(" ", 1)[0].strip() + "."


# ---------------------------------------------------------------- configuration and status


def _elevenlabs_key() -> str:
    return os.getenv("ELEVENLABS_API_KEY", "").strip()


def _voice_id() -> str:
    return os.getenv("ELEVENLABS_VOICE_ID", "").strip() or DEFAULT_VOICE_ID


def _model_id() -> str:
    return os.getenv("ELEVENLABS_MODEL_ID", "").strip() or DEFAULT_MODEL_ID


def _say_voice() -> str:
    return os.getenv("AMBER_TTS_SAY_VOICE", "").strip() or DEFAULT_SAY_VOICE


def _kokoro_files() -> tuple[Path, Path] | None:
    model, voices = os.getenv("AMBER_KOKORO_MODEL", "").strip(), os.getenv("AMBER_KOKORO_VOICES", "").strip()
    if model and voices and Path(model).is_file() and Path(voices).is_file():
        return Path(model), Path(voices)
    return None


def _kokoro_voice() -> str:
    return os.getenv("AMBER_KOKORO_VOICE", "").strip() or "af_heart"


def _kokoro_ready() -> bool:
    return importlib.util.find_spec("kokoro_onnx") is not None and _kokoro_files() is not None


def _say_ready() -> bool:
    return sys.platform == "darwin" and bool(shutil.which("say")) and bool(shutil.which("ffmpeg"))


def _elevenlabs_ready() -> bool:
    return bool(_elevenlabs_key()) and time.monotonic() >= _elevenlabs_down_until


def available_engines(mode: str = "auto") -> list[str]:
    """Server engines that would be tried for ``mode``, in order."""
    order: list[str] = []
    if mode in ("auto", "elevenlabs") and _elevenlabs_ready():
        order.append("elevenlabs")
    if mode in ("auto", "local"):
        if _kokoro_ready():
            order.append("kokoro")
        if _say_ready():
            order.append("say")
    return order


def tts_status() -> dict[str, Any]:
    engines = available_engines()
    engine = engines[0] if engines else None
    voice = {
        "elevenlabs": _voice_id(),
        "kokoro": _kokoro_voice(),
        "say": _say_voice(),
    }.get(engine or "")
    return {
        "engine": engine,
        "voice": voice,
        "model": _model_id() if engine == "elevenlabs" else None,
        "available": engine is not None,
        "engines": engines,
        "fallback": "browser",
        "simulate": simulate_enabled(),
    }


# ---------------------------------------------------------------- engines


async def _elevenlabs(text: str) -> tuple[AsyncIterator[bytes], str]:
    """Open the upstream stream and wait for the first audio bytes, so a failure can still fall back."""
    import httpx

    client = httpx.AsyncClient(
        transport=_transport,
        timeout=httpx.Timeout(TOTAL_TIMEOUT_S, connect=CONNECT_TIMEOUT_S),
        headers={"xi-api-key": _elevenlabs_key(), "Accept": "audio/mpeg"},
    )
    response = None
    try:
        request = client.build_request(
            "POST",
            ELEVENLABS_URL.format(voice_id=_voice_id()),
            params={"output_format": OUTPUT_FORMAT},
            json={"text": text, "model_id": _model_id()},
        )
        response = await asyncio.wait_for(client.send(request, stream=True), FIRST_BYTE_TIMEOUT_S)
        if response.status_code != 200:
            # Status only: the body may echo request details and must never reach logs or the client.
            raise TtsUnavailable(f"elevenlabs status {response.status_code}")
        chunks = response.aiter_bytes(4096)
        first = await asyncio.wait_for(anext(chunks, b""), FIRST_BYTE_TIMEOUT_S)
        if not first:
            raise TtsUnavailable("elevenlabs returned no audio")
    except BaseException:
        if response is not None:
            await response.aclose()
        await client.aclose()
        raise

    async def body() -> AsyncIterator[bytes]:
        try:
            yield first
            async for chunk in chunks:
                if chunk:
                    yield chunk
        finally:
            await response.aclose()
            await client.aclose()

    return body(), "audio/mpeg"


async def _run(*argv: str, timeout: float) -> None:
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )
    try:
        await asyncio.wait_for(proc.wait(), timeout)
    except BaseException:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        raise
    if proc.returncode != 0:
        raise TtsUnavailable(f"{Path(argv[0]).name} exited {proc.returncode}")


async def _say(text: str) -> tuple[AsyncIterator[bytes], str]:
    with tempfile.TemporaryDirectory(prefix="tern-tts-") as tmp:
        raw, out = Path(tmp) / "say.aiff", Path(tmp) / "say.mp3"
        # "--" ends option parsing so text beginning with "-" is never read as a flag.
        await _run("say", "-v", _say_voice(), "-o", str(raw), "--", text, timeout=LOCAL_TIMEOUT_S)
        await _run(
            "ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(raw),
            "-ac", "1", "-ar", "24000", "-codec:a", "libmp3lame", "-b:a", "64k", str(out),
            timeout=LOCAL_TIMEOUT_S,
        )  # fmt: skip
        data = out.read_bytes()
    if not data:
        raise TtsUnavailable("say produced no audio")
    return _once(data), "audio/mpeg"


@functools.lru_cache(maxsize=1)
def _kokoro_model(model: str, voices: str) -> Any:
    from kokoro_onnx import Kokoro

    return Kokoro(model, voices)  # loading is slow; keep one instance per process


def _kokoro_render(text: str) -> bytes:
    model, voices = _kokoro_files() or (None, None)
    samples, rate = _kokoro_model(str(model), str(voices)).create(text, voice=_kokoro_voice(), speed=1.0, lang="en-us")
    pcm = (samples.clip(-1.0, 1.0) * 32767).astype("<i2").tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(pcm)
    return buf.getvalue()


async def _kokoro(text: str) -> tuple[AsyncIterator[bytes], str]:
    data = await asyncio.wait_for(asyncio.to_thread(_kokoro_render, text), LOCAL_TIMEOUT_S)
    return _once(data), "audio/wav"


async def _once(data: bytes) -> AsyncIterator[bytes]:
    for i in range(0, len(data), 16384):
        yield data[i : i + 16384]


async def synthesize(text: str, mode: str = "auto") -> tuple[AsyncIterator[bytes], str, str, str]:
    """Pick the best working engine. Returns (audio chunks, media type, engine, voice) or raises TtsUnavailable."""
    global _elevenlabs_down_until
    for engine in available_engines(mode):
        try:
            if engine == "elevenlabs":
                chunks, media = await _elevenlabs(text)
                return chunks, media, engine, _voice_id()
            async with _local_slots:  # bounds concurrent CPU-heavy renders
                if engine == "kokoro":
                    chunks, media = await _kokoro(text)
                    return chunks, media, engine, _kokoro_voice()
                chunks, media = await _say(text)
                return chunks, media, engine, _say_voice()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # engine failed: log the type only, never request/response detail, then fall through
            log.warning("tts engine %s failed: %s", engine, type(exc).__name__ if not isinstance(exc, TtsUnavailable) else exc)
            if engine == "elevenlabs":
                _elevenlabs_down_until = time.monotonic() + ELEVENLABS_COOLDOWN_S
    raise TtsUnavailable("No speech engine is available")


def simulate_enabled() -> bool:
    """Dev/test only: `POST /assistant/voice/simulate` and the UI's `?voiceSim=1` box. Off unless explicitly set."""
    return os.getenv("AMBER_VOICE_SIMULATE", "").strip() == "1"


async def render(text: str, mode: str = "auto") -> dict[str, Any]:
    """Synthesize fully and describe the result with timings (used by the simulated-voice route and tooling)."""
    started = time.perf_counter()
    try:
        chunks, media, engine, voice = await synthesize(text, mode)
    except TtsUnavailable:
        return {"available": False, "fallback": "browser"}
    data, first_ms = bytearray(), None
    async for chunk in chunks:
        if first_ms is None:
            first_ms = round((time.perf_counter() - started) * 1000)
        data += chunk
    return {
        "available": True, "engine": engine, "voice": voice, "media_type": media, "bytes": len(data),
        "ttfb_ms": first_ms, "total_ms": round((time.perf_counter() - started) * 1000),
        "audio_b64": base64.b64encode(bytes(data)).decode("ascii"),
    }  # fmt: skip


# ---------------------------------------------------------------- HTTP


def _error(message: str, status: int, **extra: Any) -> JSONResponse:
    return JSONResponse({"error": {"message": message}, **extra}, status_code=status)


async def speak(request: Request) -> Response:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        return _error("Text is too long.", 413)
    body, size = bytearray(), 0
    async for part in request.stream():
        size += len(part)
        if size > MAX_BODY_BYTES:
            return _error("Text is too long.", 413)
        body += part
    try:
        payload = json.loads(bytes(body) or b"{}")
    except ValueError:
        return _error("Request body must be JSON.", 400)
    if not isinstance(payload, dict):
        return _error("Request body must be a JSON object.", 400)
    text = clean_text(payload.get("text"))
    if not text:
        return _error("Nothing to say.", 422)
    mode = payload.get("engine", "auto")
    if mode not in CLIENT_ENGINES:
        return _error("Unknown engine.", 422)
    try:
        chunks, media, engine, voice = await synthesize(text, mode)
    except TtsUnavailable:
        return _error("Speech is unavailable on the server.", 503, fallback="browser")
    return StreamingResponse(
        chunks,
        media_type=media,
        headers={ENGINE_HEADER: engine, VOICE_HEADER: voice, "Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


async def speak_status(request: Request) -> Response:
    return JSONResponse(tts_status(), headers={"Cache-Control": "no-store"})


def routes() -> list[Route]:
    return [
        Route("/assistant/speak", speak, methods=["POST"]),
        Route("/assistant/speak/status", speak_status),
    ]
