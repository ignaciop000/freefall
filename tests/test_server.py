"""No TCP, external services or real OS input. Exercise actual WebSocket frames."""

import asyncio
import json
from contextlib import asynccontextmanager
from io import BytesIO

import pytest
from PIL import Image
from mcp.shared.memory import create_connected_server_and_client_session

from brain_host import as_brain_host
from ws_test_server import APP_OWNER_TOKEN, owner_fields, socket_dir, ws_connection

from freefall.config import Config
from freefall.mcp import build
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.server import Hub
from freefall.server.session import HEADER, Session
from freefall.server.dispatch import WireGate, stale
from freefall.commands import parse_line

# Use a shortcut that triggers the real platform's confirmation rule.
# A Mac delete shortcut the gate always asks about; the tests using it run as a
# Mac brain (brain_host.as_brain_host), on every runner.
DELETE = "press cmd+delete"


def frame(seq=17, color="white"):
    buf = BytesIO()
    Image.new("RGB", (128, 96), color).save(buf, "JPEG")
    return HEADER.pack(1, 0.5, seq) + buf.getvalue()


async def send(ws, kind, **data):
    await ws.send(json.dumps(dict(type=kind, data=data)))


async def until(ws, kind, **fields):
    async with asyncio.timeout(3):
        while True:
            event = json.loads(await ws.recv())
            assert event["session"] and event["id"] and event["ts"] >= 0
            data = event["data"]
            if event["type"] == kind and fields.items() <= data.items():
                return data
            assert event["type"] != "computer.commands", event


@asynccontextmanager
async def client(mode="dry-run", **create):
    """A session from the app that started the brain (it proves the owner
    token); owner_token=None: any client of a brain started by hand (no
    owner token), which serves every local client."""
    token = create.pop("owner_token", APP_OWNER_TOKEN)
    hub = Hub(
        Config(provider="fake", decider="fake", stt="fake:search"),
        owner_token=None if token is None else APP_OWNER_TOKEN,
    )
    if token is not None:
        create.update(owner_fields(token))
    with socket_dir() as tmp:
        async with ws_connection(hub.websocket, tmp + "/ws") as ws:
            await send(
                ws,
                "session.create",
                mode=mode,
                modes=["dry-run", "background", "drive"],
                **create,
            )
            await until(ws, "session.created", brain="freefall/0.2")
            await until(ws, "computer.label.updated", label="Listening")
            await ws.send(frame())
            await send(ws, "media.frame.meta", seq=17, display=7)
            s = next(iter(hub.sessions))
            await s.ring.wait_first()
            yield ws, s


async def ack(ws, c, ok=True):
    await send(
        ws,
        "computer.command.results",
        results=[dict(cmd_id=c["cmd_id"], at=1, ok=ok, error="" if ok else "stale_target")],
    )


def test_streaming_and_audio(monkeypatch):
    ready = asyncio.Event()

    class Planner(FakeProvider):
        async def stream(self, *a, **kw):
            yield "click 4"
            yield " 6\n"
            await ready.wait()
            yield 'done "ok"'

    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: Planner())

    async def run():
        async with client() as (ws, s):
            # Not silence: the brain skips transcribing a silent recording.
            await ws.send(HEADER.pack(2, 0, 1) + b"\x00\x10\x00\xf0" * 40)
            await send(ws, "input.audio.end")
            await until(ws, "task.updated", title="search")
            await until(ws, "computer.safety.started")
            await until(ws, "computer.safety.finished", outcome="allow")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["seq"] == 17 and c["target"] == dict(x=4, y=6, display=7)
            await ack(ws, c)
            assert (await until(ws, "clock.report"))["disp"] >= 0
            ready.set()
            await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])
            await until(ws, "task.updated", state="done")

    asyncio.run(run())


