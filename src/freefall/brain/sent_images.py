"""Keep the pictures a planner request carries, for the task records of the
Windows bar (clients/core/src/record.rs). The client that starts the brain
names a folder of the user's in FREEFALL_KEEP_IMAGES; without it nothing is
written. The folder is on this computer, and the bytes are the ones sent."""

from __future__ import annotations

import itertools
import os
from pathlib import Path
from typing import Sequence

from ..types import Frame

ENV = "FREEFALL_KEEP_IMAGES"
START = "the screen when the task began"  # Frame.label
_requests = itertools.count(1)
_told: list[str] = []


def keep_told(text: str) -> None:
    """Something the next request says besides its pictures, for `NNN_told.txt`.
    Only text the caller knows has nothing the task typed in it."""
    if os.environ.get(ENV):
        _told.append(text)


def keep(images: Sequence[Frame]) -> None:
    """One request's pictures: `003_screen-41.jpg` (the frame number the
    record gives for each command), `003_zoom-1.jpg`. Never stops a task."""
    folder = os.environ.get(ENV)
    if not folder:
        return
    n = next(_requests)
    zooms = 0
    try:
        Path(folder).mkdir(mode=0o700, parents=True, exist_ok=True)
        for image in images:
            if image.label == START:
                name = "start"
            elif image.label:
                zooms += 1
                name = f"zoom-{zooms}"
            else:
                name = f"screen-{image.seq}"
            Path(folder, f"{n:03}_{name}.jpg").write_bytes(image.jpeg)
        if _told:
            Path(folder, f"{n:03}_told.txt").write_text("\n".join(_told) + "\n", encoding="utf-8")
    except OSError:
        pass  # a full disk or a folder that is gone: the task goes on without its record
    _told.clear()
