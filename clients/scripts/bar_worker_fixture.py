"""Exercise the actual Windows client's --ui stdio contract with --fake.

Only ephemeral loopback sockets, synthetic text and a temporary test home.
No WPF, model, real desktop, clipboard, or installed brain. This is invoked
by the Rust bar_worker integration test; it must also work on Windows CI.
"""

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosedError

DEADLINE = 8
TASK = "fixture café — 漢字"
SESSION = "s_fixture"


async def drain(stream):
    # Count unexpected output, rather than retaining arbitrarily large pipes.
    size = 0
    while chunk := await stream.read(65536):
        size += len(chunk)
    return size


class Worker:
    def __init__(self, proc):
        self.proc = proc
        self.events = []
        self.stdout = None
        self.stderr = asyncio.create_task(drain(proc.stderr))

    def drain_stdout(self):
        # Called only after the last expected readline or after a failure;
        # never run two readers on the same StreamReader.
        if self.stdout is None:
            self.stdout = asyncio.create_task(drain(self.proc.stdout))
        return self.stdout

    async def send(self, *values):
        lines = "".join(json.dumps(value, ensure_ascii=False) + "\n" for value in values)
        self.proc.stdin.write(lines.encode("utf-8"))
        await asyncio.wait_for(self.proc.stdin.drain(), DEADLINE)

    async def until(self, event):
        while True:
            line = await asyncio.wait_for(self.proc.stdout.readline(), DEADLINE)
            if not line:
                raise AssertionError(f"worker exited before {event}: {self.events!r}")
            message = json.loads(line)
            assert isinstance(message, dict) and isinstance(message.get("ev"), str), message
            self.events.append(message)
            if message["ev"] == event:
                return message
            assert message["ev"] != "end", f"premature end: {message!r}"

    def close_input(self):
        self.proc.stdin.close()

    async def finished(self, end, code):
        # A process can block writing to a full pipe, so drain concurrently
        # with wait. The actual worker must not emit anything after its end.
        stdout = self.drain_stdout()
        assert await asyncio.wait_for(self.proc.wait(), DEADLINE) == code, self.events
        extra = await asyncio.wait_for(stdout, DEADLINE)
        assert extra == 0, f"unexpected worker stdout after end: {extra} bytes"
        assert [event for event in self.events if event["ev"] == "end"] == [end]
        assert self.events[-1] == end

    async def cleanup(self):
        stdout = self.drain_stdout()
        self.close_input()
        if self.proc.returncode is None:
            try:
                await asyncio.wait_for(self.proc.wait(), 2)
            except TimeoutError:
                try:
                    self.proc.kill()
                except ProcessLookupError:
                    pass
                await asyncio.wait_for(self.proc.wait(), DEADLINE)
        await asyncio.wait_for(stdout, DEADLINE)
        await asyncio.wait_for(self.stderr, DEADLINE)


def fixture_env(home):
    # No inherited keys, owner proof, proxy, config, or real consent cache.
    system = {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "LANG", "LC_ALL", "LC_CTYPE"}
    env = {k: v for k, v in os.environ.items() if k.upper() in system}
    env.update(HOME=home, USERPROFILE=home, APPDATA=home, LOCALAPPDATA=home, TEMP=home, TMP=home, TMPDIR=home)
    return env


@asynccontextmanager
async def worker(client, url, mode="drive"):
    with tempfile.TemporaryDirectory(prefix="freefall-worker-") as home:
        # The fake backends never initialize the Windows desktop.
        env = fixture_env(home)
        flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        proc = await asyncio.create_subprocess_exec(
            str(client),
            "--ui",
            "--fake",
            "--brain",
            url,
            "--mode",
            mode,
            "--seconds",
            "15",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=home,
            env=env,
            **flags,
        )
        w = Worker(proc)
        try:
            yield w, Path(home)
        finally:
            await w.cleanup()