def test_nack_stops_pending_and_requires_fresh_frame():
    async def run():
        async with client() as (ws, s):
            await send(ws, "input.text.append", text="test")
            await until(ws, "computer.commands")
            await send(ws, "computer.input.nack", scope="user-input", cmd_ids=[])
            await until(ws, "computer.label.updated", label="Paused")
            await until(ws, "task.updated", state="stopped")
            assert not s.pending and s.job.done()
            await send(ws, "input.text.append", text="retry")
            await until(ws, "computer.label.updated", label="Thinking")
            # The ring stamps frames with SessionClock.now(), which on Windows
            # only ticks every ~15.6 ms: wait one tick so this frame is newer.
            await asyncio.sleep(0.02)
            await ws.send(frame(18))
            assert (await until(ws, "computer.commands"))["cmds"][0]["seq"] == 18

    asyncio.run(run())


def test_held_modifier_runs_without_confirmation_but_delete_asks(monkeypatch):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with client("background") as (ws, s):
            # Holding keys is not irreversible: no prompt (a prompt would
            # stall here until the 3 s timeout).
            lines = ["hold cmd", "press t", "release cmd"]  # cmd+t: cmd+q would ask (it quits)
            work = asyncio.create_task(s.call("act", lines=lines))
            for line in lines:
                command = (await until(ws, "computer.commands"))["cmds"][0]
                assert command["line"] == line
                await ack(ws, command)
            assert all("denied" not in r for r in await work)
            assert not s.held
            # Deleting still asks, and a no is a no.
            work = asyncio.create_task(s.call("act", lines=[DELETE]))
            q = await until(ws, "confirm.request")
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=False)
            assert "denied" in (await work)[-1]

    asyncio.run(run())


def test_confirmations_off_never_asks():
    async def run():
        async with client("background", confirmations=False) as (ws, s):
            assert s.confirmations is False and s.capture_mode == "screen"
            work = asyncio.create_task(s.call("act", lines=[DELETE]))
            command = (await until(ws, "computer.commands"))["cmds"][0]
            assert command["line"] == DELETE
            await ack(ws, command)
            assert (await work) == [f"{DELETE} (ok)"]

    asyncio.run(run())


def test_quoted_type_preserves_text_checked_by_gate_and_sent_over_wire(monkeypatch):
    # The actual gate and WireSink run in the dry-run protocol fixture; the
    # text is synthetic and the fixture acknowledges without desktop input.
    seen = []
    original = WireGate.assess

    async def check(self, command, *args, **kwargs):
        if command.verb == "type":
            seen.append(command.args["text"])
        return await original(self, command, *args, **kwargs)

    monkeypatch.setattr(WireGate, "assess", check)

    async def run():
        async with client() as (ws, s):
            work = asyncio.create_task(s.call("act", lines=['type “a’b”']))
            command = (await until(ws, "computer.commands"))["cmds"][0]
            await ack(ws, command)
            assert "ok" in (await work)[0]
            assert command["mode"] == "dry-run"
            assert command["line"] == 'type "a’b"'
            assert parse_line(command["line"]).args["text"] == "a’b"
            assert seen == ["a’b"]

    asyncio.run(run())


def test_consent_confirmation_and_revocation(monkeypatch):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with client() as (ws, s):
            with pytest.raises(ValueError):
                await s.call("set_mode", mode="drive")
            await send(ws, "client.state", drive_consent=True)
            await send(ws, "bad")
            await until(ws, "error")
            await s.call("set_mode", mode="drive")
            work = asyncio.create_task(s.call("act", lines=[DELETE]))
            q = await until(ws, "confirm.request")
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=False)
            assert "denied" in (await work)[0]
            work = asyncio.create_task(s.call("act", lines=[DELETE]))
            await until(ws, "confirm.request")
            await send(ws, "client.state", drive_consent=False)
            with pytest.raises(ValueError):
                await work
            await until(ws, "computer.label.updated", label="Paused")
            assert not s.pending

    asyncio.run(run())


