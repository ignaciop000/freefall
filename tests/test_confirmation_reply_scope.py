"""Only the current confirmation may advance the post-answer frame fence.

Synthetic client events and frames; no desktop, model, or real input.
"""
import asyncio
import json

from freefall.config import Config
from freefall.server.session import Session
from freefall.types import Frame


def session():
    return Session(Config(provider="fake:scripted", decider="local"))


async def reply(s, kind, **data):
    await s.receive(json.dumps(dict(type=kind, data=data)))


def frame(s, seq):
    s.ring.push(Frame(b"fixture", 10, 10, s.clock.now(), seq=seq))


def test_stale_and_duplicate_confirmations_do_not_move_the_answer_fence():
    async def run():
        s = session()
        task = asyncio.create_task(s.request("current", "confirm.request", 2))
        try:
            await asyncio.sleep(0)
            frame(s, 3)
            before_answer = s.ring.newest().seq
            await reply(s, "confirm.reply", confirm_id="expired", approved=True)
            assert s.answered_seq == -1 and not task.done()
            await reply(s, "confirm.reply", confirm_id="current", approved=True)
            assert s.answered_seq == before_answer
            frame(s, 4)  # already a new observation after the genuine answer
            await reply(s, "confirm.reply", confirm_id="current", approved=True)
            assert s.answered_seq == before_answer  # duplicates must not discard frame 4
            assert await task is True
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_confirmation_and_ax_replies_cannot_resolve_the_other_request_kind():
    async def run():
        s = session()
        confirmation = asyncio.create_task(s.request("confirm", "confirm.request", 2))
        query = asyncio.create_task(s.request("query", "ax.query", 2))
        try:
            await asyncio.sleep(0)
            frame(s, 1)
            await reply(s, "confirm.reply", confirm_id="query", approved=True)
            await reply(s, "ax.result", query_id="confirm", elements=[])
            assert not s.pending["query"].done()
            assert not s.pending["confirm"].done()
            assert s.answered_seq == -1
            await reply(s, "confirm.reply", confirm_id="confirm", approved=False)
            await reply(s, "ax.result", query_id="query", elements=[])
            assert await confirmation is False
            assert (await query)["elements"] == []
        finally:
            confirmation.cancel()
            query.cancel()
            await asyncio.gather(confirmation, query, return_exceptions=True)

    asyncio.run(run())


def test_a_confirmation_arriving_after_stop_does_not_move_the_fence():
    async def run():
        s = session()
        s.job = asyncio.create_task(s.request("stopped", "confirm.request", 2))
        await asyncio.sleep(0)
        await s.stop(False)
        assert s.job.cancelled() and not s.pending
        frame(s, 8)
        await reply(s, "confirm.reply", confirm_id="stopped", approved=True)
        assert s.answered_seq == -1

    asyncio.run(run())
