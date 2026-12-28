"""W20/W22: real HTTP/SSE transport to an isolated model-server fixture.

Both listeners bind ephemeral loopback ports. No model, capture, input, real
key, external network traffic, or vendor API. The fixture is not llama.cpp and
therefore proves the wire contract, not a specific model's vision capability.
"""
from __future__ import annotations

import asyncio
from base64 import b64decode
from io import BytesIO
import json

from PIL import Image
import pytest

from freefall.config import Config
from freefall.providers import _http, get_provider
from freefall.types import Frame
from test_brain import DISPLAY, make


@pytest.mark.parametrize("vendor", ["openai-compatible", "lmstudio"])
@pytest.mark.parametrize(
    "suffix,request_target",
    [
        ("", "/v1/chat/completions"),
        ("?tenant=fixture", "/v1/chat/completions?tenant=fixture"),
        ("/#section", "/v1/chat/completions"),
        ("/?tenant=a%2Fb&prefix=fixture/#section", "/v1/chat/completions?tenant=a%2Fb&prefix=fixture/"),
        ("/?prefix=fixture/", "/v1/chat/completions?prefix=fixture/"),
    ],
)
def test_local_compatible_stream_uses_selected_endpoint_and_not_environment_proxy(
    monkeypatch, vendor, suffix, request_target
):
    async def run():
        calls, proxy_calls = [], []
        image = BytesIO()
        Image.new("RGB", (1280, 831), (47, 83, 121)).save(image, "JPEG")
        jpeg = image.getvalue()

        async def serve(reader, writer):
            try:
                lines = (await reader.readuntil(b"\r\n\r\n")).decode("ascii").split("\r\n")
                headers = dict(line.split(": ", 1) for line in lines[1:] if line)
                headers = {key.lower(): val for key, val in headers.items()}
                body = json.loads(await reader.readexactly(int(headers["content-length"])))
                calls.append((lines[0], headers, body))
                events = [
                    {"choices": [{"delta": {"content": 'done "Fixture'}}]},
                    {"choices": [{"delta": {"content": ' title"\n'}}]},
                    {"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 4}},
                ]
                data = ("".join(f"data: {json.dumps(event)}\r\n\r\n" for event in events)
                        + "data: [DONE]\r\n\r\n").encode("ascii")
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                             + f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode("ascii"))
                # Break bytes independently of JSON / SSE event boundaries.
                for offset in range(0, len(data), 13):
                    writer.write(data[offset:offset + 13])
                    await writer.drain()
                    await asyncio.sleep(0)
            finally:
                writer.close()
                await writer.wait_closed()

        async def proxy(reader, writer):
            try:
                proxy_calls.append(await reader.readuntil(b"\r\n\r\n"))
                writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        async with (await asyncio.start_server(serve, "127.0.0.1", 0)) as model_server, (
            await asyncio.start_server(proxy, "127.0.0.1", 0)
        ) as proxy_server:
            port = model_server.sockets[0].getsockname()[1]
            proxy_port = proxy_server.sockets[0].getsockname()[1]
            for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
                monkeypatch.setenv(key, f"http://127.0.0.1:{proxy_port}")
            monkeypatch.setenv("NO_PROXY", "")
            monkeypatch.setenv("no_proxy", "")
            # Override inherited keys/addresses only for this synthetic provider.
            for name in ("OPENAI_COMPATIBLE_API_KEY", "LMSTUDIO_API_KEY", "OPENAI_API_KEY"):
                monkeypatch.setenv(name, "synthetic-not-a-secret")
            monkeypatch.delenv("FREEFALL_OPENAI_COMPATIBLE_BASE_URL", raising=False)
            monkeypatch.delenv("FREEFALL_LMSTUDIO_BASE_URL", raising=False)
            cfg = Config(base_urls={vendor: f"http://127.0.0.1:{port}/v1{suffix}"})
            brain, _, backend, _ = make("", verify_done=False)
            brain.provider = get_provider(f"{vendor}:fixture-vision", cfg)
            assert brain.provider.base_url == cfg.base_url(vendor)
            brain.ring.push(Frame(jpeg, 1280, 831, brain.clock.now(), display=DISPLAY))
            try:
                result = await asyncio.wait_for(brain.run("Read the fixture title"), timeout=10)
                assert result.status == "done"
                assert result.summary == "Fixture title"
                assert not backend.posted
                assert len(calls) == 1 and not proxy_calls
                request_line, headers, body = calls[0]
                assert request_line == f"POST {request_target} HTTP/1.1"
                assert headers["host"] == f"127.0.0.1:{port}"
                assert headers.get("authorization") in (None, "Bearer synthetic-not-a-secret")
                assert body["model"] == "fixture-vision" and body["stream"] is True
                urls = [part["image_url"]["url"] for message in body["messages"]
                        if isinstance(message["content"], list) for part in message["content"]
                        if part["type"] == "image_url"]
                assert len(urls) == 1
                prefix, data = urls[0].split(",", 1)
                assert prefix == "data:image/jpeg;base64"
                assert b64decode(data) == jpeg
            finally:
                await _http.aclose_all()

    asyncio.run(run())