@pytest.mark.parametrize("platform,line", [("macos", DELETE), ("windows", "press shift+forwarddelete")])
def test_revoking_drive_aborts_pending_planner_confirmation_and_late_approval(monkeypatch, platform, line):
    """Actual planner/gate/wire, but only a synthetic response and frame.

    The existing direct-act revocation test does not cover a user task's
    terminal outcome, late confirmation approval, or a later consent regrant.
    """
    from test_instant import NoNetwork

    as_brain_host(monkeypatch, platform)
    net = NoNetwork(monkeypatch)
    planner = FakeProvider(script=f'{line}\nclick 2 3\ndone "fixture complete"\n')
    # Select a normal model spec with a purely synthetic implementation. Do
    # not relax the scripted-model policy or any actual consent/gate check.
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)

    async def run():
        async with client("drive", drive_consent=True, platform=platform, capabilities=["task.outcome"]) as (ws, s):
            assert s.owner and s.consent and s.mode == "drive"
            task = await s.start("Review the fixture document", provider="openai-compatible:fixture", user=True)
            task_id = task["task_id"]
            q = await until(ws, "confirm.request")  # asserts no earlier computer.commands
            confirm_id = q["confirm_id"]
            job = s.job
            assert s.current == task_id and s.expects_reply(confirm_id, "confirm.request")
            fence = s.answered_seq

            await send(ws, "client.state", drive_consent=False)
            outcome = await until(ws, "task.updated", task_id=task_id, state="stopped", outcome="stopped")
            assert outcome["origin"] == "user"
            await send(ws, "bad")  # wire barrier: the revocation handler has returned
            await until(ws, "error")
            assert s.mode == "dry-run" and not s.consent and s.current is None
            assert job.cancelled() and not s.pending and not s.acted
            with pytest.raises(ValueError, match="explicit app consent"):
                await s.call("set_mode", mode="drive")

            # A late approval from the old dialog cannot send anything or
            # advance the frame fence, even after an explicit consent regrant.
            await send(ws, "confirm.reply", confirm_id=confirm_id, approved=True)
            await send(ws, "client.state", drive_consent=True)
            await send(ws, "confirm.reply", confirm_id=confirm_id, approved=True)
            await send(ws, "bad")
            await until(ws, "error")  # still asserts no computer.commands
            assert s.consent and s.mode == "dry-run"
            assert s.answered_seq == fence and s.current is None and s.job is job
            assert not s.pending and not s.acted and len(planner.calls) == 1
            assert (await s.call("task_status", id=task_id))["outcome"] == "stopped"

    asyncio.run(run())
    assert net.calls == []


def test_drive_consent_omitted_from_planner_hints():
    async def run():
        async with client() as (ws, s):
            await send(ws, "client.state", drive_consent=False, frontmost_app="Notes")
            await asyncio.sleep(0.05)
            hints = "\n".join(s.brain(planning=False).hints)
            assert "drive_consent" not in hints
            assert "Notes" in hints

    asyncio.run(run())


def test_stale_replans(monkeypatch):
    planner = FakeProvider(script=["click 2 3\npress space\n", 'done "new"'])
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)

    async def run():
        async with client() as (ws, s):
            await send(ws, "input.text.append", text="test")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await ws.send(frame(18, "red"))
            await ack(ws, c, False)
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["seq"] == 18 and c["line"] == 'done "new"'
            await ack(ws, c)
            await until(ws, "task.updated", state="done")

    asyncio.run(run())


def test_wire_gate_honors_risk_check_off_in_dry_run_only():
    decider = FakeDecider({"risk": 4})
    s = Session(Config(decider="fake", risk_check="off"))
    try:
        s.cmd_id = "c_test"
        assert s.mode == "dry-run"
        gate = WireGate(s, decider)
        assert gate.mode == "off"
        verdict = asyncio.run(gate.check(parse_line('type "hello"')))
        assert verdict.action == "allow" and decider.calls == []
    finally:
        s.tasks.close()


