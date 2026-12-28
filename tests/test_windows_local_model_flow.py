"""W20/W06: real localhost HTTP + app WebSocket with synthetic Windows frames.

The fake desktop only acknowledges dry-run commands; nothing touches the OS.
The HTTP fixture streams model text but does not run any model.
"""

import asyncio
import json
from base64 import b64decode

import pytest

from brain_host import as_brain_host
from freefall.config import Config
from freefall.providers import _http
from freefall.server import Hub
from test_server import ack, frame, send, until
from ws_test_server import APP_OWNER_TOKEN, owner_fields, socket_dir, ws_connection


def event(text):
    return ("data: " + json.dumps({"choices": [{"delta": {"content": text}}]}) + "\r\n\r\n").encode()


@pytest.mark.parametrize("outcome", ["completed", "stop-during-stream", "disconnect-after-ack"])
def test_windows_local_model_stream_task_and_stop(monkeypatch, tmp_path, outcome):
    as_brain_host(monkeypatch, "windows")

    async def run():
        requests, command_ids, handlers = [], [], []
        release_tail, handler_done, peer_closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        # First action is split across SSE events; later actions cannot be
        # dispatched before or after an explicit stop while the stream stalls.
        first = event("click 4") + event(" 6\n")
        tail = event("click 10 12\n") + event('done "Fixture planned"\n') + b"data: [DONE]\r\n\r\n"

        async def model(reader, writer):
            handlers.append(asyncio.current_task())
            try:
                head = await reader.readuntil(b"\r\n\r\n")
                length = next(int(line.split(b":", 1)[1]) for line in head.lower().split(b"\r\n")
                              if line.startswith(b"content-length:"))
                requests.append((head, json.loads(await reader.readexactly(length))))
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                             + f"Content-Length: {len(first) + len(tail)}\r\nConnection: close\r\n\r\n".encode())
                for start in range(0, len(first), 7):
                    writer.write(first[start:start + 7])
                    await writer.drain()
                    await asyncio.sleep(0)
                await release_tail.wait()
                if outcome == "completed":
                    writer.write(tail)
                    await writer.drain()
                elif outcome == "stop-during-stream":
                    # The client must cancel the real HTTP read, not simply
                    # stop accepting model tokens while the socket stays open.
                    if not await reader.read(1):
                        peer_closed.set()
            except (BrokenPipeError, ConnectionResetError):
                if outcome == "stop-during-stream":
                    peer_closed.set()
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                handler_done.set()

        async def command(ws, line):
            # until() itself fails if a computer.commands event is seen
            # while waiting for a different event. Validate whole batches.
            cmds = (await until(ws, "computer.commands"))["cmds"]
            assert len(cmds) == 1
            c = cmds[0]
            assert c["line"] == line and c["mode"] == "dry-run"
            assert c["cmd_id"] not in command_ids
            command_ids.append(c["cmd_id"])
            return c

        async with await asyncio.start_server(model, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            monkeypatch.delenv("FREEFALL_OPENAI_COMPATIBLE_BASE_URL", raising=False)
            monkeypatch.delenv("OPENAI_COMPATIBLE_API_KEY", raising=False)
            cfg = Config(provider="openai-compatible:fixture-vision", decider="local", stt="off",
                         data_dir=str(tmp_path), base_urls={"openai-compatible": f"http://127.0.0.1:{port}/v1"})
            hub = Hub(cfg, owner_token=APP_OWNER_TOKEN)
            try:
                async with asyncio.timeout(12):
                    with socket_dir() as tmp:
                        async with ws_connection(hub.websocket, tmp + "/ws") as ws:
                            await send(ws, "session.create", mode="dry-run", modes=["dry-run"],
                                       platform="windows", capabilities=["task.outcome"],
                                       **owner_fields(APP_OWNER_TOKEN))
                            created = await until(ws, "session.created")
                            assert created["provider"] == "openai-compatible:fixture-vision"
                            assert created["decider"] == "local" and created["screen_local"] is True
                            assert created["task_outcome"] is True
                            assert requests == []
                            await until(ws, "computer.label.updated", label="Listening")
                            original = frame(17)
                            await ws.send(original)
                            await send(ws, "media.frame.meta", seq=17, display=7)
                            s = next(s for s in hub.sessions if s.id == created["session"])
                            await s.ring.wait_first()
                            await send(ws, "input.text.append", text="Plan the two fixture clicks")
                            started = await until(ws, "task.updated", state="active")
                            c = await command(ws, "click 4 6")
                            assert not release_tail.is_set()
                            await ack(ws, c)
                            clock = await until(ws, "clock.report")
                            assert clock["cmd_id"] == c["cmd_id"]
                            for metric in ("net", "inf", "line", "disp"):
                                assert clock[metric] is not None and clock[metric] >= 0
                            if outcome == 'stop-during-stream':
                                await send(ws, "computer.input.nack", scope="escape", cmd_ids=[])
                                terminal = await until(ws, "task.updated", state="stopped")
                                assert terminal["outcome"] == "stopped"
                                assert s.job.done()
                                release_tail.set()
                            elif outcome == 'disconnect-after-ack':
                                # The server advertised the whole stream but closes after
                                # the first acknowledged line. Never retry that line.
                                release_tail.set()
                                failure = await until(ws, "error")
                                assert failure["message"] and failure["code"] == "error"
                                terminal = await until(ws, "task.updated", state="stopped")
                                assert terminal["outcome"] == "stopped"
                            else:
                                release_tail.set()
                                for line in ("click 10 12", 'done "Fixture planned"'):
                                    c = await command(ws, line)
                                    await ack(ws, c)
                                terminal = await until(ws, "task.updated", state="done")
                                assert terminal["outcome"] == "completed"
                            assert terminal["task_id"] == started["task_id"]
                            assert terminal["origin"] == "user"
                            await handler_done.wait()
                            assert s.job.done()
                            if outcome == "stop-during-stream":
                                assert peer_closed.is_set()
                            # Bounded quiet period after both job and HTTP handler
                            # have ended. This does not prove every possible race.
                            with pytest.raises(TimeoutError):
                                async with asyncio.timeout(0.2):
                                    while True:
                                        message = json.loads(await ws.recv())
                                        assert message["type"] != "computer.commands"
                                        if message["type"] == "task.updated" and outcome != "completed":
                                            assert message["data"]["state"] != "done"
                            if outcome != "completed":
                                assert [a[2] for a in s.acted] == ["click 4 6"]
                                assert len(command_ids) == 1
                            else:
                                assert [a[2] for a in s.acted] == ["click 4 6", "click 10 12"]
                                assert len(command_ids) == 3
                            assert not s.pending
                            assert s.ring.newest().seq == 17  # fixture sent no new frame
                            assert len(requests) == 1
                            head, body = requests[0]
                            assert head.startswith(b"POST /v1/chat/completions HTTP/1.1")
                            assert b"authorization:" not in head.lower()
                            assert body["stream"] is True
                            assert body["model"] == "fixture-vision"
                            images = [p["image_url"]["url"] for m in body["messages"]
                                      if isinstance(m["content"], list) for p in m["content"]
                                      if p["type"] == "image_url"]
                            assert len(images) == 1
                            from freefall.server.session import HEADER
                            assert b64decode(images[0].split(",", 1)[1]) == original[HEADER.size:]
            finally:
                release_tail.set()
                await _http.aclose_all()
                for handler in handlers:
                    if not handler.done():
                        handler.cancel()
                await asyncio.gather(*handlers, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize("marked,opted", [(True, True), (False, True), (True, False)],
                         ids=["explicit-question", "ordinary-question-text", "legacy-client"])
def test_windows_local_model_bar_history_round_trip(monkeypatch, tmp_path, marked, opted):
    """Three independent app connections model the bar's one-task lifecycle."""
    as_brain_host(monkeypatch, "windows")
    from freefall.server.session import ANSWERS_HINT, HISTORY_END, HISTORY_START

    request = "Find the synthetic report"
    question = "Which fixture folder?"
    answer = "The blue fixture folder"
    completed = "Fixture folder identified"
    unrelated = "Review the synthetic list"
    explicit = marked and opted

    async def run():
        calls, handlers, session_ids = [], [], []
        first = f'say {"needs_input " if marked else ""}"{question}"\n'
        replies = [first, f'done "{completed}"\n', 'done "List reviewed"\n']

        async def model(reader, writer):
            handlers.append(asyncio.current_task())
            try:
                head = await reader.readuntil(b"\r\n\r\n")
                length = next(int(line.split(b":", 1)[1]) for line in head.lower().split(b"\r\n")
                              if line.startswith(b"content-length:"))
                body = json.loads(await reader.readexactly(length))
                calls.append((head, body))
                # A surprise retry or extra planner call must fail the fixture.
                reply = replies[len(calls) - 1]
                payload = event(reply) + b"data: [DONE]\r\n\r\n"
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                             + f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode()
                             + payload)
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        async with await asyncio.start_server(model, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            monkeypatch.delenv("FREEFALL_OPENAI_COMPATIBLE_BASE_URL", raising=False)
            monkeypatch.delenv("OPENAI_COMPATIBLE_API_KEY", raising=False)
            cfg = Config(provider="openai-compatible:fixture-vision", decider="local", stt="off",
                         data_dir=str(tmp_path), base_urls={"openai-compatible": f"http://127.0.0.1:{port}/v1"})
            hub = Hub(cfg, owner_token=APP_OWNER_TOKEN)

            async def task(text, history, expected_line, expected_outcome, spoken=None, capability=True):
                # Dry-run never touches the desktop, but only_sensitive and
                # owner proof exercise the bar's real history parsing/contract.
                with socket_dir() as tmp:
                    async with ws_connection(hub.websocket, tmp + "/ws") as ws:
                        await send(ws, "session.create", mode="dry-run", modes=["dry-run"],
                                   platform="windows", only_sensitive=True, earlier=history,
                                   capabilities=["task.outcome"] if capability else [], **owner_fields(APP_OWNER_TOKEN))
                        created = await until(ws, "session.created")
                        assert created.get("task_outcome", False) is capability and created["screen_local"] is True
                        assert created["session"] not in session_ids
                        session_ids.append(created["session"])
                        await until(ws, "computer.label.updated", label="Listening")
                        s = next(s for s in hub.sessions if s.id == created["session"])
                        assert s.owner and s.only_sensitive
                        await ws.send(frame(17))
                        await send(ws, "media.frame.meta", seq=17, display=7)
                        await s.ring.wait_first()
                        await send(ws, "input.text.append", text=text)
                        started = await until(ws, "task.updated", state="active")
                        if spoken:
                            say = await until(ws, "say")
                            assert say["text"] == spoken  # marker is control, not shown as words
                        batch = (await until(ws, "computer.commands"))["cmds"]
                        assert len(batch) == 1 and batch[0]["line"] == expected_line
                        assert batch[0]["mode"] == "dry-run"
                        await ack(ws, batch[0])
                        terminal = await until(ws, "task.updated", state="done")
                        assert terminal["task_id"] == started["task_id"]
                        assert terminal["origin"] == "user"
                        if expected_outcome is None:
                            assert "outcome" not in terminal
                        else:
                            assert terminal["outcome"] == expected_outcome
                        await asyncio.wait_for(s.job, 1)
                        assert not s.acted and not s.pending
                        # Simulate only the bar's transfer of the observed UI
                        # text and explicit terminal outcome, not its WPF UI.
                        observed = say["text"] if spoken else batch[0]["line"].removeprefix('done "').removesuffix('"')
                        row = {"request": started["title"], "result": observed}
                        if "outcome" in terminal:
                            row["outcome"] = terminal["outcome"]
                        return row

            def prompt(index):
                return "\n".join(
                    m["content"] if isinstance(m["content"], str) else "\n".join(
                        p.get("text", "") for p in m["content"] if p["type"] == "text"
                    )
                    for m in calls[index][1]["messages"]
                )

            try:
                async with asyncio.timeout(12):
                    row = await task(request, [], f'say "{question}"', "needs_input" if explicit else None, question, opted)
                    assert len(calls) == 1
                    row2 = await task(answer, [row], f'done "{completed}"', "completed")
                    assert len(calls) == 2
                    second = prompt(1)
                    assert second.split(HISTORY_START, 1)[1].split(HISTORY_END, 1)[0].strip().splitlines() == [
                        f"- User asked: {request!r}; result: {question}"
                    ]
                    assert answer in second
                    assert (ANSWERS_HINT in second) is explicit
                    if not explicit:
                        assert "No explicit pending question in the bar history" in second
                    await task(unrelated, [row, row2], 'done "List reviewed"', "completed")
                    assert len(calls) == 3
                    third = prompt(2)
                    assert third.split(HISTORY_START, 1)[1].split(HISTORY_END, 1)[0].strip().splitlines() == [
                        f"- User asked: {request!r}; result: {question}",
                        f"- User asked: {answer!r}; result: {completed}",
                    ]
                    assert unrelated in third
                    assert ANSWERS_HINT not in third and "No explicit pending question in the bar history" in third
                    for head, body in calls:
                        assert head.startswith(b"POST /v1/chat/completions HTTP/1.1")
                        assert b"authorization:" not in head.lower() and body["model"] == "fixture-vision"
            finally:
                await _http.aclose_all()
                for handler in handlers:
                    if not handler.done():
                        handler.cancel()
                await asyncio.gather(*handlers, return_exceptions=True)

    asyncio.run(run())