class Peer:
    """A synthetic brain with exact wire observations, not a model."""

    def __init__(self):
        self.connected = 0
        self.messages = []
        self.queue = asyncio.Queue()
        self.closed = asyncio.Event()
        self.ws = None
        self.id = 0
        self.error = None

    async def handle(self, ws):
        self.connected += 1
        self.ws = ws
        try:
            async for raw in ws:
                event = raw if isinstance(raw, bytes) else json.loads(raw)
                self.messages.append(event)
                self.queue.put_nowait(event)
        except ConnectionClosedError as exc:
            # The worker drops its TCP transport at process exit; it does
            # not currently send a WebSocket close frame. Other errors are
            # not expected by this fixture.
            if exc.rcvd is not None or exc.sent is not None:
                self.error = exc
        except Exception as exc:
            self.error = exc
        finally:
            self.closed.set()

    async def until(self, event):
        while True:
            msg = await asyncio.wait_for(self.queue.get(), DEADLINE)
            if isinstance(msg, dict) and msg["type"] == event:
                return msg["data"]

    async def send(self, event, **data):
        self.id += 1
        assert self.ws is not None
        await self.ws.send(
            json.dumps({"type": event, "id": f"evt_{self.id:016x}", "session": SESSION, "ts": 1.0, "data": data})
        )

    def events(self, kind):
        return [msg["data"] for msg in self.messages if isinstance(msg, dict) and msg["type"] == kind]

    async def finished(self):
        await asyncio.wait_for(self.closed.wait(), DEADLINE)
        assert self.error is None, repr(self.error)
        assert self.connected == 1
        assert len(self.events("session.create")) == len(self.events("input.text.append")) == 1

    @property
    def frames(self):
        return sum(isinstance(msg, bytes) for msg in self.messages)


@asynccontextmanager
async def brain():
    peer = Peer()
    async with serve(peer.handle, "127.0.0.1", 0, max_size=8 << 20, origins=[None]) as server:
        yield peer, f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1/session"


async def enter_task(w, peer, *, drive=True, recorded=False):
    earlier = [{"request": "synthetic question", "result": "fixture answer", "outcome": "completed"}]
    task = {"task": TASK, "earlier": earlier}
    if recorded:
        task["at"] = "2026-12-28 12:00:00"
    await w.send(task)
    if drive:
        ask = await w.until("ask")
        assert ask["id"] == ask["kind"] == "drive", ask
        await w.send({"answer": ask["id"], "yes": True})
    create = await peer.until("session.create")
    assert create["platform"] == "windows", create
    assert create["mode"] == ("drive" if drive else "dry-run"), create
    assert "owner_proof" not in create, create
    if drive:
        assert create["drive_consent"] is True and create["only_sensitive"] is True, create
        assert create["earlier"] == earlier and "task.outcome" in create["capabilities"], create
    else:
        assert create["input_backend"] == "dry-run" and "earlier" not in create, create
    await peer.send(
        "session.created", session=SESSION, brain="fixture", provider="fake:demo", screen_local=True, task_outcome=True
    )
    request = await peer.until("input.text.append")
    assert request == {"text": TASK}, request
    assert peer.frames >= 1, "no synthetic first frame"
    assert len(peer.events("input.text.append")) == 1
    await peer.send("task.updated", task_id=1, state="active", title="fixture", origin="user")


async def reject_drive(client, close=False):
    async with brain() as (peer, url), worker(client, url) as (w, home):
        await w.send({"task": TASK})
        ask = await w.until("ask")
        assert ask["id"] == ask["kind"] == "drive", ask
        if close:
            w.close_input()
        else:
            # A JSON string is not the literal true that authorizes Drive.
            await w.send({"answer": ask["id"], "yes": "true"})
        end = await w.until("end")
        assert end["ok"] is False, end
        assert end["outcome"] == ("stopped" if close else None), end
        await w.finished(end, 0 if close else 1)
        assert peer.connected == 0 and peer.frames == 0 and not peer.messages
        assert not (home / ".freefall" / "client-drive-consent").exists()


async def dry_run(client):
    async with brain() as (peer, url), worker(client, url, "dry-run") as (w, home):
        await enter_task(w, peer, drive=False, recorded=True)
        await peer.send(
            "computer.commands",
            cmds=[{"cmd_id": "c1", "line": 'type "fixture text"', "mode": "dry-run", "frame_seq": 1}],
        )
        result = await peer.until("computer.command.results")
        assert len(result["results"]) == 1, result
        reply = result["results"][0]
        assert reply["ok"] is True and reply["observed"]["via"] == "dry-run", reply
        assert reply["cmd_id"] == "c1", reply
        await peer.send("say", text="fixture result — café")
        await peer.send("task.updated", task_id=1, state="done", title="fixture", origin="user", outcome="completed")
        end = await w.until("end")
        assert end["ok"] is True and end["outcome"] == "completed", end
        await w.finished(end, 0)
        await peer.finished()
        assert [e["text"] for e in w.events if e["ev"] == "step"] == ["type [typed 12 chars]"], w.events
        assert any(e["ev"] == "say" and e["text"] == "fixture result — café" for e in w.events)
        assert len(peer.events("computer.command.results")) == 1
        assert not peer.events("computer.input.nack")
        # A recorded fake run may write synthetic fixture evidence to its
        # isolated home, but never read or persist any real window title.
        path = home / ".freefall" / "bar-tasks" / "2026-12-28_12-00-00.jsonl"
        record = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        assert record[0]["ev"] == "task" and record[0]["text"] == TASK
        assert record[-1]["ev"] == "end" and record[-1]["outcome"] == "completed"
        assert not any(event["ev"] == "window" for event in record)
        assert not any("fixture text" in event.get("text", "") for event in record)


