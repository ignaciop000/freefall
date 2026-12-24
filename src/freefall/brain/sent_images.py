"""Keep the pictures a planner request carries, for the task records of the
Windows bar (clients/core/src/record.rs). The client that starts the brain
names a folder of the user's in FREEFALL_KEEP_IMAGES; without it nothing is
written. The folder is on this computer, and the bytes are the ones sent."""

from __future__ import annotations

import itertools
import os
import re
import time
from pathlib import Path
from typing import Sequence

from ..redact import redact
from ..types import Frame

ENV = "FREEFALL_KEEP_IMAGES"
START = "the screen when the task began"  # Frame.label
LEFT = "the page before this one"
_requests = itertools.count(1)
_told: list[str] = []


def keep_told(text: str) -> None:
    """Something the next request says besides its pictures, for `NNN_told.txt`.
    Only text the caller knows has nothing the task typed in it."""
    if os.environ.get(ENV):
        _told.append(text)


# Commands a console line in the record is kept whole for. Anything else (a
# password typed at a prompt) is kept as its length.
_KNOWN = re.compile(
    r"\s*(sudo |pct |qm |docker |systemctl |service |journalctl |cat |ls\b|cd |grep |find |sed |awk |head |tail |echo |tee |"
    r"cp |mv |rm |mkdir |chmod |chown |ln |touch |apt |apt-get |dpkg |ip |ss |ps\b|kill |sh |bash |ssh |git |nano |vi |"
    r"command |timeout |for |if |while |set |test |env |pvesm |ping |dig |curl |stat |du |df\b|free\b|psql |sqlite3 |"
    r"caddy |nginx |ufw |iptables |reboot\b|shutdown\b|clear\b|printf |export |curl |wget |npm |pip |python\S* |[A-Z][a-z]+-[A-Z]\w+)"
)
_ASSIGNS = re.compile(
    r"(?i)(\w*(?:passw\w*|pwd|secret|token|api_?key)\w*['\"]?\s*[=: ]\s*)('[^']*'|\"[^\"]*\"|[^\s'\"]+)"
)


def command_lines(text: str) -> list[str]:
    """The lines a shell takes one by one: a line break inside quotes is part
    of its command. What a quote never closes is all in the last one."""
    lines, quote, skip = [""], "", False
    for c in text:
        if skip:
            skip = False
        elif c == "\\" and quote != "'":
            skip = True
        elif c == quote:
            quote = ""
        elif not quote and c in "'\"":
            quote = c
        elif not quote and c == "\n":
            lines.append("")
            continue
        lines[-1] += c
    return lines


def keep_console(ran: str, label: str = "") -> None:
    """A command the task ran in a console, or wanted to (`label` says why it did not), for `console.txt`,
    at once: the task may end with it. Passwords it names are cut out as far as they show."""
    folder = os.environ.get(ENV)
    if not folder:
        return
    lines = []
    for line in command_lines(ran):
        kept = _ASSIGNS.sub(r"\1[redacted]", redact(line)) if _KNOWN.match(line) else f"[{len(line)} chars]"
        kept = kept.replace("\n", "\\n").replace("\t", "\\t")
        lines.append(f"{time.strftime('%H:%M:%S')} {label}{kept}\n")
    try:
        Path(folder).mkdir(mode=0o700, parents=True, exist_ok=True)
        with Path(folder, "console.txt").open("a", encoding="utf-8") as f:
            f.writelines(lines)
    except OSError:
        pass  # as in keep


def keep_event(what: str, label: str = "told: ") -> None:
    """Something that happened besides the commands, among them in `console.txt`."""
    folder = os.environ.get(ENV)
    if not folder:
        return
    try:
        Path(folder).mkdir(mode=0o700, parents=True, exist_ok=True)
        with Path(folder, "console.txt").open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {label}{redact(' '.join(what.split()))}\n")
    except OSError:
        pass  # as in keep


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
            if image.label in (START, LEFT):
                name = "start" if image.label == START else "before"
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
