"""Push-to-talk errors should say which part failed, even in the 40-character overlay."""

import asyncio
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from freefall.audio import local_speech, stt
from freefall.config import Config
from freefall.server.session import Session

SPEECH = b"\x00\x10\x00\xf0" * 80


@pytest.fixture
def session():
    s = Session(Config(stt="openai-compatible:test"))
    s.emit = AsyncMock()
    yield s
    asyncio.run(s.close())


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (503, "HTTP 503"),
        (httpx.ReadTimeout("private address"), "timed out"),
        (httpx.ConnectError("private address"), "reach"),
        (httpx.ReadError("private address"), "connection"),
        (RuntimeError("private provider detail"), "Transcription failed"),
    ],
)
def test_transcription_failure_and_retry(session, monkeypatch, failure, reason):
    session.start = AsyncMock()
    replies = iter([failure, 200])

    def respond(request):
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return httpx.Response(reply, json={"text": "try again"} if reply == 200 else {"error": "private response"})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            monkeypatch.setattr(stt, "client", lambda _: client)
            await session.listen(SPEECH)
            session.start.assert_not_awaited()
            session.emit.assert_awaited_once()
            message = session.emit.await_args.kwargs["message"]
            assert reason in message[:40] and "private" not in message

            await session.listen(SPEECH)
            session.start.assert_awaited_once()
            assert session.start.await_args.args[0] == "try again"

    asyncio.run(run())


def test_on_device_failure_hides_model_details_but_keeps_setup_advice(session):
    session.cfg.stt = "whisper:small"
    for failure, message in (
        (RuntimeError("private path"), "On-device speech failed. Try typing."),
        (local_speech.LocalSpeechError("Download the model"), "Download the model"),
    ):
        session.emit.reset_mock()
        with patch.object(local_speech, "_run", side_effect=failure):
            asyncio.run(session.listen(SPEECH))
        session.emit.assert_awaited_once_with("error", code="audio", message=message, speech_fallback=True)


def test_local_whisper_connection_error_does_not_show_the_address(session, monkeypatch):
    session.cfg.stt = "whisper-local"
    monkeypatch.setenv("FREEFALL_WHISPER_LOCAL_BASE_URL", "http://127.0.0.1:8178/v1")

    def offline(request):
        raise httpx.ConnectError("private address")

    monkeypatch.setattr(
        stt.LocalWhisper, "_client", lambda _: httpx.AsyncClient(transport=httpx.MockTransport(offline))
    )
    asyncio.run(session.listen(SPEECH))
    # #544: names the missing local server (port public #628), still without the address.
    session.emit.assert_awaited_once_with(
        "error", code="audio", message="No local Whisper server. See Settings.", speech_fallback=True
    )


@pytest.mark.parametrize(
    ("text", "action", "message"),
    [
        ("private", "start", "Speech recognized. Task did not start."),
        ("stop", "stop", "Heard stop. Could not stop the task."),
    ],
)
def test_error_after_transcription_does_not_blame_speech(session, text, action, message):
    session.cfg.stt = f"fake:{text}"
    with patch.object(session, action, side_effect=RuntimeError("HTTP 503 private planner error")) as attempt:
        asyncio.run(session.listen(SPEECH))
        attempt.assert_awaited_once()
    session.emit.assert_awaited_once_with("error", code="audio", message=message)


@pytest.mark.parametrize("vendor", ["openai-compatible", "gemini", "deepseek"])
@pytest.mark.parametrize("status", [302, 307, 308])
@pytest.mark.parametrize("follow", [False, True])
def test_non_success_speech_response_never_starts_task(session, monkeypatch, vendor, status, follow):
    session.start = AsyncMock()
    session.cfg.stt = vendor + ":fixture"
    selected = "https://speech.invalid/v1"
    transcript = "open synthetic fixture"
    destination = "https://redirect.invalid/private"
    requests = []
    body = {"text": transcript, "candidates": [{"content": {"parts": [{"text": transcript}]}}]}

    def respond(req):
        requests.append(str(req.url))
        if str(req.url) == destination:
            return httpx.Response(200, json=body)
        return httpx.Response(status, headers={"location": destination}, json=body)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond), follow_redirects=follow) as http:
            monkeypatch.setattr(stt, "client", lambda _: http)
            monkeypatch.setattr(local_speech, "downloaded", lambda **_: None)
            if vendor == "gemini":
                rec = stt.GeminiTranscription("fixture", "synthetic-key", selected)
            elif vendor == "deepseek":
                rec = stt.DeepSeekTranscription("synthetic-key", selected)
            else:
                rec = stt.OpenAITranscription("fixture", "synthetic-key", selected, vendor)
            monkeypatch.setattr(session, "speech", lambda: rec)
            await session.listen(SPEECH)
            session.start.assert_not_awaited()
            assert len(requests) == 1 and requests[0].startswith(selected)
            session.emit.assert_awaited_once()
            message = session.emit.await_args.kwargs["message"]
            assert f"HTTP {status}" in message and transcript not in message
            assert destination not in session.last_error and transcript not in session.last_error

    asyncio.run(run())
