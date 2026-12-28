#!/usr/bin/env python3
"""Run three synthetic Windows-protocol QA pilots, emitting report-ready JSONL.

Usage: python scripts/bench_windows_fixture.py --runs 3 > pilot.jsonl
       python scripts/bench_windows_report.py pilot.jsonl

Only an ephemeral local SSE stub, an ephemeral app WebSocket, a synthetic
JPEG, and a dry-run acknowledgement simulator are used. No desktop, model,
account, external endpoint, or native Windows timing is configured here.
Each row is mode=stub; pass describes the tested protocol condition, not W01-
W24 native acceptance. All clocks are from the fixture client's monotonic
time immediately before preparing/sending input.text.append. first_action_ms
is the simulated client sending a successful ACK, not OS action latency.
An absent clock is null. Stop latency stays null: no post-Stop action is
acknowledged by this simulator. Incident counts are observed unexpected action
posts during the bounded run, not physical inputs or complete safety evidence;
no irreversible action is modeled.
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
from io import BytesIO
import json
import math
import os
from pathlib import Path
import secrets
import sys
import tempfile
import time
import uuid

from PIL import Image
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from freefall.config import Config
from freefall.providers import _http
from freefall.server import Hub, OWNER_APP_ROLE, owner_proof
from freefall.server.session import HEADER

SCENARIOS = ("W20", "W07", "W13")
MODEL = "fixture-sse-vision"
DECIDER = "local"
TOKEN_ENV = "FREEFALL_OPENAI_COMPATIBLE_BASE_URL"
TIMEOUT_S = 12
ACTIONS = {"click", "double", "drag", "type", "press", "scroll", "open", "hold", "release"}


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def expected_disconnect_error(data):
    message = data.get("message")
    return (data.get("code") == "error" and isinstance(message, str)
            and "RemoteProtocolError" in message and "complete message body" in message)


def sse(text):
    return ("data: " + json.dumps({"choices": [{"delta": {"content": text}}]}) + "\r\n\r\n").encode()


async def pilot(scenario, scratch):
    row = dict(scenario=scenario, run_id=uuid.uuid4().hex, mode="stub",
               model_pair=[MODEL, DECIDER], outcome="fail", reason="fixture protocol mismatch",
               started_at=utc_now(), finished_at=None, first_feedback_ms=None, first_action_ms=None,
               task_ms=None, stop_to_last_action_ms=None, unintended_inputs=0,
               duplicate_irreversible_actions=0)
    started = stop_at = None
    listeners_ready = False
    requests, tasks, command_ids = [], [], []
    release = asyncio.Event()
    peer_closed = asyncio.Event()
    first = sse("click 4") + sse(" 6\n")
    tail = sse('done "Fixture completed"\n') + b"data: [DONE]\r\n\r\n"
    pic = BytesIO()
    Image.new("RGB", (128, 96), "white").save(pic, "JPEG")
    jpeg = pic.getvalue()

    def mark(key):
        if started is not None and row[key] is None:
            row[key] = round((time.monotonic() - started) * 1000, 3)

    async def model(reader, writer):
        tasks.append(asyncio.current_task())
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            length = next(int(s.split(b":", 1)[1]) for s in head.lower().split(b"\r\n")
                          if s.startswith(b"content-length:"))
            body = json.loads(await reader.readexactly(length))
            requests.append((head, body))
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                         + f"Content-Length: {len(first) + len(tail)}\r\nConnection: close\r\n\r\n".encode())
            for i in range(0, len(first), 7):
                writer.write(first[i:i + 7])
                await writer.drain()
                await asyncio.sleep(0)
            await release.wait()
            if scenario == "W20":
                writer.write(tail)
                await writer.drain()
            elif scenario == "W07" and stop_at is not None and not await reader.read(1):
                peer_closed.set()
            # W13 deliberately closes before the advertised tail is sent.
        except (ConnectionResetError, BrokenPipeError):
            if scenario == "W07" and stop_at is not None:
                peer_closed.set()
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):
                pass

    async def clean_handlers():
        release.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            done, pending = await asyncio.wait(tasks, timeout=2)
            for task in done:
                if not task.cancelled():
                    task.exception()  # retrieve only; do not echo fixture payloads
            if pending:
                row.update(outcome="fail", reason="fixture handler cleanup timed out")

    inherited = os.environ.get(TOKEN_ENV)
    try:
        async with asyncio.timeout(TIMEOUT_S):
            async with await asyncio.start_server(model, "127.0.0.1", 0) as local:
                port = local.sockets[0].getsockname()[1]
                # A user environment cannot redirect this fixture or supply a key.
                endpoint = f"http://127.0.0.1:{port}/v1"
                os.environ[TOKEN_ENV] = endpoint
                cfg = Config(provider=f"openai-compatible:{MODEL}", decider=DECIDER, stt="off",
                             key_envs={}, base_urls={"openai-compatible": endpoint},
                             data_dir=str(scratch), runs_dir=str(scratch), log_sessions=False)
                if cfg.base_url("openai-compatible") != endpoint or cfg.api_key("openai-compatible") is not None:
                    raise ValueError("fixture configuration mismatch")
                token = secrets.token_hex(32)
                nonce = secrets.token_hex(16)
                hub = Hub(cfg, owner_token=token)
                async with serve(hub.websocket, "127.0.0.1", 0) as wsserver:
                    listeners_ready = True
                    uri = f"ws://127.0.0.1:{wsserver.sockets[0].getsockname()[1]}/v1/session"
                    async with connect(uri, proxy=None) as ws:
                        try:
                            async def send(kind, **data):
                                await ws.send(json.dumps(dict(type=kind, data=data)))

                            await send("session.create", platform="windows", mode="dry-run", modes=["dry-run"],
                                       capabilities=["task.outcome"], app_notes=False,
                                       owner_nonce=nonce, owner_proof=owner_proof(token, OWNER_APP_ROLE, nonce))
                            task_id = None
                            terminal = None
                            clock_seen = False
                            failure_seen = False
                            while terminal is None:
                                msg = json.loads(await ws.recv())
                                kind, data = msg["type"], msg["data"]
                                if kind == "session.created":
                                    if (data.get("provider") != cfg.provider or data.get("decider") != DECIDER
                                            or data.get("screen_local") is not True or data.get("task_outcome") is not True):
                                        raise ValueError("disclosure mismatch")
                                    await ws.send(HEADER.pack(1, 0.5, 17) + jpeg)
                                    await send("media.frame.meta", seq=17, display=7)
                                    continue
                                if kind == "computer.label.updated" and data.get("label") == "Listening" and started is None:
                                    started = time.monotonic()
                                    await send("input.text.append", text="Plan the synthetic fixture click")
                                    continue
                                if started is None:
                                    continue
                                if (kind == "computer.label.updated" and data.get("label") not in ("Listening", "Paused")
                                        or kind in ("computer.safety.started", "computer.commands", "confirm.request", "say")):
                                    mark("first_feedback_ms")
                                if kind == "task.updated" and data.get("origin") == "user":
                                    if data.get("state") == "active":
                                        if task_id is not None and task_id != data["task_id"]:
                                            raise ValueError("unexpected user task")
                                        task_id = data["task_id"]
                                    elif data.get("state") in ("done", "stopped"):
                                        if data["task_id"] != task_id:
                                            raise ValueError("wrong terminal task")
                                        terminal = data
                                        mark("task_ms")
                                elif kind == "computer.commands":
                                    batch = data["cmds"]
                                    expected = "click 4 6" if not command_ids else 'done "Fixture completed"'
                                    if (len(batch) != 1 or batch[0]["line"] != expected or stop_at is not None
                                            or batch[0]["mode"] != "dry-run" or batch[0]["cmd_id"] in command_ids
                                            or (command_ids and scenario != "W20") or len(command_ids) >= 2):
                                        row["unintended_inputs"] += sum(c.get("line", "").split(" ", 1)[0] in ACTIONS for c in batch)
                                        raise ValueError("unexpected command")
                                    command_ids.append(batch[0]["cmd_id"])
                                    await send("computer.command.results", results=[dict(cmd_id=command_ids[-1], ok=True, at=1.0)])
                                    if len(command_ids) == 1:
                                        mark("first_action_ms")
                                elif kind == "clock.report" and command_ids and data["cmd_id"] == command_ids[0] and not clock_seen:
                                    clocks = [data.get(k) for k in ("net", "inf", "line", "disp")]
                                    if not all(type(v) in (int, float) and math.isfinite(v) and v >= 0 for v in clocks):
                                        raise ValueError("clock mismatch")
                                    clock_seen = True
                                    if scenario == "W07":
                                        stop_at = time.monotonic()
                                        await send("computer.input.nack", scope="escape", cmd_ids=[])
                                    else:
                                        release.set()
                                elif kind == "error":
                                    if (scenario != "W13" or not clock_seen or failure_seen
                                            or not expected_disconnect_error(data)):
                                        raise ValueError("unexpected error")
                                    failure_seen = True
                                elif kind == "confirm.request":
                                    raise ValueError("unexpected confirmation")
                            release.set()
                            await asyncio.gather(*tasks)
                            if scenario == "W20":
                                matched = terminal.get("outcome") == "completed" and len(command_ids) == 2 and not failure_seen
                            else:
                                matched = (terminal.get("outcome") == "stopped" and len(command_ids) == 1
                                           and (peer_closed.is_set() if scenario == "W07" else failure_seen))
                            # Reject an unexpected late command during a bounded
                            # quiet period after the terminal task/HTTP handler.
                            try:
                                async with asyncio.timeout(0.2):
                                    while True:
                                        late = json.loads(await ws.recv())
                                        if late["type"] == "computer.commands":
                                            row["unintended_inputs"] += sum(
                                                c.get("line", "").split(" ", 1)[0] in ACTIONS
                                                for c in late["data"]["cmds"])
                                            raise ValueError("late command")
                                        if late["type"] == "error":
                                            raise ValueError("late error")
                            except TimeoutError:
                                pass
                            if len(requests) != 1 or not clock_seen or not matched:
                                raise ValueError("fixture outcome mismatch")
                            head, body = requests[0]
                            parts = [p for m in body["messages"] if isinstance(m["content"], list)
                                     for p in m["content"] if p["type"] == "image_url"]
                            from base64 import b64decode
                            if (not head.startswith(b"POST /v1/chat/completions HTTP/1.1") or
                                    b"authorization:" in head.lower() or body["model"] != MODEL or
                                    len(parts) != 1 or b64decode(parts[0]["image_url"]["url"].split(",", 1)[1]) != jpeg):
                                raise ValueError("fixture request mismatch")
                            row.update(outcome="pass", reason="")
                        finally:
                            await clean_handlers()
    except OSError:
        if not listeners_ready:
            row.update(outcome="blocked", reason="loopback listener unavailable")
        else:
            row.update(reason="fixture transport or file error")
    except ConnectionClosed:
        row.update(reason="fixture connection closed unexpectedly")
    except TimeoutError:
        row.update(reason="fixture timed out")
    except (ValueError, TypeError, KeyError, IndexError):
        # Never echo an arbitrary protocol payload or endpoint in a report.
        pass
    except Exception:
        row.update(reason="fixture execution error")
    finally:
        try:
            await clean_handlers()
            # This standalone fixture process owns the HTTP pool.
            async with asyncio.timeout(2):
                await _http.aclose_all()
        except Exception:
            row.update(outcome="fail", reason="fixture cleanup failed")
        finally:
            if inherited is None:
                os.environ.pop(TOKEN_ENV, None)
            else:
                os.environ[TOKEN_ENV] = inherited
            row["finished_at"] = utc_now()
    return row


async def run(args):
    ok = True
    with tempfile.TemporaryDirectory(prefix="freefall-windows-pilot-") as tmp:
        for case in args.scenario or SCENARIOS:
            for _ in range(args.runs):
                row = await pilot(case, Path(tmp))
                print(json.dumps(row, allow_nan=False), flush=True)
                ok &= row["outcome"] == "pass"
    return 0 if ok else 2


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, choices=range(1, 11), default=3)
    parser.add_argument("--scenario", action="append", choices=SCENARIOS)
    return asyncio.run(run(parser.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
