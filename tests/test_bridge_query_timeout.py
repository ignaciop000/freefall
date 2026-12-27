"""Exercise a stalled control connection without a brain or desktop session."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from freefall import mcp


@pytest.mark.parametrize("op", ["observe", "tasks", "task_status"])
@pytest.mark.parametrize("stall", ["drain", "read"])
def test_stalled_query_closes_without_retry_or_local_fallback(monkeypatch, op, stall):
    async def run():
        reader = asyncio.StreamReader()
        writer = Mock()
        writer.drain = AsyncMock(side_effect=asyncio.Event().wait if stall == "drain" else None)
        connect = AsyncMock(return_value=(reader, writer))
        monkeypatch.setattr(mcp, "sys", Mock(platform="linux"))
        monkeypatch.setattr(asyncio, "open_unix_connection", connect, raising=False)
        monkeypatch.setattr(mcp, "QUERY_TIMEOUT", 0.01, raising=False)
        bridge = mcp.Bridge()
        with pytest.raises(TimeoutError, match="Brain control query timed out"):
            await asyncio.wait_for(bridge.call(op), timeout=1)
        writer.close.assert_called_once()
        writer.write.assert_called_once()
        connect.assert_awaited_once()
        assert bridge.local is None

    asyncio.run(run())


@pytest.mark.parametrize("op", ["tasks", "run_task"])
def test_windows_reply_and_unbounded_task_submission(monkeypatch, op):
    async def run():
        reader = asyncio.StreamReader()
        writer = Mock()
        writer.drain = AsyncMock()
        bridge = mcp.Bridge()
        monkeypatch.setattr(mcp, "sys", Mock(platform="win32"))
        monkeypatch.setattr(bridge, "_open_windows", AsyncMock(return_value=(reader, writer, "fixture")))
        if op == "run_task":
            monkeypatch.setattr(mcp, "QUERY_TIMEOUT", 0)
        asyncio.get_running_loop().call_soon(reader.feed_data, b'{"value": "ready"}\n')
        assert await asyncio.wait_for(bridge.call(op), timeout=1) == "ready"
        writer.close.assert_called_once()

    asyncio.run(run())


@pytest.mark.parametrize(
    "payload",
    [
        b'{}\n', b'{"offline": false}\n', b'{"offline": true, "value": "ok"}\n',
        b'{"unknown": true}\n', b'[]\n', b'null\n', b'not json\n', b'', b'\xff\n',
        b'{"offline": true}', b'{"error": null}\n', b'{"value": 1, "error": "oops"}\n',
        b'{"offline": false, "offline": true}\n',
        b'{"error": "not authorized", "error": "unauthorized"}\n',
        b'{"value": 1, "value": 2}\n', b'{"value": NaN}\n',
        b'{"value": {"task_id": 1, "task_id": 2}}\n',
    ],
)
@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_uncertain_reply_does_not_replay_to_local_session(monkeypatch, payload, platform):
    async def run():
        reader = asyncio.StreamReader()
        reader.feed_data(payload)
        reader.feed_eof()
        writer = Mock()
        writer.drain = AsyncMock()
        bridge = mcp.Bridge()
        monkeypatch.setattr(mcp, "sys", Mock(platform=platform))
        monkeypatch.setattr(bridge, "_open_windows", AsyncMock(return_value=(reader, writer, "fixture")))
        monkeypatch.setattr(asyncio, "open_unix_connection", AsyncMock(return_value=(reader, writer)), raising=False)
        local_session = Mock()
        local_session.call = AsyncMock(return_value={"task_id": 999})
        local_session.close = AsyncMock()
        bridge.local = local_session
        with pytest.raises(ValueError, match="outcome is unknown.*before retrying"):
            await bridge.call("run_task", text="synthetic task")
        writer.write.assert_called_once()
        writer.close.assert_called_once()
        local_session.call.assert_not_awaited()
        local_session.close.assert_not_awaited()
        assert bridge.local is local_session

    asyncio.run(run())


@pytest.mark.parametrize("payload", [b'{"offline": true}\n', b'{"error": "unauthorized"}\n'])
def test_explicit_windows_offline_or_stale_token_preserves_local_fallback(monkeypatch, payload):
    async def run():
        reader = asyncio.StreamReader()
        reader.feed_data(payload)
        writer = Mock()
        writer.drain = AsyncMock()
        bridge = mcp.Bridge()
        monkeypatch.setattr(mcp, "sys", Mock(platform="win32"))
        monkeypatch.setattr(bridge, "_open_windows", AsyncMock(return_value=(reader, writer, "fixture")))
        bridge.local = Mock()
        bridge.local.call = AsyncMock(return_value=[])
        assert await bridge.call("tasks") == []
        bridge.local.call.assert_awaited_once_with("tasks")
        writer.write.assert_called_once()
        writer.close.assert_called_once()

    asyncio.run(run())


def test_mcp_run_task_reports_uncertain_loopback_reply_without_replay(monkeypatch, tmp_path):
    from mcp.shared.memory import create_connected_server_and_client_session

    async def run():
        requests = []

        async def respond(reader, writer):
            requests.append(await reader.readline())
            writer.write(b'{}\n')
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        listener = await asyncio.start_server(respond, "127.0.0.1", 0)
        port = listener.sockets[0].getsockname()[1]
        endpoint = tmp_path / "control.json"
        endpoint.write_text(f'{{"port": {port}, "token": "fixture"}}', encoding="utf-8")
        monkeypatch.setattr(mcp, "sys", Mock(platform="win32"))
        monkeypatch.setattr(mcp, "socket_path", lambda _: endpoint)
        local_factory = Mock(side_effect=AssertionError("must not create a local session"))
        monkeypatch.setattr(mcp, "Session", local_factory)
        bridge = mcp.Bridge()
        async with listener, create_connected_server_and_client_session(mcp.build(bridge)) as client:
            result = await client.call_tool("freefall_run_task", {"text": "synthetic fixture"})
            assert result.isError
            assert "outcome is unknown" in " ".join(part.text for part in result.content)
        assert len(requests) == 1
        local_factory.assert_not_called()
        assert bridge.local is None

    asyncio.run(run())
