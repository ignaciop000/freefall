"""Actual loopback brain using an HTTP/SSE fixture, never an actual model.

Only the Rust test's fake input backend receives commands. The production
scripted-provider Drive restriction is unchanged.
"""

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

from websockets.asyncio.server import serve

from freefall.config import Config
from freefall.server import Hub, take_owner_token


def event(text):
    return ("data: " + json.dumps({"choices": [{"delta": {"content": text}}]}) + "\r\n\r\n").encode()


async def main():
    os.environ.pop("FREEFALL_OPENAI_COMPATIBLE_BASE_URL", None)
    os.environ.pop("OPENAI_COMPATIBLE_API_KEY", None)
    script = Path(__file__).with_name("clipboard_refusal.txt").read_text(encoding="utf-8")
    payload = event(script) + b"data: [DONE]\r\n\r\n"
    calls = 0
    disconnect = sys.argv[1] == "disconnect"

    async def model(reader, writer):
        nonlocal calls
        try:
            async with asyncio.timeout(5):
                head = await reader.readuntil(b"\r\n\r\n")
                assert head.startswith(b"POST /v1/chat/completions HTTP/")
                assert b"authorization:" not in head.lower()
                length = next(
                    int(line.split(b":", 1)[1])
                    for line in head.lower().split(b"\r\n")
                    if line.startswith(b"content-length:")
                )
                body = json.loads(await reader.readexactly(length))
                assert body["model"] == "fixture-vision"
                calls += 1
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                    + f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode()
                    + (event("press ctrl+c\n") if disconnect else payload)
                )
                await writer.drain()
                if disconnect:
                    # Only truncate after the actual brain has acknowledged the
                    # fake client's copy. No paste line reaches the parser.
                    while not any(any(action[2] == "press ctrl+c" for action in s.acted) for s in hub.sessions):
                        await asyncio.sleep(0.01)
        finally:
            writer.close()
            await writer.wait_closed()

    with tempfile.TemporaryDirectory(prefix="freefall-clipboard-fixture-") as data:
        # This fixture has no physical input at all. Isolate the real acting
        # lock (fixed to Path.home()) from concurrent synthetic test brains.
        # Do not disable or patch the production lock.
        os.environ.update(HOME=data, USERPROFILE=data, APPDATA=data, LOCALAPPDATA=data)
        async with await asyncio.start_server(model, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            cfg = Config(
                provider="openai-compatible:fixture-vision",
                decider="local",
                stt="off",
                data_dir=data,
                base_urls={"openai-compatible": f"http://127.0.0.1:{port}/v1"},
            )
            token = take_owner_token()
            assert token, "fixture requires owner proof"
            hub = Hub(cfg, owner_token=token)
            async with serve(hub.websocket, "127.0.0.1", 0, max_size=8 << 20, origins=[None]) as ws:
                print(f"PORT {ws.sockets[0].getsockname()[1]}", flush=True)
                await asyncio.get_running_loop().run_in_executor(None, sys.stdin.read)
            assert calls == 1, f"expected exactly one localhost model request, got {calls}"


if __name__ == "__main__":
    asyncio.run(main())
