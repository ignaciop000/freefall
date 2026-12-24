"""The Windows bar in a console: what only reads runs, a change asks once."""

import asyncio
from types import SimpleNamespace

import pytest

from freefall.brain import sent_images
from freefall.commands import parse_line
from freefall.config import Config
from freefall.decide.local import LocalDecider
from freefall.safety.gate import TypedLine
from freefall.server.console import SECRETS, UNKNOWN, ConsoleLine, why_ask
from freefall.server.dispatch import BAR_ASKS_S, WireGate
from freefall.server.session import Session
from brain_host import as_brain_host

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
        IN + "'ls\npwd'",
        "",
    ],
)
def test_reading_does_not_ask(line):
    assert why_ask(line, "chrome") == ""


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
        "systemctl restart scanopy-daemon",
        "systemctl daemon-reload",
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
    ):
        assert why_ask(line, "chrome") == SECRETS


def run(monkeypatch, *lines, answer=True, app="chrome", title="Terminal input", sent=None):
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
        assert timeout == data["countdown_s"] == BAR_ASKS_S == 30
        asked.append(data["summary"])
        return answer

    s = SimpleNamespace(cfg=Config(), mode="drive", state={}, held=set(), typed_line=TypedLine(), cmd_id="c")
    s.platform, s.confirmations, s.only_sensitive, s.landing, s.emit = "windows", True, True, landing, emit
    s.label, s.request, s.waited_for_user = label, request, lambda seconds: None

    async def go():
        gate = WireGate(s, LocalDecider())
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
        'type "systemctl restart a"',
        "press return",
        sent=sent,
    )[1]
    # What the client gets is what was checked: a backslash and a t, no Tab key.
    assert parse_line(sent[1]).args["text"] == r"docker ps --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}'"
    assert sent[3].count(r"\n") == 2
    assert len(asked) == 1 and "restart" in asked[0]
    line = ConsoleLine()
    assert line.as_typed("echo 'a\tb'\tc") == "echo 'a\\tb'\tc"
    # The same text in a field that is no console still asks.
    assert run(monkeypatch, r'type "a\tpassword b"', title="Name")[1]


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
            s.waited_for_user(8)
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
