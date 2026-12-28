"""A redirect is not a decision, even with a valid-looking answer body."""

import asyncio

import httpx
import pytest

from brain_host import as_brain_host
from freefall.commands import parse_line
from freefall.decide.base import MalformedDecision, risk
from freefall.decide.gemini_decisions import GeminiDecider
from freefall.decide.jev import JevDecider
from freefall.decide.nemotron import NemotronDecider
from freefall.decide.openai_decisions import OpenAIDecisions
from freefall.safety.gate import SafetyGate

BASE = "http://127.0.0.1:9/v1"
LOCATION = "http://127.0.0.1:10/fixture-redirect"
KEY = "fixture-not-a-secret"
BODY_MARKER = "fixture-body-marker"
KINDS = ("openai_decisions", "jev", "gemini_decisions", "nemotron")


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("status", [302, 307, 308])
@pytest.mark.parametrize("follow_redirects", [False, True])
@pytest.mark.parametrize("via_gate", [False, True])
def test_decider_rejects_redirect_before_reading_answer(monkeypatch, kind, status, follow_redirects, via_gate):
    as_brain_host(monkeypatch, "macos")
    seen = []
    answer = {"type": "score", "score": 0.2}
    rows = [{**answer, "name": "risk"}] if kind == "openai_decisions" else {"risk": answer}
    body = {"answers": rows, "fixture_meta": BODY_MARKER}
    factories = {
        "openai_decisions": lambda: OpenAIDecisions(api_key=KEY, base_url=BASE),
        "jev": lambda: JevDecider(api_key=KEY, base_url=BASE),
        "gemini_decisions": lambda: GeminiDecider(api_key=KEY, base_url=BASE),
        "nemotron": lambda: NemotronDecider(base_url=BASE),
    }

    def handle(request):
        seen.append((request.method, str(request.url)))
        if str(request.url) == LOCATION:
            return httpx.Response(200, json=body)
        return httpx.Response(status, json=body, headers={"Location": LOCATION})

    async def run():
        mock = httpx.MockTransport(handle)
        # Even if a client default changes, the decision POST must not follow.
        async with httpx.AsyncClient(transport=mock, follow_redirects=follow_redirects) as client:
            monkeypatch.setattr(f"freefall.decide.{kind}.client", lambda _: client)
            d = factories[kind]()
            if via_gate:
                gate = SafetyGate(decider=d, platform="macos")
                verdict = await gate.check(parse_line("click 500 300"), None, "Task: open the weather app")
                assert verdict.action == "confirm" and "malformed reply" in verdict.backend, (verdict.action, verdict.backend)
                detail = verdict.backend
            else:
                with pytest.raises(MalformedDecision) as caught:
                    await d.decide([risk()], text="synthetic")
                detail = str(caught.value)
                assert f"HTTP {status}" in detail and "redirect" in detail.lower()
            assert len(seen) == 1 and seen[0][0] == "POST" and seen[0][1].startswith(BASE + "/")
            assert LOCATION not in detail and BASE not in detail and KEY not in detail and BODY_MARKER not in detail

    asyncio.run(run())
