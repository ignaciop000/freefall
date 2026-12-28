"""Raw synthetic decision envelopes must be unambiguous before validation."""

import asyncio
from contextlib import asynccontextmanager

import httpx
import pytest

from brain_host import as_brain_host
from freefall.commands import parse_line
from freefall.decide.base import MalformedDecision, Question
from freefall.decide.gemini_decisions import GeminiDecider
from freefall.decide.jev import JevDecider
from freefall.decide.nemotron import NemotronDecider
from freefall.decide.openai_decisions import OpenAIDecisions
from freefall.decide.structured import StructuredDecider, answers
from freefall.safety.gate import SafetyGate

KINDS = ("structured", "openai_decisions", "jev", "gemini_decisions", "nemotron")
QUESTION = Question("risk", "predicate", "Fixture risk?")


def body(kind, defect, *, score=False):
    listed = kind in ("structured", "openai_decisions")
    name = '"name":"risk",' if listed else ""
    value = "score" if score else ("probability" if listed else "noul")
    answer_type = "score" if score else ("predicate" if listed else "noul")
    row = f'{{{name}"type":"{answer_type}","{value}":0.2'
    if defect == "duplicate-value":
        row += f',"{value}":0.2'
    if defect == "duplicate-nested":
        row += ',"probabilities":{"fixture":0.2,"fixture":0.2}'
    if defect in ("NaN", "Infinity", "-Infinity", "1e999"):
        row += f',"fixture_meta":{defect}'
    row += "}"
    wrapped = f'[{row}]' if listed else f'{{"risk":{row}}}'
    if defect == "duplicate-envelope":
        return f'{{"answers":{wrapped},"answers":{wrapped}}}'
    return f'{{"answers":{wrapped}}}'


class Stub:
    name = "fixture"

    def __init__(self, raw):
        self.raw = raw

    async def stream(self, *args, **kwargs):
        yield self.raw


@asynccontextmanager
async def decider(monkeypatch, kind, raw):
    if kind == "structured":
        yield StructuredDecider(Stub(raw))
        return
    base = "http://127.0.0.1:9/v1"
    factories = {
        "openai_decisions": lambda: OpenAIDecisions(api_key="synthetic", base_url=base),
        "jev": lambda: JevDecider(api_key="synthetic", base_url=base),
        "gemini_decisions": lambda: GeminiDecider(api_key="synthetic", base_url=base),
        "nemotron": lambda: NemotronDecider(base_url=base),
    }
    transport = httpx.MockTransport(lambda _: httpx.Response(200, content=raw.encode()))
    async with httpx.AsyncClient(transport=transport) as client:
        monkeypatch.setattr(f"freefall.decide.{kind}.client", lambda _: client)
        yield factories[kind]()


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    "defect", ["duplicate-value", "duplicate-envelope", "duplicate-nested", "NaN", "Infinity", "-Infinity", "1e999"]
)
def test_ambiguous_raw_decision_is_malformed(monkeypatch, kind, defect):
    async def run():
        async with decider(monkeypatch, kind, body(kind, defect)) as d:
            with pytest.raises(MalformedDecision) as caught:
                await d.decide([QUESTION], text="synthetic")
            assert "fixture_meta" not in str(caught.value)

    asyncio.run(run())


@pytest.mark.parametrize("kind", KINDS)
def test_valid_decision_is_unchanged(monkeypatch, kind):
    async def run():
        async with decider(monkeypatch, kind, body(kind, None)) as d:
            (answer,) = await d.decide([QUESTION], text="synthetic")
            assert answer.probability == 0.2

    asyncio.run(run())


@pytest.mark.parametrize("kind", KINDS)
def test_gate_asks_on_an_ambiguous_decision(monkeypatch, kind):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with decider(monkeypatch, kind, body(kind, "duplicate-value", score=True)) as d:
            gate = SafetyGate(decider=d, platform="macos")
            verdict = await gate.check(parse_line("click 500 300"), None, "Task: open the weather app")
            assert verdict.action == "confirm" and "malformed reply" in verdict.backend

    asyncio.run(run())


@pytest.mark.parametrize(
    "probs",
    [
        [{"value": "1", "probability": 0.1}, {"value": "1", "probability": 0.1}, {"value": "2", "probability": 0.9}],
        [{"value": 1, "probability": 0.1}, {"value": "1", "probability": 0.1}, {"value": "2", "probability": 0.9}],
    ],
)
def test_normalized_probability_keys_must_be_unique(probs):
    question = Question("target", "choice", "Which fixture?", ["1", "2"])
    rows = [{"name": "target", "type": "choice", "choice": "2", "probabilities": probs}]
    with pytest.raises(MalformedDecision):
        answers([question], rows, "fixture", 0)


def test_normalized_direct_score_probability_dict_keys_must_be_unique():
    question = Question("risk", "score", "Fixture risk?", levels=5)
    rows = [{"name": "risk", "type": "score", "score": 0.2, "probabilities": {1: 0.1, "1": 0.2}}]
    with pytest.raises(MalformedDecision):
        answers([question], rows, "fixture", 0)
