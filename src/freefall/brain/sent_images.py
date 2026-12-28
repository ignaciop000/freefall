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
from ..typed_text import scrub
from ..types import Frame

ENV = "FREEFALL_KEEP_IMAGES"
START = "the screen when the task began"  # Frame.label
LEFT = "the page before this one"
_requests = itertools.count(1)
_told: list[str] = []
_number = 0  # of the newest request


def keep_told(text: str) -> None:
    """Something the next request says besides its pictures, for `NNN_told.txt`.
    Only text the caller knows has nothing the task typed in it."""
    if os.environ.get(ENV):
        _told.append(text)


# Commands a console line in the record is kept whole for. Anything else (a
# password typed at a prompt) is kept as its length.
_KNOWN = re.compile(
    r"\s*(?:/[\w./-]*/|\./)?(sudo |pct |qm |docker |systemctl |service |journalctl |cat |ls\b|cd |grep |find |sed |awk |head |tail |echo |tee |"
    r"cp |mv |rm |mkdir |chmod |chown |ln |touch |apt |apt-get |dpkg |ip |ss |ps\b|kill |sh |bash |ssh |git |nano |vi |"
    r"command |timeout |for |if |while |set |test |env |pvesm |ping |dig |curl |stat |du |df\b|free\b|psql |sqlite3 |"
    r"caddy |nginx |ufw |iptables |reboot\b|shutdown\b|clear\b|printf |export |curl |wget |npm |pip |python\S* |"
    r"install |xcaddy |go |make |cargo |update\b|pgrep |pkill |apt-cache |apt-mark |snmp\w+ |openssl |tar |unzip |diff |"
    r"sort |wc |tr |cut |file |type |which |readlink |hostname|uptime|date|nc |ln |crontab |chroot |pveam |pvesh |"
    r"arp |route |tracert |ipconfig\b|foreach ?\(|\d+\.\.\d+ ?\||dir\b|"
    r"podman |compose |sleep |true\b|[\w./-]+ (?:version|--version|--help)\b|[A-Z][a-z]+-[A-Z]\w+)"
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


def keep_event(what: str, label: str = "told: ", at: float | None = None) -> None:
    """Something that happened besides the commands, among them in `console.txt`."""
    folder = os.environ.get(ENV)
    if not folder:
        return
    try:
        Path(folder).mkdir(mode=0o700, parents=True, exist_ok=True)
        with Path(folder, "console.txt").open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%H:%M:%S', time.localtime(at))} {label}{redact(' '.join(what.split()))}\n")
    except OSError:
        pass  # as in keep


_TYPED = re.compile(r"""\s*(?:type|write)\s+(["'])(.*)\1""", re.S)


def masked(line: str) -> str:
    """A line to or from the planner as the record keeps it: a console command
    whole, any other typed text as its length."""
    m = _TYPED.match(line)
    if m and _KNOWN.match(m.group(2)):
        return _ASSIGNS.sub(r"\1[redacted]", redact(line))
    return redact(scrub(line))


def _add(folder: str, name: str, text: str) -> None:
    Path(folder).mkdir(mode=0o700, parents=True, exist_ok=True)
    Path(folder, name).write_text(text.rstrip() + "\n", encoding="utf-8")


def keep_sent(prompt: str, context: str) -> None:
    """The words of the request whose pictures `keep` just wrote, for
    `NNN_sent.txt`, and once the instructions that go with every request.
    `context` is masked by the caller, entry by entry."""
    folder = os.environ.get(ENV)
    if not folder:
        return
    try:
        if not Path(folder, "prompt.txt").exists():
            _add(folder, "prompt.txt", prompt)
        _add(folder, f"{_number:03}_sent.txt", context)
        keep_event(f"{_number:03}", "sent: ")
    except OSError:
        pass  # as in keep


# The planner uses LF as its command separator. Do not let str.splitlines()
# fragment a payload or remembered value before redaction. Withhold unusual
# non-LF separators conservatively, including in known-console-looking lines.
_NON_LF_BREAKS = frozenset("\r\v\f\x1c\x1d\x1e\x85\u2028\u2029")


def _masked_reply(text: str) -> str:
    lines = text.split("\n")
    kept = []
    for i, line in enumerate(lines):
        crlf = i < len(lines) - 1 and line.endswith("\r")
        content = line[:-1] if crlf else line
        if any(c in _NON_LF_BREAKS for c in content):
            kept.append("[redacted: non-LF line separator]")
        else:
            # Keep the CR until after masking so remembered values still
            # match; only then normalize ordinary CRLF for the record.
            safe = masked(line)
            kept.append(safe.removesuffix("\r") if crlf else safe)
    return "\n".join(kept).strip()


def keep_reply(text: str, began: float | None = None) -> None:
    """What the planner answered, line by line, for `NNN_reply.txt`; `began`
    is the time.time() of its first line."""
    folder = os.environ.get(ENV)
    if not folder or not text.strip():
        return
    try:
        _add(folder, f"{_number:03}_reply.txt", _masked_reply(text))
        keep_event(f"{_number:03}", "replied: ", began)
    except OSError:
        pass  # as in keep


def keep(images: Sequence[Frame]) -> None:
    """One request's pictures: `003_screen-41.jpg` (the frame number the
    record gives for each command), `003_zoom-1.jpg`. Never stops a task."""
    folder = os.environ.get(ENV)
    if not folder:
        return
    global _number
    n = _number = next(_requests)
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
