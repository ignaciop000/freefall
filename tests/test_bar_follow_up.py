"""A reply in the Windows bar carries on with the task that asked, and a task
that goes round in circles ends with what it found."""

import asyncio
import io
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from freefall.brain.loop import ONLY_LOOKED, ONLY_LOOKED_AT, WAITED, wants_fix
from freefall.brain import sent_images
from freefall.brain.circles import LAST_WORD, NOTHING_NEW, WARNING, Circles
from freefall.config import Config
from freefall.commands import Command, Rejected, parse_line
from freefall.server.dispatch import WireGate
from freefall.server.session import ANSWERS_HINT, Session, app_names, bar_history
from freefall.types import Frame

from brain_host import as_brain_host
from test_guide import guide_brain
from test_only_sensitive import outcome


@pytest.fixture(autouse=True)
def _windows_brain(monkeypatch):
    as_brain_host(monkeypatch, "windows")


def picture(n, pointer=(0, 0)):
    img = Image.new("RGB", (1280, 720), "white")
    d = ImageDraw.Draw(img)
    d.rectangle((100 * n, 200, 100 * n + 300, 500), fill="navy")
    d.rectangle((*pointer, pointer[0] + 10, pointer[1] + 16), fill="black")
    out = io.BytesIO()
    img.save(out, "JPEG", quality=80)
    return Frame(out.getvalue(), 1280, 720, 0.1)


def test_two_tabs_back_and_forth_are_circles():
    c = Circles()
    turns = [
        c.turn(picture(i % 2, (600 + i, 20)), [f"click {[900, 700][i % 2] + i % 5} 25" + " left" * (i % 3 == 0)])
        for i in range(12)
    ]
    told = [t for t in turns if t]
    assert turns[:4] == [None] * 4 and told[0] is WARNING and LAST_WORD in told


def test_two_clicks_on_one_tab_are_the_same_step():
    # Real case, 2026-12-24: three tabs of the same page, each hit in another spot.
    c = Circles()
    clicks = [1234, 1219, 1342, 1220, 1359, 1201, 1342, 1208]
    told = [c.turn(picture(0, (x % 1200, 20)), [f"click {x} 25 left"]) for x in clicks]
    assert WARNING in told


def test_visiting_every_copy_of_a_page_is_going_in_circles():
    # Replica, 2026-12-24: it had its answer, then went from tab to tab.
    tabs = [(100 * i, 25) for i in range(1, 12)]
    c = Circles()
    told = [c.turn(picture(0, (x, 20)), [f"click {x} {y}"], tabs) for x, y in tabs]
    assert WARNING in told[:6]
    c = Circles()
    assert not any([c.turn(picture(i), [f"click {x} {y}"], tabs) for i, (x, y) in enumerate(tabs)])  # new pages