@pytest.mark.parametrize("mode", ["background", "drive"])
def test_wire_gate_still_asks_in_live_modes_with_risk_check_off(mode):
    # A config file must not turn off the send/delete/pay confirmation when input is real.
    decider = FakeDecider({"risk": 4})
    s = Session(Config(decider="fake", risk_check="off"))
    try:
        s.cmd_id = "c_test"
        s.mode = mode
        gate = WireGate(s, decider)
        assert gate.mode == "mutating" and gate.live
        asked = []

        async def confirm(cmd, verdict):
            asked.append(cmd.raw)
            return False

        gate.confirm = confirm
        verdict = asyncio.run(gate.check(parse_line("click 10 10")))
        assert decider.calls and asked == ["click 10 10"]
        assert verdict.action == "deny" and "not confirmed" in verdict.reason
    finally:
        s.tasks.close()


def test_region_freshness():
    s = Session(Config())
    s.media(frame())
    old = s.ring.newest()
    cmd = parse_line("click 5 5")
    s.media(frame(18))
    assert not stale(cmd, old, s.ring.newest(), old.t + 2)
    s.media(frame(19, "red"))
    assert not stale(cmd, old, s.ring.newest(), old.t + 1)
    assert stale(cmd, old, s.ring.newest(), old.t + 2)
    s.tasks.close()


def test_brain_rejects_browser_origins_and_bad_handshakes(monkeypatch):
    from pathlib import Path
    from websockets.asyncio.client import connect
    from websockets.asyncio.server import serve as listen
    from websockets.exceptions import InvalidStatus, ConnectionClosedError
    from freefall import server

    async def run():
        ready = asyncio.get_running_loop().create_future()

        @asynccontextmanager
        async def capture_port(*args, **kwargs):
            async with listen(*args, **kwargs) as listener:
                ready.set_result(listener.sockets[0].getsockname()[1])
                yield listener

        monkeypatch.setattr(server, "listen", capture_port)
        monkeypatch.setattr(server, "socket_path", lambda port: Path(directory) / "test.sock")
        task = asyncio.create_task(server.serve("127.0.0.1", 0, Config()))
        try:
            uri = f"ws://127.0.0.1:{await asyncio.wait_for(ready, 5)}/v1/session"
            with pytest.raises(InvalidStatus) as error:
                await connect(uri, origin="https://example.invalid", proxy=None)
            assert error.value.response.status_code == 403
            for bad in (b"{}", '{"type":"session.create","data":null}', "[" * 2000):
                async with connect(uri, proxy=None) as ws:
                    await ws.send(bad)
                    with pytest.raises(ConnectionClosedError):
                        await ws.recv()
                    assert ws.close_code == 1008
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    with socket_dir() as directory:
        asyncio.run(run())


