"""Going round between screens that were already seen, with steps that were
already taken: two browser tabs back and forth, each turn a new picture and
another action than the last, so the repeated-step guard never fires. Both
are asked for. A list of checkboxes keeps nearly the same picture, but every
click is a new one; a wizard's Next is the same click on a new picture."""

from __future__ import annotations

import re
from io import BytesIO
from typing import Sequence

from PIL import Image

from ..types import Frame

SIDE = 128  # the screen as SIDE x SIDE grey cells
CELL_DIFF = 24  # grey levels (0-255) that make a cell another one
SAME_CELLS = 48  # the pointer, a clock or a highlighted tab change fewer
SAME_POINT = 24  # pixels between two clicks on the same thing, such as a browser tab
KEEP = 60

# Turns in circles, of the last so many: a popup or a slightly other step now
# and then does not start the count again (measured on a real case, 2026-12-23:
# where it went on to the 31st request; on 2026-12-24 one dialog, opened four times).
WARN_AT, WARN_OF = 3, 6  # before the model is told
END_AT, END_OF = 5, 8  # before its last word

WARNING = (
    "You are going round in circles: in most of the last turns you saw screens you had already seen and repeated "
    "steps you had already taken. More of the same will not help. If your notes and pictures already hold the answer, "
    "give it in this reply, without checking again. Else use what you already read to do something new now. If this cannot be done from here (it needs a server, a file or an answer you do not have), stop: use one "
    'say "..." to tell the user what you found, what is missing and what they can do.'
)
# Turns without a note, a change or typing in a document, before the model is told.
NOTHING_NEW_AT = 6
NOTHING_NEW = (
    f"For {NOTHING_NEW_AT} turns you wrote down nothing new and changed nothing. Write one note now with what you know "
    "and what is still missing. If nothing is missing, answer in this same reply. If something is, do only that step, "
    "and do not go back to what you already read."
)
EACH = (
    " Go through each thing the user asked about, one by one: fixed (you saw it), better left as it is and why, or what "
    "is missing and the next step."
)
LAST_TURN = (
    'The task is out of turns, so it ends with this reply. Do not click or type. Write one say "..." in the user\'s '
    "language: what you found (the exact error and its likely cause), what you changed, and what is left to do, as the "
    "one command or step that comes next. Do not say it is fixed unless you saw it." + EACH
)
LAST_WORD = (
    "You are still going round in circles, so the task ends with this reply. Do not click or type. Write one "
    'say "..." in the user\'s language: what you found, what stopped you, and what the user can do or tell you.' + EACH
)


def thumb(frame: Frame) -> bytes:
    return Image.open(BytesIO(frame.jpeg)).convert("L").resize((SIDE, SIDE), Image.Resampling.BOX).tobytes()


def alike(a: bytes, b: bytes) -> bool:
    return sum(abs(x - y) >= CELL_DIFF for x, y in zip(a, b)) <= SAME_CELLS


def same_around(before: Frame, now: Frame, x: float, y: float) -> bool:
    """Whether the same window is in front and looks the same where a click
    went. A click into a text or a console changes nothing there; a tab, a
    button or an entry in a list shows that it was chosen."""
    if (before.width, before.height) != (now.width, now.height):
        return False
    if before.meta.get("front_title") != now.meta.get("front_title"):
        return False
    box = (max(0, x - 200), max(0, y - 60), min(now.width, x + 200), min(now.height, y + 60))
    a, b = (Image.open(BytesIO(f.jpeg)).convert("L").crop(box).tobytes() for f in (before, now))
    return sum(abs(p - q) >= CELL_DIFF for p, q in zip(a, b)) <= 1000  # the pointer and the cursor


def _same_step(a: str, b: str) -> bool:
    numbers = re.compile(r"-?\d+")
    if numbers.sub("#", a) != numbers.sub("#", b):
        return False
    return all(abs(int(x) - int(y)) <= SAME_POINT for x, y in zip(numbers.findall(a), numbers.findall(b)))


class Circles:
    def __init__(self) -> None:
        self._round: list[bool] = []  # of each turn that counts, whether it was in circles
        self._told = False
        self._screens: list[bytes] = []
        self._steps: list[str] = []
        self._last: list[str] = []

    def turn(self, frame: Frame | None, steps: list[str], tabs: Sequence[tuple[int, int]] = ()) -> str | None:
        """Count one turn: the screen it was planned on, the steps it took.
        What to tell the model now, if anything: WARNING, later LAST_WORD.
        `tabs`: where the browser's tabs are. Going on to one more tab from a
        screen that was seen before is no new step."""
        # `click 5 5 left` is `click 5 5`.
        steps = [re.sub(r"^(click .*\d) left$", r"\1", s.strip()) for s in steps]
        steps = [s for s in steps if not s.startswith(("wait", "sleep"))]
        if frame is None or not steps:
            return None  # only looked or waited
        grey = thumb(frame)
        seen = any(alike(grey, old) for old in self._screens)
        on_tabs = [f"click {x} {y}" for x, y in tabs]
        taken = all(any(_same_step(s, old) for old in [*self._steps, *on_tabs]) for s in steps)
        again = steps == self._last  # a + button, a slow page: the repeated-step guard's
        self._last = steps
        self._screens = [*self._screens, grey][-KEEP:]
        self._steps = [*self._steps, *steps][-KEEP:]
        if seen and taken and again:
            return None
        self._round = [*self._round, seen and taken][-END_OF:]
        if self._told and sum(self._round) >= END_AT:
            return LAST_WORD
        warn = sum(self._round[-WARN_OF:]) >= WARN_AT
        first, self._told = warn and not self._told, warn
        return WARNING if first else None