async def step_confirmation(client, stop=False, close=False):
    async with brain() as (peer, url), worker(client, url) as (w, home):
        await enter_task(w, peer)
        assert (home / ".freefall" / "client-drive-consent").is_file()
        await peer.send(
            "confirm.request", confirm_id="k1", cmd_id="c1", summary="synthetic send control", countdown_s=15
        )
        ask = await w.until("ask")
        assert ask["kind"] == "step" and ask["id"] == "k1", ask
        assert ask["text"] == "synthetic send control", ask
        if close:
            w.close_input()
        elif stop:
            # Both lines are queued together, without racing a second write
            # against the worker already exiting after Stop.
            await w.send({"stop": True}, {"answer": "k1", "yes": True})
        else:
            await w.send({"answer": "not-k1", "yes": True}, {"answer": "k1", "yes": True})
        reply = await peer.until("confirm.reply")
        assert reply == {"confirm_id": "k1", "approved": not (stop or close)}, reply
        if stop or close:
            end = await w.until("end")
            assert end["ok"] is False and end["outcome"] == "stopped", end
        else:
            await peer.send("say", text="fixture needs a reply?")
            await peer.send(
                "task.updated", task_id=1, state="done", title="fixture", origin="user", outcome="needs_input"
            )
            end = await w.until("end")
            assert end["ok"] is True and end["outcome"] == "needs_input", end
        await w.finished(end, 0)
        await peer.finished()
        assert peer.events("confirm.reply") == [reply]
        assert not peer.events("computer.command.results"), "the fixture sent no acting command"
        expected_nack = [{"scope": "escape", "cmd_ids": [], "released": []}] if stop or close else []
        assert peer.events("computer.input.nack") == expected_nack


async def pipe_backpressure():
    # The fixture must fail promptly on an unexpectedly noisy worker, and
    # must be able to reap a stalled one without an unread pipe deadlock.
    flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    with tempfile.TemporaryDirectory(prefix="freefall-pipe-") as home:
        for stall in [False, True]:
            script = (
                f"import sys,time; print({json.dumps(dict(ev='end'))!r}, flush=True); "
                'sys.stdout.buffer.write(b"x"*1048576); sys.stdout.flush(); '
                'sys.stderr.buffer.write(b"y"*262144); sys.stderr.flush(); ' + ("time.sleep(60)" if stall else "")
            )
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-I",
                "-B",
                "-c",
                script,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=home,
                env=fixture_env(home),
                **flags,
            )
            w = Worker(proc)
            try:
                end = await w.until("end")
                if stall:
                    await w.cleanup()
                    assert proc.returncode is not None and proc.returncode != 0
                else:
                    try:
                        await w.finished(end, 0)
                    except AssertionError as exc:
                        assert str(exc) == "unexpected worker stdout after end: 1048576 bytes"
                    else:
                        raise AssertionError("unexpected output after end was accepted")
            finally:
                await w.cleanup()
            assert await w.stdout == 1048576
            assert await w.stderr == 262144


async def main(client):
    for name, case in [
        ("drive_denied", lambda: reject_drive(client)),
        ("drive_eof", lambda: reject_drive(client, close=True)),
        ("dry_run", lambda: dry_run(client)),
        ("step_approved", lambda: step_confirmation(client)),
        ("step_stop", lambda: step_confirmation(client, stop=True)),
        ("step_eof", lambda: step_confirmation(client, close=True)),
        ("pipe_backpressure", pipe_backpressure),
    ]:
        await asyncio.wait_for(case(), 25)
        print(f"PASS {name}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--client", type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(main(args.client.resolve(strict=True)))
