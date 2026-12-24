"""Keep the planner's zooms and accessibility hints tied to the same region."""

import asyncio

import pytest
from PIL import Image, ImageDraw

from freefall.brain.loop import Brain
from freefall.providers.base import ProviderError
from freefall.types import DisplayGeometry, Frame

from test_guide import guide_brain
from test_server import frame
from brain_host import as_brain_host


@pytest.fixture(autouse=True)
def _mac_brain(monkeypatch):
    # The gates here (guide_brain) name macOS: the brain reads key names like a Mac
    # on every runner (tests/conftest.py).
    as_brain_host(monkeypatch, "macos")


@pytest.mark.parametrize("screens", [1, 2, 3])
def test_inspect_numbers_crops_after_the_actual_screen_frames(screens):
    brain, _ = guide_brain(["inspect 96 64 80 70\ninspect 4 5 10 8\n", 'say "OK"\n'])
    brain.cfg.frames_per_turn = 3
    frame = brain.ring.newest()
    for i in range(1, screens):
        brain.ring.push(Frame(frame.jpeg, frame.width, frame.height, 0.1 + i))
    asyncio.run(brain.run("Explain the fields"))

    call = brain.provider.calls[1]
    context = call["messages"][1].content
    assert call["images"] == screens + 2
    assert f"image {screens} for screen coordinates" in context
    assert f"Image {screens + 1} shows inspect (96, 64, 128, 96)" in context
    assert f"Image {screens + 2} shows inspect (4, 5, 14, 13)" in context


@pytest.mark.parametrize(
    ("region", "center"),
    [
        ("96 64 80 70", (112, 80)),  # clipped right and bottom
        ("-8 -4 20 14", (6, 5)),  # clipped left and top
        ("4 5 1 1", (4.5, 5.5)),  # one pixel
    ],
)
def test_inspect_queries_the_center_of_the_visible_pixels(region, center):
    brain, _ = guide_brain([f"inspect {region}\n", 'say "OK"\n'])
    brain.ring.newest().display = DisplayGeometry(1, -300, -50, 256, 192)
    seen = []
    brain.ax_chain = lambda x, y: seen.append((x, y)) or []
    asyncio.run(brain.run("Explain the field"))
    assert seen == [(-300 + 2 * center[0], -50 + 2 * center[1])]
    assert brain.provider.calls[1]["images"] == 2


def test_outside_inspect_does_not_report_an_unrelated_edge_control():
    brain, _ = guide_brain(["inspect 180 120 20 10\n", 'say "OK"\n'])
    brain.ring.newest().display = DisplayGeometry(1, 0, 0, 128, 96)
    seen = []
    brain.ax_chain = lambda x, y: seen.append((x, y)) or []
    asyncio.run(brain.run("Explain the field"))
    assert not seen
    call = brain.provider.calls[1]
    assert call["images"] == 1
    assert "outside the screenshot" in call["messages"][1].content


def test_a_repeated_inspect_of_an_unchanged_region_is_called_out_then_sent_no_picture():
    from freefall.brain.loop import INSPECT_REPEATED

    told = INSPECT_REPEATED.format(box=(4, 5, 14, 13))
    brain, _ = guide_brain(["inspect 4 5 10 8\n"] * 4 + ["inspect 20 20 10 8\n", 'say "OK"\n'])
    brain.cfg.max_turns = 8
    asyncio.run(brain.run("Click the link"))
    calls = brain.provider.calls
    # The first zoom, and the first repeat: the picture again, with the warning.
    assert calls[1]["images"] == 2 and told not in calls[1]["messages"][1].content
    assert calls[2]["images"] == 2 and told in calls[2]["messages"][1].content
    # Further repeats get the warning and no picture.
    assert calls[3]["images"] == 1 and told in calls[3]["messages"][1].content
    assert calls[4]["images"] == 1 and told in calls[4]["messages"][1].content
    # Another region is a new zoom.
    assert calls[5]["images"] == 2 and "same picture" not in calls[5]["messages"][1].content


def test_an_inspect_of_a_region_that_changed_is_not_a_repeat():
    from PIL import Image

    brain, _ = guide_brain(['say "OK"\n'])
    box = (4, 5, 44, 35)
    dark, light = Image.new("RGB", (40, 30), (20, 20, 20)), Image.new("RGB", (40, 30), (250, 250, 250))
    assert not brain._same_inspect(box, dark)  # the first inspect
    assert brain._same_inspect(box, dark)
    assert not brain._same_inspect(box, light)  # same box, the screen changed
    assert not brain._same_inspect((0, 0, 40, 30), light)  # same picture, another box