def test_http_auth(monkeypatch):
    import httpx
    import secrets

    monkeypatch.delenv("FREEFALL_MCP_TOKEN", raising=False)
    with pytest.raises(ValueError, match="FREEFALL_MCP_TOKEN"):
        build(http=True).streamable_http_app()
    token = secrets.token_hex(32)
    monkeypatch.setenv("FREEFALL_MCP_TOKEN", token)

    async def run():
        app = build(http=True).streamable_http_app()
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8766") as c,
        ):
            auth = ("Authorization", "Bearer " + token)
            for headers in ([], [("Authorization", "Bearer wrong")], [auth, auth]):
                assert (await c.post("/mcp", headers=headers)).status_code == 401
            response = await c.post(
                "/mcp",
                headers=[auth, ("Accept", "application/json, text/event-stream")],
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert response.status_code == 200 and "freefall_observe" in response.text

    asyncio.run(run())


def test_sdk_tools():
    async def run():
        async with (
            client() as (ws, s),
            create_connected_server_and_client_session(build(s)) as c,
        ):
            tools = (await c.list_tools()).tools
            assert len(tools) == 9 and all(t.description and t.inputSchema for t in tools)
            assert (await c.call_tool("freefall_observe", {})).content[1].mimeType == "image/jpeg"
            assert (await c.call_tool("freefall_set_mode", {"mode": "drive"})).isError
            q = dict(name="ok", kind="predicate", instructions="Ready?")
            assert "probability" in (await c.call_tool("freefall_decide", {"questions": [q]})).content[0].text
            assert "denied" in (await c.call_tool("freefall_act", {"lines": ['type "sudo test"']})).content[0].text
            assert (await c.call_tool("freefall_act", {"lines": ["click 500 500"]})).isError
            result = await c.call_tool("freefall_run_task", {"text": "hello"})
            key = json.loads(result.content[0].text)["task_id"]
            await until(ws, "computer.commands")
            assert not (await c.call_tool("freefall_stop", {})).isError
            assert "stopped" in (await c.call_tool("freefall_task_status", {"id": key})).content[0].text
            assert "hello" in (await c.call_tool("freefall_tasks", {})).content[0].text

    asyncio.run(run())


def test_local_observe_uses_capture_settings(monkeypatch):
    from base64 import b64decode

    from freefall.capture.capturer import Capturer
    from freefall.capture.gate import downscale
    from freefall.types import DisplayGeometry

    screen = Image.new("RGB", (128, 96), "white")
    display = DisplayGeometry(1, 0, 0, 128, 96, 1)

    class Backend:
        name = "synthetic"

        def grab(self, display, max_edge):
            return downscale(screen, max_edge)

    def capture_one(self):
        self.capture_once()
        return self

    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda _: display)
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda *_: Backend())
    monkeypatch.setattr(Capturer, "start", capture_one)

    async def run():
        cfg = Config(
            fps=1.0,
            max_edge=64,
            jpeg_quality=50,
            change_threshold=4.0,
            heartbeat_s=5.0,
        )
        session = Session(cfg)
        async with create_connected_server_and_client_session(build(session)) as client:
            result = await client.call_tool("freefall_observe", {})
        assert not result.isError
        with Image.open(BytesIO(b64decode(result.content[1].data))) as image:
            assert image.size == (64, 48)
        assert session.capture.fps == cfg.fps
        assert session.capture.jpeg_quality == cfg.jpeg_quality
        assert session.capture.gate.threshold == cfg.change_threshold
        assert session.capture.gate.heartbeat_s == cfg.heartbeat_s

    asyncio.run(run())


def test_fallback_starts_capture_and_simulates(monkeypatch, tmp_path):
    from freefall.mcp import Bridge
    from freefall.capture.capturer import Capturer
    from freefall.types import DisplayGeometry, Frame

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("freefall.mcp.socket_path", lambda _: "unused")
    monkeypatch.setattr("freefall.mcp.load_config", lambda: Config(provider="fake", decider="fake"))
    display = DisplayGeometry(1, 0, 0, 128, 96, 1)
    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda _: display)
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda *_: None)

    def fake_start(self):
        self.ring.push(Frame(frame()[13:], 128, 96, 0, display=display))
        return self

    monkeypatch.setattr(Capturer, "start", fake_start)

    async def run():
        bridge = Bridge()
        try:
            assert (await bridge.call("observe"))["mode"] == "dry-run"
            assert "simulated" in (await bridge.call("act", lines=["click 2 3"]))[0]
            for mode in ("background", "drive"):
                with pytest.raises(ValueError):
                    await bridge.call("set_mode", mode=mode)
        finally:
            await bridge.close()

    asyncio.run(run())


def test_confirmation_approval_and_task_events(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    # A background task needs a non-scripted planner (fake: runs in dry-run only),
    # so stand one in under a real-looking spec.
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: FakeProvider())
    monkeypatch.setenv(
        "OPENROUTER_API_KEY", "test-key"
    )  # stand-in planner: no real key, but a task's start checks that one is set (missing_key)

    async def run():
        async with client("background") as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            work = asyncio.create_task(s.call("act", lines=[DELETE]))
            q = await until(ws, "confirm.request")
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=True)
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["mode"] == "background" and c["frame_seq"] == 17
            await ack(ws, c)
            assert (await work) == [f"{DELETE} (ok)"]
            task = s.tasks.add("one")
            await send(ws, "task.dismiss", task_id=task.id)
            await until(ws, "task.updated", state="stopped")
            await send(ws, "task.activate", task_id=task.id)
            await until(ws, "task.updated", state="active")
            await until(ws, "computer.commands")
            await send(ws, "task.finish", task_id=task.id)
            await until(ws, "task.updated", state="done")

    asyncio.run(run())