@pytest.mark.parametrize("separator", ["\u0085", "\u2028", "\u2029"])
@pytest.mark.parametrize("eol", ["\n", "\r\n", "\r"])
def test_utf8_separators_are_model_content_not_sse_line_endings(separator, eol):
    from freefall.providers.base import Message
    from freefall.providers.openai_compatible import OpenAICompatibleProvider

    async def run():
        deltas = ["before|", f"x{separator}y", "|after"]
        requests = []

        async def serve(reader, writer):
            try:
                head = await reader.readuntil(b"\r\n\r\n")
                length = next(
                    int(line.split(b":", 1)[1])
                    for line in head.lower().split(b"\r\n")
                    if line.startswith(b"content-length:")
                )
                requests.append(json.loads(await reader.readexactly(length)))
                events = [
                    json.dumps({"choices": [{"delta": {"content": delta}}]}, ensure_ascii=False)
                    for delta in deltas
                ] + ["[DONE]"]
                body = "".join(f"data: {event}{eol}{eol}" for event in events).encode("utf-8")
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                )
                for value in body:
                    writer.write(bytes([value]))
                    await writer.drain()
                    await asyncio.sleep(0)
            finally:
                writer.close()
                await writer.wait_closed()

        async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            provider = OpenAICompatibleProvider("fixture", None, f"http://127.0.0.1:{port}/v1")
            try:
                async with asyncio.timeout(10):
                    got = [text async for text in provider.stream([Message("user", "synthetic")])]
                assert len(requests) == 1 and requests[0]["model"] == "fixture"
                assert got == deltas
            finally:
                await _http.aclose_all()

    asyncio.run(run())


@pytest.mark.parametrize("status", [302, 307, 308])
@pytest.mark.parametrize("stream_body", [False, True])
def test_redirect_response_never_runs_body_or_forwards_frame(status, stream_body):
    """Both endpoints are synthetic loopback listeners, never a real model."""
    from freefall.providers.openai_compatible import OpenAICompatibleProvider

    async def run():
        selected, redirected = [], []
        token = "synthetic-not-a-secret"
        image = BytesIO()
        Image.new("RGB", (1280, 831), (47, 83, 121)).save(image, "JPEG")
        jpeg = image.getvalue()
        marker = "synthetic-redirect-location"
        event = {"choices": [{"delta": {"content": 'done "redirect body"\n'}}]}
        response = (f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n").encode() if stream_body else b""

        async def destination(reader, writer):
            redirected.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        async with await asyncio.start_server(destination, "127.0.0.1", 0) as other:
            other_port = other.sockets[0].getsockname()[1]

            async def serve(reader, writer):
                try:
                    head = await reader.readuntil(b"\r\n\r\n")
                    length = next(
                        int(line.split(b":", 1)[1])
                        for line in head.lower().split(b"\r\n")
                        if line.startswith(b"content-length:")
                    )
                    selected.append((head, await reader.readexactly(length)))
                    writer.write(
                        f"HTTP/1.1 {status} Redirect\r\n"
                        f"Location: http://127.0.0.1:{other_port}/{marker}\r\n"
                        "Content-Type: text/event-stream\r\n"
                        f"Content-Length: {len(response)}\r\nConnection: close\r\n\r\n".encode("ascii")
                        + response
                    )
                    await writer.drain()
                finally:
                    writer.close()
                    await writer.wait_closed()

            async with await asyncio.start_server(serve, "127.0.0.1", 0) as model:
                port = model.sockets[0].getsockname()[1]
                brain, _, backend, _ = make("", verify_done=False)
                brain.provider = OpenAICompatibleProvider("fixture", token, f"http://127.0.0.1:{port}/v1")
                brain.ring.push(Frame(jpeg, 1280, 831, brain.clock.now(), display=DISPLAY))
                try:
                    result = await asyncio.wait_for(brain.run("Read the fixture title"), timeout=10)
                    assert len(selected) == 1 and not redirected
                    head, body = selected[0]
                    assert b"POST /v1/chat/completions HTTP/1.1" in head
                    assert f"Bearer {token}".encode() in head
                    assert b"data:image/jpeg;base64" in body
                    assert result.status == "error" and result.commands == 0 and not backend.posted
                    assert f"HTTP {status}" in result.error and "redirect" in result.error.lower()
                    assert marker not in result.error and token not in result.error
                finally:
                    await _http.aclose_all()

    asyncio.run(run())
