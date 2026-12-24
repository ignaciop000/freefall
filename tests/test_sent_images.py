"""The pictures of a planner request are kept only where the client asks."""

import asyncio
import itertools

import pytest

from freefall.brain import sent_images

from brain_host import as_brain_host
from test_guide import guide_brain


@pytest.fixture(autouse=True)
def _mac_brain(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    monkeypatch.setattr(sent_images, "_requests", itertools.count(1))


def run():
    brain, _ = guide_brain(["inspect 10 10 60 60\n", 'say "OK"\n'])
    sent = []
    stream = brain.provider.stream

    def spy(messages, images=(), **kw):
        sent.append([i.jpeg for i in images])
        return stream(messages, images=images, **kw)

    brain.provider.stream = spy
    asyncio.run(brain.run("Explain the fields"))
    return sent


def test_every_picture_sent_is_kept_as_it_was_sent(monkeypatch, tmp_path):
    folder = tmp_path / "2026-12-23_23-10-44"
    monkeypatch.setenv(sent_images.ENV, str(folder))
    sent = [jpeg for request in run() for jpeg in request]
    kept = sorted(folder.iterdir())
    assert len(sent) >= 3 and [p.read_bytes() for p in kept] == sent
    assert [p.name[:4] for p in kept] == ["001_", "002_", "002_"]
    assert kept[-1].name == "002_zoom-1.jpg"


def test_nothing_is_written_unasked_or_when_it_cannot_be(monkeypatch, tmp_path):
    monkeypatch.delenv(sent_images.ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    run()
    assert not list(tmp_path.iterdir())
    (tmp_path / "file").write_text("x")
    monkeypatch.setenv(sent_images.ENV, str(tmp_path / "file"))
    assert len(run()) == 2, "the task goes on"