def test_malformed_media_does_not_end_session():
    async def run():
        async with client() as (ws, s):
            for bad in (
                b"bad",
                HEADER.pack(1, float("nan"), 18) + frame(18)[HEADER.size :],
                '{"type":"client.state","data":{"held":null}}',
                '{"type":"client.state","data":[]}',
                "[" * 2000 + "]" * 2000,
                frame(16),
                HEADER.pack(2, 1, 2) + b"x",
                HEADER.pack(1, 1, 18) + b"bad",
            ):
                await ws.send(bad)
                await until(ws, "error", code="bad_event")
            await ws.send(frame(18))
            await send(ws, "input.text.append", text="continue")
            assert (await until(ws, "computer.commands"))["cmds"][0]["seq"] == 18

    asyncio.run(run())


def test_inspect_overlay_and_say():
    async def run():
        async with client() as (ws, s):
            result = asyncio.create_task(s.call("act", lines=["inspect 1 2 30 40", 'say "look"']))
            ink = await until(ws, "ink.draw", shape="rect")
            assert ink["params"]["w"] == 30
            await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])
            await until(ws, "say", text="look")
            await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])
            assert len(await result) == 2

    asyncio.run(run())


def test_port_probes_do_not_log_handshake_tracebacks(monkeypatch):
    """The app checks the port with a bare connect-and-close; plain HTTP
    clients send Connection: close. Neither is worth a traceback in
    brain.log. A malformed request still is."""
    import logging
    from pathlib import Path
    from websockets.asyncio.server import serve as listen
    from freefall import server

    records: list[logging.LogRecord] = []

    class Keep(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = Keep()
    log = server.ws_logger()
    log.addHandler(handler)

    async def run():
        ready = asyncio.get_running_loop().create_future()

        @asynccontextmanager
        async def capture_port(*args, **kwargs):
            async with listen(*args, **kwargs) as listener:
                ready.set_result(listener.sockets[0].getsockname()[1])
                yield listener

        monkeypatch.setattr(server, "listen", capture_port)
        monkeypatch.setattr(server, "socket_path", lambda port: Path(directory) / "test.sock")
        task = asyncio.create_task(server.serve("127.0.0.1", 0, Config()))
        try:
            port = await asyncio.wait_for(ready, 5)

            async def send(data: bytes) -> None:
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                if data:
                    writer.write(data)
                    await writer.drain()
                    await reader.read(100)
                writer.close()
                await writer.wait_closed()

            await send(b"")  # BrainProcess.listening: connect, close
            await send(b"GET / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            await asyncio.sleep(0.2)
            assert [r.getMessage() for r in records] == []
            await send(b"NOT HTTP\r\n\r\n")  # a broken client, not a probe
            for _ in range(50):
                if records:
                    break
                await asyncio.sleep(0.02)
            assert [r.getMessage() for r in records] == ["opening handshake failed"]
            assert records[0].exc_info is not None
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    try:
        with socket_dir() as directory:
            asyncio.run(run())
    finally:
        log.removeHandler(handler)


@pytest.mark.parametrize(
    "stt, label",
    [
        ("openai:gpt-4o-mini-transcribe", "OpenAI"),
        ("groq:whisper-large-v3-turbo", "Groq"),
        ("gemini:gemini-3.5-flash-lite", "Gemini"),
        ("deepseek:asr", "DeepSeek"),
    ],
)
def test_missing_speech_key_names_the_configured_vendor(monkeypatch, stt, label):
    async def run():
        async with client() as (ws, s):
            s.cfg.stt = stt
            monkeypatch.setattr(Config, "api_key", lambda self, vendor: None)
            # Not silence: the brain never transcribes a silent recording.
            await ws.send(HEADER.pack(2, 0, 1) + b"\x00\x10\x00\xf0" * 40)
            await send(ws, "input.audio.end")
            message = (await until(ws, "error", code="audio"))["message"]
            assert label in message and message.endswith("See Settings.") and len(message) <= 40

    asyncio.run(run())


def test_failed_transcription_is_logged_with_keys_scrubbed(monkeypatch, capsys):
    """The app shows a short line (it fits the overlay); the full reason must
    reach brain.log (the brain's stderr), without the key."""
    from freefall.audio import stt as stt_mod

    secret = "sk-test-" + "9" * 24

    class Failing:
        name = "openai:gpt-4o-mini-transcribe"

        async def transcribe(self, pcm, rate):
            raise RuntimeError(f"STT HTTP 500: upstream echoed {secret}")

    monkeypatch.setattr(stt_mod, "make_stt", lambda *_a, **_k: Failing())
    monkeypatch.setattr("freefall.server.session.make_stt", lambda *_a, **_k: Failing())
    monkeypatch.setenv("OPENAI_API_KEY", secret)

    async def run():
        async with client() as (ws, s):
            await ws.send(HEADER.pack(2, 0, 1) + b"\x00\x10\x00\xf0" * 40)
            await send(ws, "input.audio.end")
            message = (await until(ws, "error", code="audio"))["message"]
            assert message == "Transcription failed (HTTP 500)." and secret not in message

    asyncio.run(run())
    err = capsys.readouterr().err
    assert "push to talk: Transcription failed (HTTP 500). RuntimeError: STT HTTP 500" in err
    assert secret not in err


def test_push_to_talk_over_the_cap_says_so_and_sends_nothing(monkeypatch):
    """Past 120 s (DeepSeek's cap, and the most the brain keeps) push to talk
    used to answer every extra chunk with "Invalid event or busy session".
    Now the rest is dropped quietly, the end says so plainly, and no audio
    leaves the Mac."""
    from freefall.audio import stt as stt_mod

    sent = []
    monkeypatch.setattr(stt_mod, "client", lambda *_a, **_k: sent.append(1))  # any request would land here

    async def run():
        async with client() as (ws, s):
            s.cfg.stt = "deepseek:asr"
            monkeypatch.setattr(Config, "api_key", lambda self, vendor: "test-key" if vendor == "deepseek" else None)
            # 121 s at 24 kHz, 16-bit mono: audible, sent in chunks like the app does.
            chunk = b"\x00\x10\x00\xf0" * 12000  # 1 s
            for i in range(121):
                await ws.send(HEADER.pack(2, i * 1000, i + 1) + chunk)
            await send(ws, "input.audio.end")
            message = (await until(ws, "error", code="audio"))["message"]
            assert message == "Over 120 s. Say it in parts."  # the detail is in brain.log
            # The next push to talk works again.
            assert not s.audio_overflow and not s.audio

    asyncio.run(run())
    assert sent == []


@pytest.mark.parametrize("display", [{}, 1, {"id": True}, {"id": -1}, {"id": 2**32}])
def test_session_create_rejects_malformed_displays(display):
    async def run():
        session = Session(Config())
        try:
            with pytest.raises(ValueError):
                await session.create({"modes": ["dry-run"], "displays": [display]})
        finally:
            await session.close()

    asyncio.run(run())


def test_serve_says_listening_only_after_the_bind(monkeypatch):
    """#1048: the listening word comes after the port and the control channel are up."""
    from pathlib import Path

    from freefall import server

    async def run(directory):
        monkeypatch.setattr(server, "socket_path", lambda port: Path(directory) / "t.sock")
        said = []
        task = asyncio.create_task(server.serve("127.0.0.1", 0, Config(), on_listening=lambda: said.append(True)))
        try:
            for _ in range(100):
                if said:
                    break
                await asyncio.sleep(0.05)
            assert said == [True]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    with socket_dir() as directory:
        asyncio.run(run(directory))


def test_live_without_a_key_keeps_the_socket_and_says_which_key(monkeypatch):
    # Public #119: live.start without a Gemini key closed the WebSocket and
    # the app saw only a disconnect. The app now gets live.state with a reason
    # it can show, no error event, and the same socket starts Live on retry.
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    async def run():
        async with client() as (ws, s):
            await send(ws, "live.start", provider="gemini-live:gemini-4-live")
            async with asyncio.timeout(3):
                while True:
                    event = json.loads(await ws.recv())
                    assert event["type"] != "error", event
                    if event["type"] == "live.state":
                        off = event["data"]
                        break
            await send(ws, "live.start", provider="fake:demo")
            on = await until(ws, "live.state")
            await send(ws, "live.stop")
            return off, on

    off, on = asyncio.run(run())
    assert off["on"] is False
    assert off["error"] == (
        "Live needs a Gemini API key: add one in Settings > Models (GEMINI_API_KEY), then turn Live on again"
    )
    assert on["on"] is True


@pytest.mark.parametrize("outcome", ["needs_input", "completed", None, "no_history"])
def test_bar_followup_history_never_authorizes_ambiguous_sensitive_click(monkeypatch, outcome):
    """The prior request can constrain risk, but cannot approve an input."""
    from test_instant import NoNetwork

    as_brain_host(monkeypatch, "windows")
    net = NoNetwork(monkeypatch)
    planner = FakeProvider(script='click 5 5\ndone "fixture"\n')
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)

    prior = {"request": "Delete the synthetic fixture document", "result": "Which fixture?"}
    if outcome is not None:
        prior["outcome"] = outcome

    async def run():
        async with client("drive", platform="windows", drive_consent=True, only_sensitive=True,
                          earlier=[] if outcome == "no_history" else [prior], capabilities=["task.outcome"]) as (ws, s):
            assert s.owner and s.consent and s.only_sensitive
            s.cfg.provider = "openai-compatible:fixture"
            s.cfg.decider = "local"
            await send(ws, "input.text.append", text="The blue one")
            task = await until(ws, "task.updated", state="active")
            # The fixture answers only synthetic AX metadata queries and
            # deliberately cannot name the target of the proposed click.
            async with asyncio.timeout(5):
                while True:
                    event = json.loads(await ws.recv())
                    d = event["data"]
                    if event["type"] == "computer.commands":
                        # Control: with no sensitive history this opaque click
                        # can be posted. The synthetic client never executes it.
                        assert outcome == "no_history", event
                        assert len(d["cmds"]) == 1 and d["cmds"][0]["line"] == "click 5 5"
                        confirm_id = None
                        break
                    if event["type"] == "ax.query":
                        await send(ws, "ax.result", query_id=d["query_id"], app="fixture", elements=[])
                    elif event["type"] == "confirm.request":
                        assert outcome != "no_history"
                        assert d["summary"].startswith("click 5 5") and d["cmd_id"] == s.cmd_id
                        confirm_id = d["confirm_id"]
                        break
            if confirm_id is not None:
                assert s.expects_reply(confirm_id, "confirm.request")
            assert len(planner.calls) == 1 and not s.acted
            fence = s.answered_seq
            # Stop is not approval; even a delayed yes is rejected after it.
            await send(ws, "computer.input.nack", scope="escape", cmd_ids=[])
            terminal = await until(ws, "task.updated", task_id=task["task_id"], state="stopped", outcome="stopped")
            assert terminal["origin"] == "user"
            if confirm_id is not None:
                await send(ws, "confirm.reply", confirm_id=confirm_id, approved=True)
            await send(ws, "bad")  # barrier: stale approval was consumed/ignored
            # until() fails on any intervening computer.commands. Match the
            # specific bad-event error, then a bounded quiet period.
            await until(ws, "error", code="bad_event", message="Invalid event or busy session")
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.2):
                    while True:
                        late = json.loads(await ws.recv())
                        assert late["type"] != "computer.commands"
            assert s.job.done() and not s.pending and not s.acted
            assert s.answered_seq == fence and len(planner.calls) == 1

    asyncio.run(run())
    assert net.calls == []
