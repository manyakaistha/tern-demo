"""Talkback endpoint behavior. Engine selection runs for real; only the ElevenLabs HTTP call is mocked.

The `say` tests run on macOS with ffmpeg (the fallback path used on a dev machine with no ElevenLabs key).
"""

import base64
import json
import logging

import httpx
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from amberd import assistant_tts as tts
from evals.test_assistant_agentic import live, provider  # noqa: F401  (real REST/auth/engine stack, deterministic model)
from evals.test_e1_enterprise_auth import hdr, ids, stack  # noqa: F401

SECRET = "sk-test-SECRET-must-never-leak"
MP3 = b"ID3\x04\x00\x00\x00\x00\x00\x00" + bytes(range(256)) * 40

needs_say = pytest.mark.skipif(not tts._say_ready(), reason="macOS say + ffmpeg required")


@pytest.fixture
def client(monkeypatch):
    for key in ("ELEVENLABS_API_KEY", "ELEVENLABS_VOICE_ID", "ELEVENLABS_MODEL_ID", "AMBER_KOKORO_MODEL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(tts, "_elevenlabs_down_until", 0.0)
    monkeypatch.setattr(tts, "_transport", None)
    with TestClient(Starlette(routes=tts.routes())) as c:
        yield c


def mock_elevenlabs(monkeypatch, handler):
    seen = []

    def wrapped(request: httpx.Request):
        seen.append(request)
        return handler(request)

    monkeypatch.setattr(tts, "_transport", httpx.MockTransport(wrapped))
    return seen


def test_clean_text_strips_markdown_and_bounds_length():
    raw = "## Heading\n- **Bold** item with [a link](https://x.test/p) and `code`\n```py\nsecret()\n```\nSee https://x.test now."
    out = tts.clean_text(raw)
    assert out == "Heading Bold item with a link and code See now."
    long = ("A sentence that goes on. " * 200)
    cut = tts.clean_text(long)
    assert len(cut) <= tts.MAX_CHARS and cut.endswith(".")
    assert tts.clean_text(None) == "" and tts.clean_text("```x```") == ""


def test_rejects_bad_requests(client):
    assert client.post("/assistant/speak", json={"text": "   "}).status_code == 422
    assert client.post("/assistant/speak", json={"text": "hi", "engine": "nope"}).status_code == 422
    assert client.post("/assistant/speak", content=b"{not json").status_code == 400
    assert client.post("/assistant/speak", content=b"x" * (tts.MAX_BODY_BYTES + 1)).status_code == 413


def test_no_engine_returns_503_with_browser_fallback(client, monkeypatch):
    monkeypatch.setattr(tts, "_say_ready", lambda: False)
    status = client.get("/assistant/speak/status").json()
    assert status["available"] is False and status["engine"] is None and status["fallback"] == "browser"
    resp = client.post("/assistant/speak", json={"text": "Hello there."})
    assert resp.status_code == 503
    assert resp.json()["fallback"] == "browser"
    assert tts.ENGINE_HEADER not in resp.headers


@needs_say
def test_without_key_falls_back_to_real_local_audio(client, tmp_path):
    status = client.get("/assistant/speak/status").json()
    assert status["engine"] == "say" and status["available"] is True
    resp = client.post("/assistant/speak", json={"text": "Good morning. You have two requests to review."})
    assert resp.status_code == 200
    assert resp.headers[tts.ENGINE_HEADER] == "say"
    assert resp.headers["content-type"] == "audio/mpeg"
    assert len(resp.content) > 2000
    assert resp.content[:3] == b"ID3" or resp.content[0] == 0xFF  # mp3 container or frame sync


@needs_say
def test_elevenlabs_success_streams_through_and_never_leaks_key(client, monkeypatch, caplog):
    monkeypatch.setenv("ELEVENLABS_API_KEY", SECRET)
    monkeypatch.setenv("ELEVENLABS_VOICE_ID", "voiceXYZ")
    seen = mock_elevenlabs(monkeypatch, lambda r: httpx.Response(200, content=MP3, headers={"content-type": "audio/mpeg"}))
    caplog.set_level(logging.DEBUG)
    resp = client.post("/assistant/speak", json={"text": "**Hello** [there](https://x.test)."})
    assert resp.status_code == 200
    assert resp.headers[tts.ENGINE_HEADER] == "elevenlabs" and resp.headers[tts.VOICE_HEADER] == "voiceXYZ"
    assert resp.content == MP3
    (req,) = seen
    assert req.url.path == "/v1/text-to-speech/voiceXYZ/stream"
    assert req.url.params["output_format"].startswith("mp3_")
    assert req.headers["xi-api-key"] == SECRET
    sent = json.loads(req.content)
    assert sent == {"text": "Hello there.", "model_id": tts.DEFAULT_MODEL_ID}
    assert SECRET not in caplog.text and SECRET not in str(resp.headers) and SECRET not in resp.text.replace("\x00", "")
    assert SECRET not in json.dumps(client.get("/assistant/speak/status").json())


@needs_say
def test_elevenlabs_error_falls_back_then_cools_down(client, monkeypatch, caplog):
    monkeypatch.setenv("ELEVENLABS_API_KEY", SECRET)
    seen = mock_elevenlabs(monkeypatch, lambda r: httpx.Response(401, json={"detail": f"bad key {SECRET}"}))
    caplog.set_level(logging.DEBUG)
    first = client.post("/assistant/speak", json={"text": "Fallback please."})
    assert first.status_code == 200 and first.headers[tts.ENGINE_HEADER] == "say"
    second = client.post("/assistant/speak", json={"text": "Again."})
    assert second.headers[tts.ENGINE_HEADER] == "say"
    assert len(seen) == 1  # cooldown: the second turn did not pay for another failed upstream call
    assert SECRET not in caplog.text
    assert client.get("/assistant/speak/status").json()["engine"] == "say"


def test_elevenlabs_error_with_no_local_engine_is_503(client, monkeypatch):
    monkeypatch.setenv("ELEVENLABS_API_KEY", SECRET)
    monkeypatch.setattr(tts, "_say_ready", lambda: False)
    mock_elevenlabs(monkeypatch, lambda r: httpx.Response(500))
    resp = client.post("/assistant/speak", json={"text": "Hello."})
    assert resp.status_code == 503 and resp.json()["fallback"] == "browser"


@needs_say
def test_local_mode_skips_elevenlabs_even_with_key(client, monkeypatch):
    monkeypatch.setenv("ELEVENLABS_API_KEY", SECRET)
    seen = mock_elevenlabs(monkeypatch, lambda r: httpx.Response(200, content=MP3))
    resp = client.post("/assistant/speak", json={"text": "Local only.", "engine": "local"})
    assert resp.headers[tts.ENGINE_HEADER] == "say" and not seen
    assert client.get("/assistant/speak/status").json()["engines"][0] == "elevenlabs"


@pytest.mark.anyio
async def test_voice_simulate_is_off_by_default_and_runs_real_voice_turns(live, provider, monkeypatch):
    stack = live
    mine = hdr(stack.ids.amy[1])
    url = "/api/assistant/voice/simulate"
    monkeypatch.delenv("AMBER_VOICE_SIMULATE", raising=False)
    assert (await stack.http.post(url, headers=mine, json={"text": "What is waiting for review?"})).status_code == 404
    assert provider == []  # disabled means no assistant turn ran

    monkeypatch.setenv("AMBER_VOICE_SIMULATE", "1")
    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
    assert (await stack.http.post(url, headers=mine, json={"text": "  "})).status_code == 422
    first = await stack.http.post(url, headers=mine, json={"text": "What is waiting for review?"})
    assert first.status_code == 200, first.text
    turn = first.json()
    thread_id = turn["reply"]["thread_id"]
    assert turn["spoken_text"] and turn["spoken_text"] == tts.clean_text(turn["reply"]["spoken_summary"])
    if tts._say_ready():
        speech = turn["tts"]
        assert speech["available"] and speech["engine"] == "say" and speech["ttfb_ms"] is not None
        audio = base64.b64decode(speech["audio_b64"])
        assert len(audio) == speech["bytes"] > 2000 and (audio[:3] == b"ID3" or audio[0] == 0xFF)
    else:
        assert turn["tts"] == {"available": False, "fallback": "browser"}

    second = await stack.http.post(url, headers=mine, json={"text": "Show me the evidence", "thread_id": thread_id, "speak": False})
    assert second.status_code == 200 and second.json()["reply"]["thread_id"] == thread_id and second.json()["tts"] is None
    messages = (await stack.http.get(f"/api/assistant/threads/{thread_id}", headers=mine)).json()["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant", "user", "assistant"]
    assert {m.get("input_mode") for m in messages if m["role"] == "user"} == {"voice"}
    # The simulated utterance is a user turn in the caller's own scope: another user cannot read the thread.
    assert (await stack.http.get(f"/api/assistant/threads/{thread_id}", headers=hdr(stack.ids.bob[1]))).status_code == 404


@pytest.mark.anyio
async def test_speak_routes_work_for_scoped_identities(live, monkeypatch):
    """Enterprise (identity) auth allow-lists assistant routes: talkback must be on that list."""
    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
    mine = hdr(live.ids.amy[1])
    status = await live.http.get("/api/assistant/speak/status", headers=mine)
    assert status.status_code == 200 and "engines" in status.json()
    resp = await live.http.post("/api/assistant/speak", headers=mine, json={"text": "Your review is ready."})
    if tts._say_ready():
        assert resp.status_code == 200 and resp.headers[tts.ENGINE_HEADER] == "say" and len(resp.content) > 2000
    else:
        assert resp.status_code == 503 and resp.json()["fallback"] == "browser"
    assert (await live.http.post("/api/assistant/speak", json={"text": "x"})).status_code == 401