def test_the_repeat_warning_names_no_image_and_no_command():
    # With several screenshots the coordinates are not on image 1, and Guide never clicks.
    from freefall.brain.loop import INSPECT_REPEATED

    brain, _ = guide_brain(["inspect 4 5 10 8\n", "inspect 4 5 10 8\n", 'say "OK"\n'])
    brain.cfg.frames_per_turn = 3
    frame = brain.ring.newest()
    for i in (1, 2):
        brain.ring.push(Frame(frame.jpeg, frame.width, frame.height, 0.1 + i))
    asyncio.run(brain.run("Explain the fields"))
    context = brain.provider.calls[2]["messages"][1].content
    assert INSPECT_REPEATED.format(box=(4, 5, 14, 13)) in context
    assert "image 3 for screen coordinates" in context and "image 1" not in context
    assert "click" not in INSPECT_REPEATED and "image" not in INSPECT_REPEATED


def test_the_same_pixels_on_another_display_are_a_new_zoom():
    from PIL import Image

    brain, _ = guide_brain(['say "OK"\n'])
    box, crop = (4, 5, 44, 35), Image.new("RGB", (40, 30), (20, 20, 20))

    def on(display_id, width=128):
        return Frame(b"", width, 96, 0.1, display=DisplayGeometry(display_id, 0, 0, 128, 96))

    assert not brain._same_inspect(box, crop, on(11))
    assert brain._same_inspect(box, crop, on(11))  # the control: same display
    assert not brain._same_inspect(box, crop, on(22))  # same pixels, another display
    assert brain._same_inspect(box, crop, on(22))
    assert not brain._same_inspect(box, crop, on(22, width=256))  # the frame changed size


def _looks(pictures):
    """For each picture of one box, whether it counts as the last one again."""
    b = Brain.__new__(Brain)
    b._last_inspect, b._inspect_streak = None, 0
    out = []
    for p in pictures:
        same = b._same_inspect((0, 0, 1720, 550), p)
        b._inspect_streak = b._inspect_streak + 1 if same else 0
        out.append(same)
    return out


def test_a_slow_change_is_measured_from_the_last_picture_the_planner_got():
    grey = [Image.new("L", (1720, 550), v) for v in (20, 21, 22, 23)]
    assert _looks(grey) == [False, True, True, False]


def test_one_new_line_of_text_in_a_large_box_is_a_new_picture():
    page = Image.new("L", (1720, 550), 250)
    more = page.copy()
    ImageDraw.Draw(more).text((40, 60), "Identificaron al acusado de enviar los paquetes", fill=0, font_size=20)
    assert _looks([page, page, more]) == [False, True, False]


@pytest.mark.parametrize("change_on_call", [None, 1, 2], ids=["same-frame", "during-inspect", "during-error"])
def test_unreadable_reply_retries_with_zooms_only_on_the_same_frame(change_on_call):
    brain, _ = guide_brain([])
    brain.cfg.frames_per_turn = 2
    first = brain.ring.newest()
    brain.ring.push(Frame(first.jpeg, first.width, first.height, first.t + 1))
    requests = []

    async def stream(messages, *, images, **kwargs):
        requests.append((list(images), messages[-1].content))
        if len(requests) == change_on_call:
            # A fresh frame can have the same timestamp as the one it replaces.
            old = brain.ring.newest()
            brain.ring.push(Frame(frame(color="black")[13:], old.width, old.height, old.t))
        if len(requests) == 1:
            yield "inspect 96 64 80 70\ninspect 4 5 10 8\n"
        elif len(requests) == 2:
            raise ProviderError("ollama error: tool call parsing failed")
        else:
            yield 'say "OK"\n'

    brain.provider.stream = stream
    result = asyncio.run(brain.run("Explain the fields"))
    assert result.status == "done" and result.turns == 2
    assert len(requests) == 3
    original, _ = requests[1]
    retried, context = requests[2]
    assert len(original) == 4
    assert "could not be read by the model server" in context
    if change_on_call is not None:
        assert retried == brain.ring.latest(2)
        assert "shows inspect" not in context
    else:
        assert retried == original
        assert context.count("Image 3 shows inspect (96, 64, 128, 96)") == 1
        assert context.count("Image 4 shows inspect (4, 5, 14, 13)") == 1


def test_a_retried_turn_sends_the_first_screen_of_the_task_once():
    # The bar adds that screen inside the turn: the retry must not get it twice.
    brain, _ = guide_brain([])
    first = brain.ring.newest()
    first.meta["front_title"] = "Warnings"
    requests = []

    async def stream(messages, *, images, **kwargs):
        requests.append(list(images))
        if len(requests) == 1:
            other = Frame(first.jpeg, first.width, first.height, first.t + 1)
            other.meta["front_title"] = "Console"
            brain.ring.push(other)
            yield "inspect 4 5 10 8\n"
        elif len(requests) == 2:
            yield "inspect 40 40 20 20\n"
        elif len(requests) == 3:
            raise ProviderError("ollama error: tool call parsing failed")
        else:
            yield 'say "OK"\n'

    brain.provider.stream = stream
    asyncio.run(brain.run("Explain the warnings"))
    labels = [[f.label for f in images] for images in requests[2:4]]
    assert labels[0] == labels[1] and len(labels[0]) == 3, labels
