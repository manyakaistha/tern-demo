"""Mocked provider protocol tests; no network, model, or transcription calls."""

import asyncio
import json
import signal
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from amberd import assistant_providers as p


SUGGESTIONS = [
    {"label": "Review", "prompt": "What needs review?"},
    {"label": "Evidence", "prompt": "What evidence is available?"},
]


def test_unconfigured_and_bounded(monkeypatch):
    for key in (
        "AMBER_ASSISTANT_PROVIDER",
        "AMBER_LLM_PROVIDERS",
        "AMBER_TRANSCRIPTION_PROVIDER",
    ):
        monkeypatch.delenv(key, raising=False)
    assert not p.assistant_status()["chat"]["available"]
    assert not p.assistant_status()["voice"]["available"]
    with pytest.raises(p.AssistantUnavailable):
        asyncio.run(p.generate_reply("Explain this", [], {}))
    with pytest.raises(ValueError):
        asyncio.run(p.transcribe_audio(b"x" * (p.MAX_AUDIO + 1), "a", "audio/webm"))


def test_structured_actions_are_only_server_issued():
    data = {
        "text": "Review it",
        "sections": [],
        "action_ids": ["real", "fake", "real"],
        "suggestions": SUGGESTIONS,
        "spoken_summary": "Ready.",
        "intents": [],
    }
    assert p._validate_reply(data, {"actions": [{"id": "real"}]})["action_ids"] == [
        "real"
    ]
    with pytest.raises(p.AssistantUnavailable):
        p._validate_reply({"text": "wrong"}, {})


def test_codex_protocol_and_schema(monkeypatch):
    monkeypatch.setenv("AMBER_ASSISTANT_PROVIDER", "codex")
    monkeypatch.setenv("SHOULD_NOT_LEAK", "secret")
    monkeypatch.setattr(p.shutil, "which", lambda _: "/bin/codex")
    captured = {}

    async def create(*argv, **kwargs):
        captured.update(argv=argv, kwargs=kwargs)

        class Process:
            returncode = 0

            async def communicate(self, payload):
                captured["prompt"] = payload.decode()
                output = argv[argv.index("-o") + 1]
                with open(output, "w", encoding="utf-8") as f:
                    json.dump(
                        {
                            "text": "Ready",
                            "sections": [],
                            "action_ids": ["fake"],
                            "suggestions": SUGGESTIONS,
                            "spoken_summary": "Ready.",
                            "intents": [],
                        },
                        f,
                    )

            async def wait(self):
                pass

            def kill(self):
                pass

        return Process()

    monkeypatch.setattr(p.asyncio, "create_subprocess_exec", create)
    answer = asyncio.run(
        p.generate_reply("Explain it", [], {"actions": [], "page_context": "Example"})
    )
    assert answer["text"] == "Ready" and answer["action_ids"] == []
    assert answer["model"] == "gpt-6.1-terra"
    assert captured["argv"][captured["argv"].index("--sandbox") + 1] == "read-only"
    assert (
        "--ignore-user-config" in captured["argv"] and "--ephemeral" in captured["argv"]
    )
    assert "SHOULD_NOT_LEAK" not in captured["kwargs"]["env"]
    assert "Example" in captured["prompt"]


def test_codex_retries_a_reaped_timeout(monkeypatch, tmp_path):
    monkeypatch.setenv("AMBER_ASSISTANT_PROVIDER", "codex")
    monkeypatch.setenv("AMBER_ASSISTANT_DIAGNOSTICS_DIR", str(tmp_path))
    monkeypatch.setattr(p.shutil, "which", lambda _: sys.executable)
    monkeypatch.setattr(p, "_CODEX_ATTEMPT_TIMEOUTS", (1, 5))
    processes = []
    spawn = asyncio.create_subprocess_exec
    reply = json.dumps({
        "text": "Ready",
        "sections": [],
        "action_ids": [],
        "suggestions": SUGGESTIONS,
        "spoken_summary": "Ready.",
        "intents": [],
    })

    async def create(*argv, **kwargs):
        output = Path(argv[argv.index("-o") + 1])
        if not processes:
            command = "import sys, time; print('stalled', file=sys.stderr, flush=True); time.sleep(30)"
        else:
            assert len(processes) == 1
            assert processes[0].returncode == -signal.SIGKILL
            command = "from pathlib import Path; import sys; Path(sys.argv[1]).write_text(sys.argv[2])"
        process = await spawn(sys.executable, "-c", command, str(output), reply, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(p.asyncio, "create_subprocess_exec", create)
    answer = asyncio.run(p.generate_reply("Explain the review", [], {}))
    assert answer["text"] == "Ready"
    assert [process.returncode for process in processes] == [-signal.SIGKILL, 0]
    (stderr,) = tmp_path.glob("codex-*.stderr")
    assert stderr.read_text() == "stalled\n"


def test_multipart_file_last_and_no_error_leak(monkeypatch):
    monkeypatch.setenv("AMBER_TRANSCRIPTION_PROVIDER", "xai")
    monkeypatch.setenv("XAI_API_KEY", "secret-key")

    def fail(request, timeout):
        body = request.data
        assert body.index(b'name="model"') < body.index(b'name="file"')
        assert b"grok-voice-transcribe-2.0" in body and b'name="format"' in body
        raise RuntimeError("secret-key")

    monkeypatch.setattr(p.urllib.request, "urlopen", fail)
    with pytest.raises(p.AssistantUnavailable, match="Transcription failed") as exc:
        asyncio.run(p.transcribe_audio(b"audio", "ignored\r\nheader", "audio/webm"))
    assert "secret-key" not in str(exc.value)


def test_remote_success(monkeypatch):
    monkeypatch.setenv("AMBER_TRANSCRIPTION_PROVIDER", "groq")
    monkeypatch.setenv("GROQ_API_KEY", "dummy")

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def read(self, size):
            return b'{"text":"hello"}'

    def send(request, timeout):
        assert request.full_url == "https://api.groq.com/openai/v1/audio/transcriptions"
        assert b"whisper-large-v3-turbo" in request.data
        return Response()

    monkeypatch.setattr(p.urllib.request, "urlopen", send)
    assert asyncio.run(p.transcribe_audio(b"audio", "voice.webm", "audio/webm")) == {
        "text": "Hello.",
        "provider": "groq",
    }


def test_system_prompt_requires_display_names_full_dates_and_revision_naming():
    for phrase in (
        "display names",
        "supplier_names",
        "month, day, and year",
        "Revision A",
        "need date",
        "budget cap",
        "grounded in the snapshot",
    ):
        assert phrase in p.SYSTEM