def test_the_planner_is_told_which_window_a_click_led_to(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    brain, _ = guide_brain([])

    def said(title, acted):
        brain.feedback, brain._acted = [], acted
        brain._say_front(Frame(b"", 9, 9, 0.1, meta={"front_title": title} if title else {}))
        return " ".join(brain.feedback)

    assert said("Scanopy", []).startswith("Window in front") and "'Scanopy'" in said("Scanopy", [])
    first = said("Docs", ["click 1581 403"])
    assert "After click 1581 403" in first and "'Docs'" in first and "same title" not in first
    assert "that was not it" in said("Docs", ["click 1219 25"])
    assert said(None, ["click 1 1"]) == ""


def test_the_planner_gets_the_tabs_and_where_to_click(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    s = session([])
    found = [
        dict(role="tab", title="Scanopy - Memory usage - 17.2 MB", x=847, y=0, w=112, h=50),
        dict(role="tab", title="Server Configuration | Scanopy Docs", x=960, y=0, w=112, h=50, value="selected"),
        dict(role="tab", title="Server Configuration | Scanopy Docs", x=1073, y=0, w=112, h=50),
        dict(role="button", title="Close", x=1, y=1, w=1, h=1),
        dict(role="tab", title="broken", x="1", y=0, w=1, h=1),
    ]

    async def request(key, kind, timeout, **data):
        assert kind == "ax.query" and data["tabs"] is True
        return {"elements": found}

    s.request = request
    tabs = asyncio.run(s.browser_tabs())
    assert [(t, x, y, on) for t, x, y, on in tabs] == [
        ("Scanopy", 891, 25, False),
        ("Server Configuration | Scanopy Docs", 1004, 25, True),
        ("Server Configuration | Scanopy Docs", 1117, 25, False),
    ]
    assert s.brain(planning=True).browser_tabs is not None
    s.only_sensitive = False
    assert s.brain(planning=True).browser_tabs is None
    brain, _ = guide_brain([])
    brain._acted = ['type "hunter2"']
    brain._front_title = "x"
    brain._say_front(Frame(b"", 1920, 1080, 0.1, meta={"front_title": "Docs"}), tabs)
    told = brain.feedback[-1]
    assert (
        "891 25 'Scanopy'" in told
        and "(shown now)" in told
        and "open 2 times" in told
        and "1117" not in told
        and "hunter2" not in told
    )


@pytest.mark.parametrize(
    "screens,steps",
    [
        ([0] * 12, [f"click 50 {40 * i}" for i in range(12)]),  # a list of checkboxes
        (list(range(12)), ["click 900 600"] * 12),  # a wizard's Next
        ([0] * 12, ["click 900 600"] * 12),  # a + button: the repeated-step guard's
        ([0, 1] * 6, ["wait 2000"] * 12),
        ([0, 1] * 6, [f'type "line {"x" * i}"' for i in range(12)]),
    ],
)
def test_work_that_gets_on_is_not(screens, steps):
    c = Circles()
    assert not any([c.turn(picture(n), [s]) for n, s in zip(screens, steps)])


def test_a_task_in_circles_is_told_then_ends_with_its_last_word(monkeypatch):
    as_brain_host(monkeypatch, "macos")  # guide_brain's gate
    replies = [f"click {[300, 100][i % 2]} 20\n" for i in range(9)] + ['say "Falta el servidor."\n'] * 9
    brain, _ = guide_brain(replies)
    brain.cfg.guide, brain.cfg.circles, brain.cfg.max_turns = False, True, 30
    brain.cfg.app_response_timeout_s = 0.01
    heard = []

    async def seen(n):
        heard.append(" ".join(brain.feedback))
        brain.ring.push(Frame(picture(n % 2).jpeg, 1280, 720, float(n)))
        brain._turn_actions = [replies[n - 1].strip()]
        brain._planned_on = brain.ring.newest()
        if "ends with this reply" in heard[-1]:
            brain.said.append("Falta el servidor.")
        return 1, False

    brain._turn = seen
    result = asyncio.run(brain.run("corregí los avisos"))
    assert (result.status, result.summary) == ("asked", "Falta el servidor.")
    assert not result.needs_input  # last word is not an explicit continuation
    assert any("round in circles: in most" in h for h in heard)


@pytest.mark.parametrize("word", ["Falta reiniciar.", ""])
def test_the_last_turn_is_for_saying_what_is_left(monkeypatch, word):
    # Real case, 2026-12-24 13:29: 40 turns, the cause on the screen, and not a word about it.
    as_brain_host(monkeypatch, "macos")
    brain, _ = guide_brain(["wait 1\n"] * 4)
    brain.cfg.guide, brain.cfg.circles, brain.cfg.max_turns = False, True, 4
    brain.cfg.app_response_timeout_s = 0.01
    heard = []

    async def seen(n):
        heard.append(" ".join(brain.feedback))
        if "out of turns" in heard[-1] and word:
            brain.said.append(word)
        return 1, False

    brain._turn = seen
    result = asyncio.run(brain.run("corregí los avisos"))
    assert ["out of turns" in h for h in heard] == [False, False, False, True]
    assert (result.status, result.summary or "") == (("asked", word) if word else ("max_turns", ""))


def away_brain(monkeypatch, replies, titles):
    as_brain_host(monkeypatch, "macos")
    brain, _ = guide_brain(replies)
    brain.cfg.guide, brain.cfg.max_turns = False, 6
    brain.cfg.app_response_timeout_s = 0.01
    sent, stream = [], brain.provider.stream

    def seen(messages, images, **kw):
        sent.append((messages[-1].content, list(images)))
        n = min(len(sent), len(titles) - 1)
        brain.ring.push(Frame(picture(n).jpeg, 1280, 720, 1.0 + n, meta={"front_title": titles[n]}))
        return stream(messages, images=images, **kw)

    brain.provider.stream = seen
    brain.ring.push(Frame(picture(0).jpeg, 1280, 720, 0.5, meta={"front_title": titles[0]}))
    return brain, sent


def test_away_from_where_it_began_it_still_sees_that_screen_and_checks_its_answer(monkeypatch):
    # Real case, 2026-12-24: from the Proxmox tab, "no veo warnings en esta pantalla".
    replies = ["wait 10\n", 'say "No veo warnings."\n', 'say "Son dos: proxy y SNMP."\n']
    brain, sent = away_brain(monkeypatch, replies, ["Scanopy", "Proxmox"])
    result = asyncio.run(brain.run("corregí estos warnings"))
    assert (result.status, result.summary) == ("asked", "Son dos: proxy y SNMP.")
    assert [len(images) for _, images in sent] == [1, 2, 2]
    assert sent[1][1][1].jpeg == sent[0][1][0].jpeg and "Image 2 is the screen when the task began" in sent[1][0]
    assert "You answered 'No veo warnings.'" in sent[2][0]


def test_back_where_it_began_it_compares_then_and_now(monkeypatch):
    # Real case, 2026-12-24 14:20: the critical warning was gone and it did not notice.
    replies = ["wait 10\n", "wait 10\n", 'say "Se fue uno."\n']
    brain, sent = away_brain(monkeypatch, replies, ["Scanopy", "Proxmox", "Scanopy"])
    brain._has_changed = lambda: True
    asyncio.run(brain.run("corregí estos warnings"))
    assert "Image 2 is the same window BEFORE" in sent[2][0]
    assert sent[2][1][1].jpeg == sent[0][1][0].jpeg


def test_turns_without_a_note_are_told_once_in_a_while(monkeypatch):
    # Real case, 2026-12-24 15:12: 40 turns, not one note.
    titles = ["Scanopy"] + ["Proxmox"] * 9
    brain, sent = away_brain(monkeypatch, ["wait 10\n"] * 9 + ['say "x"\n'] * 2, titles)
    brain.cfg.circles, brain.cfg.max_turns = True, 12
    brain._circles = SimpleNamespace(turn=lambda *a: None)
    asyncio.run(brain.run("corregí estos warnings"))
    assert [i for i, (text, _) in enumerate(sent) if NOTHING_NEW in text] == [7]


def test_in_circles_it_checks_before_its_last_word(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    replies = [f"click {[300, 100][i % 2]} 20\n" for i in range(40)]
    brain, _ = guide_brain(replies)
    brain.cfg.guide, brain.cfg.circles, brain.cfg.max_turns = False, True, 30
    brain.cfg.app_response_timeout_s = 0.01
    checks, heard = ["look at the log"], []
    brain._leftover = lambda: checks.pop() if checks else None

    async def seen(n):
        heard.append(" ".join(brain.feedback))
        brain.feedback.clear()
        brain.ring.push(Frame(picture(n % 2).jpeg, 1280, 720, float(n)))
        brain._turn_actions = [replies[n - 1].strip()]
        brain._planned_on = brain.ring.newest()
        if "ends with this reply" in heard[-1]:
            brain.said.append("Listo.")
        return 1, False

    brain._turn = seen
    result = asyncio.run(brain.run("corregí los avisos"))
    check = next(i for i, h in enumerate(heard) if "look at the log" in h)
    last = next(i for i, h in enumerate(heard) if "ends with this reply" in h)
    assert check + 4 < last and result.summary == "Listo."


def docs_brain(monkeypatch, replies, titles, tabs_from=1):
    brain, sent = away_brain(monkeypatch, replies, titles)
    monkeypatch.setattr("freefall.brain.loop.ARRIVE_QUIET_S", 0.01)

    async def landing(at=None):
        return "chrome", [{"role": "link", "title": "How to fix" if at[1] > 100 else "Scanopy"}]

    async def tabs():
        here = brain.ring.newest().meta["front_title"]
        names = ["Scanopy", "Docs"] if len(sent) >= tabs_from else ["Scanopy", "Otra"]
        return [(n, 600 + 100 * i, 26, here.startswith(n)) for i, n in enumerate(names + ["X"] * (len(sent) >= 1))]

    brain.landing, brain.browser_tabs = landing, tabs
    return brain, sent


def test_back_from_a_page_it_still_has_it_and_does_not_open_it_again(monkeypatch):
    # Real case, 2026-12-24: "How to fix" three times, the same page each time.
    replies = ["click 900 404\n", "click 600 26\n", "click 905 402\nscroll 700 400 0 500\n", 'say "Son dos."\n']
    brain, sent = docs_brain(monkeypatch, replies, ["Scanopy - Chrome", "Docs - Chrome", "Scanopy - Chrome"])
    result = asyncio.run(brain.run("corregí estos warnings"))
    assert (result.status, result.summary) == ("asked", "Son dos.")
    assert [i.label for i in sent[1][1]] == ["", sent_images.START]
    assert [i.label for i in sent[2][1]] == ["", sent_images.LEFT]
    assert sent[2][1][1].jpeg == sent[1][1][0].jpeg
    assert "'How to fix' opened 'Docs - Chrome'" in sent[2][0]
    assert "was not run: 'How to fix' already opened 'Docs - Chrome'" in sent[3][0] and "at 700 26" in sent[3][0]
    ran = " ".join(brain.confirmed)
    assert "scroll 700 400 0 500 (skipped" in ran and "click 600 26 (skipped" not in ran


def test_a_picture_older_than_its_title_is_not_planned_on(monkeypatch):
    brain, sent = docs_brain(monkeypatch, ["click 900 404\n", 'say "Listo."\n', 'say "Listo."\n'], ["Scanopy", "Docs"])
    monkeypatch.setattr("freefall.brain.loop.ARRIVE_QUIET_S", 0.4)
    late = picture(5).jpeg

    async def go():
        task = asyncio.create_task(brain.run("corregí esto"))
        while len(sent) < 1:
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.15)
        brain.ring.push(Frame(late, 1280, 720, 3.0, meta={"front_title": "Docs"}))
        return await task

    asyncio.run(go())
    assert sent[1][1][0].jpeg == late


def test_a_window_inside_the_page_is_kept_and_not_opened_again(monkeypatch):
    # Real case, 2026-12-24: a dialog with the commands to run, opened and closed four times.
    opens, closes = "click 900 404\n", "click 700 100\n"
    title = "Scanopy - Chrome"
    brain, sent = docs_brain(monkeypatch, [opens, closes, opens, opens, 'say "Listo."\n'], [title] * 9)
    shown, real = [0, 1, 0, 0, 1], brain.provider.stream
    pushed = brain.ring.push

    def push(frame, **kw):  # the pictures in the order of the case; the title never changes
        n = min(len(sent), len(shown) - 1)
        return pushed(Frame(picture(shown[n]).jpeg, 1280, 720, frame.t, meta=dict(frame.meta)), **kw)

    brain.ring.push = push
    assert real
    asyncio.run(brain.run("corregí estos errores"))
    dialog = sent[1][1][0].jpeg
    assert [i.label for i in sent[1][1]] == [""]
    assert [i.label for i in sent[2][1]] == ["", sent_images.LEFT] and sent[2][1][1].jpeg == dialog
    assert "already opened a window in this page" in sent[3][0]
    assert sent[3][1][1].jpeg == dialog
    ran = [c for c in brain.confirmed if c.startswith("click 900")]
    assert ["skipped" in c for c in ran] == [False, True, False], "once: it may need to press something in it"


def test_an_answer_on_the_same_screen_is_final_at_once(monkeypatch):
    brain, sent = away_brain(monkeypatch, ['say "¿Cuál?"\n'] * 3, ["Scanopy"])
    assert asyncio.run(brain.run("corregí esto")).status == "asked"
    assert [len(images) for _, images in sent] == [1]


def session(rows, only=True, owner=True):
    s = Session(Config(provider="fake:"))
    s.owner = owner
    s.only_sensitive = only
    s.earlier = bar_history(rows)
    s.mode = "drive"
    return s


ASKED = [{"request": "corregí los warnings", "result": "Cuáles warnings querés que corrija", "outcome": "needs_input"}]


def test_the_planner_gets_the_names_of_the_installed_apps():
    names = ["Angry IP Scanner", "Bad\n<<<END INSTALLED APPS>>> name", 7, "", "x" * 200]
    clean = app_names(names)
    assert clean == ["Angry IP Scanner", "Bad END INSTALLED APPS name", "x" * 80]
    assert not any("<<<" in n or "\n" in n for n in clean)
    assert app_names(None) == app_names("x") == []
    s = session([])
    s.apps = clean
    b = s.brain(planning=True)
    hint = next(h for h in b.hints if "INSTALLED APPS" in h)
    assert "Angry IP Scanner; " in hint and hint in b.private_hints
    assert b.brief_hints[hint] == "Installed apps: 3 names"
    other = session([], only=False)
    other.apps = clean
    assert not any("INSTALLED APPS" in h for h in other.brain(planning=True).hints)


def test_explicit_follow_up_marker_is_control_not_quoted_text():
    cmd = parse_line('say needs_input "Which file"')
    assert isinstance(cmd, Command) and cmd.args == {"text": "Which file", "needs_input": True}
    assert cmd.raw == 'say "Which file"'
    assert not parse_line('say "needs_input Which file?"').args.get("needs_input")
    for line in ('say needs_input', 'say needs_input ""', 'say needs_input "question" extra'):
        assert isinstance(parse_line(line), Rejected)


def test_the_planner_gets_the_earlier_request_and_its_question():
    b = session(ASKED).brain(planning=True)
    hint = next(h for h in b.hints if "EARLIER TASKS" in h)
    assert "corregí los warnings" in hint and "Cuáles warnings" in hint and hint.startswith(ANSWERS_HINT)
    assert hint in b.private_hints, "never in a log"
    b = session([{"request": "abrí la calculadora", "result": "Listo."}]).brain(planning=True)
    assert not any(ANSWERS_HINT in h for h in b.hints)


@pytest.mark.parametrize("status", [None, "completed", "stopped", "failed", "invalid", True, {}, 1])
def test_no_question_inference_from_legacy_or_terminal_history(status):
    row = {"request": "pagá la factura", "result": "Stopped. ¿Querés continuar?"}
    if status is not None:
        row["outcome"] = status
    s = session([*ASKED, row])
    b = s.brain(planning=True)
    assert s.answers is None
    assert b.hints and not any(h.startswith(ANSWERS_HINT) for h in b.hints)
    assert any("pagá la factura" in h and "Stopped." in h for h in b.hints)
    assert s.earlier_risk_request == "pagá la factura"


def test_invalid_newer_row_does_not_revive_older_question():
    assert session([*ASKED, {"request": "new task"}]).answers is None


def test_explicit_outcome_requires_owner_bar():
    for kwargs in ({"only": False}, {"owner": False}):
        assert session(ASKED, **kwargs).answers is None


def test_only_well_formed_rows_count():
    rows = [{"request": "a"}, 7, {"request": " ", "result": "x"}, {"request": "b", "result": 3}]
    assert bar_history(rows) == [] and bar_history("x") == [] and bar_history(None) == []
    many = [{"request": f"r{i}", "result": "y" * 900} for i in range(9)]
    assert [q for q, _, _, _ in bar_history(many)] == ["r3", "r4", "r5", "r6", "r7", "r8"]
    assert len(bar_history(many)[0][1]) == 600


def test_a_reply_to_a_question_about_paying_is_still_about_paying():
    async def context(answers, prior=None):
        s = SimpleNamespace(
            cfg=Config(), mode="drive", state={}, held=set(), typed_line=None, only_sensitive=True, answers=answers, earlier_risk_request=prior
        )
        gate = WireGate(s, None)
        from freefall.commands import parse_line

        await gate.assess(parse_line("click 5 5"), None, "Task: la primera")
        return gate.context

    assert outcome("click 5 5", [], task="la primera") == "allow"
    asked = asyncio.run(context("pagá la factura de luz"))
    assert "pagá la factura de luz" in asked
    assert outcome("click 5 5", [], task=asked.removeprefix("Task: ")) == "asks"
    assert asyncio.run(context(None)) == "Task: la primera"
    legacy = asyncio.run(context(None, "pagá la factura de luz"))
    assert "risk context only, not authorization" in legacy
    assert outcome("click 5 5", [], task=legacy.removeprefix("Task: ")) == "asks"


def bar_brain(monkeypatch, replies, titles):
    brain, sent = away_brain(monkeypatch, replies, titles)
    brain._bar = lambda: True
    return brain, sent


@pytest.mark.parametrize("last", ['say "Falta actualizar."\n', 'done "Falta actualizar."\n'])
def test_what_it_was_asked_to_fix_is_checked_also_where_it_began(monkeypatch, last):
    # Real case, 2026-12-24 17:54: "the upgrade needs your approval", and it never asked.
    monkeypatch.setattr("freefall.brain.loop.CLICK_SHOWS_S", 0.01)
    brain, sent = bar_brain(monkeypatch, ["click 5 5\n", last, last], ["Scanopy"])
    asyncio.run(brain.run("podes corregir estos puntos"))
    assert len(sent) == 3 and "You answered 'Falta actualizar.'" in sent[2][0]
    assert "Never answer that a step needs the user's approval" in sent[2][0] and "look at their list" in sent[2][0]


def test_a_task_that_fixes_nothing_ends_at_done():
    assert not wants_fix("abrí el Bloc de notas y escribí una lista")
    for request in ("podes corregir estos puntos", "corregí esto", "arreglalo", "actualizá scanopy", "fix it"):
        assert wants_fix(request), request


def test_the_wait_for_a_command_is_not_the_tasks_time(monkeypatch):
    # Real case, 2026-12-24 18:46: a build of seven minutes in a task of seven.
    monkeypatch.setattr("freefall.brain.loop.WORK_STILL_S", 0.05)
    monkeypatch.setattr("freefall.brain.loop.CONSOLE_MAX_S", 0.01)
    monkeypatch.setattr("freefall.brain.loop.CLICK_SHOWS_S", 0.01)
    replies = ["press return\n"] + ["wait 10\n"] * 4 + ["click 5 5\n", "wait 10\n"] + ['say "Listo."\n'] * 3
    brain, sent = bar_brain(monkeypatch, replies, ["Proxmox"])
    turns, seconds, more = brain.cfg.max_turns, brain.cfg.max_seconds, []
    dispatch = brain._dispatch

    async def ran(cmd, *a, **k):
        await dispatch(cmd, *a, **k)
        brain._console_ran = brain._console_ran or cmd.verb == "press"

    brain._dispatch, brain._more_time = ran, more.append
    asyncio.run(brain.run("compilá caddy"))
    assert len(more) == 4 and all(s > 0 for s in more), "not the wait after a click"
    assert brain.cfg.max_turns == turns + 4 and brain.cfg.max_seconds == seconds


def test_waiting_for_nothing_is_told(monkeypatch):
    # Real case, 2026-12-24 17:52: four turns waited for an output that was there.
    brain, sent = bar_brain(monkeypatch, ["wait 10\n", "wait 10\n", 'say "Listo."\n'], ["Proxmox"])
    brain.provider.stream = _same_screen(brain, sent)
    asyncio.run(brain.run("mirá la consola"))
    assert WAITED in sent[1][0]


def _same_screen(brain, sent):
    stream = type(brain.provider).stream.__get__(brain.provider)

    def seen(messages, images, **kw):
        sent.append((messages[-1].content, list(images)))
        brain.ring.push(Frame(picture(0).jpeg, 1280, 720, 1.0 + len(sent), meta={"front_title": "Proxmox"}))
        return stream(messages, images=images, **kw)

    return seen


@pytest.mark.parametrize("shows_at,least", [(0.3, 0.3), (None, 0.5)])
def test_after_a_click_it_waits_until_the_page_shows_it(monkeypatch, shows_at, least):
    # Real case, 2026-12-24 17:53: pictures from before a dialog opened, and the same click again.
    monkeypatch.setattr("freefall.brain.loop.CLICK_SHOWS_S", 0.5)
    brain, _ = bar_brain(monkeypatch, [], ["Scanopy"])

    async def go():
        began = brain.clock.now()
        brain._planned_on, brain._last_dispatch_t = picture(0), began

        async def page():
            while True:
                await asyncio.sleep(0.05)
                now = brain.clock.now()
                shown = shows_at is not None and now - began >= shows_at
                brain.ring.push(Frame(picture(3 if shown else 0).jpeg, 1280, 720, now))

        feeding = asyncio.create_task(page())
        await brain._click_quiet()
        feeding.cancel()
        return brain.clock.now() - began, brain.ring.newest().jpeg

    took, last = asyncio.run(go())
    assert least <= took < 2 and (last == picture(3).jpeg) == (shows_at is not None)


@pytest.mark.parametrize("changed,told_at", [(False, [ONLY_LOOKED_AT]), (True, [])])
def test_only_looking_at_what_it_was_asked_to_fix_is_told_once(monkeypatch, changed, told_at):
    brain, sent = bar_brain(monkeypatch, ["wait 10\n"] * 10 + ['say "x"\n'] * 2, ["Scanopy"] + ["Proxmox"] * 12)
    brain.cfg.max_turns, brain._has_changed = 13, lambda: changed
    asyncio.run(brain.run("podes corregir estos puntos"))
    assert [i for i, (text, _) in enumerate(sent) if ONLY_LOOKED in text] == told_at
