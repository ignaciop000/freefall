"""Whole-screen Drive from the Windows bar asks only before sensitive steps.

The gate reads from the client the name of what a line lands on, right before
it goes out: a folder or a plain Return runs, a Pay button asks. No model, no
TCP and no input: a gate with a session that answers from a table."""

import asyncio
from types import SimpleNamespace

import pytest

from freefall.commands import parse_line
from freefall.config import Config
from freefall.decide.local import LocalDecider
from freefall.safety.gate import TypedLine
from freefall.server.dispatch import WireGate
from brain_host import as_brain_host


@pytest.fixture(autouse=True)
def windows_brain(monkeypatch):
    as_brain_host(monkeypatch, "windows")


def button(name, **more):
    return {"role": "button", "title": name, **more}


def field(name=None, role="field"):
    return {"role": role, **({"title": name} if name else {})}


def outcome(line, els=(), app="notepad", task="abrí el Bloc de notas y escribí una lista", only=True, held=()):
    async def landing(at=None):
        assert (at is not None) == line.startswith(("click", "double", "drag"))
        return app, list(els)

    async def emit(*a, **k):
        pass

    s = SimpleNamespace(
        cfg=Config(), mode="drive", state={"held": list(held)}, held=set(), typed_line=TypedLine(), cmd_id="c_1"
    )
    s.platform, s.confirmations, s.only_sensitive, s.landing, s.emit = "windows", True, only, landing, emit
    asked = []

    async def run():
        gate = WireGate(s, LocalDecider())

        async def ask(cmd, verdict):
            asked.append(verdict.reason)
            return False

        gate.confirm = ask
        cmd = parse_line(line)
        return await gate.finalize(cmd, await gate.assess(cmd, None, f"Task: {task}"))

    v = asyncio.run(run())
    return "asks" if asked else v.action


@pytest.mark.parametrize(
    "line,els",
    [
        ("click 5 5", [button("Carpeta")]),
        ("click 5 5", [button("Aceptar")]),
        ("click 5 5", [button("Cancelar", dialog="Informe.docx ya existe. ¿Desea reemplazarlo?")]),
        ("double 5 5", [{"role": "listitem", "title": "Papelera de reciclaje"}]),
        ("click 5 5", [{"role": "menuitem", "title": "Formato"}]),
        ("click 5 5", [field("Mensaje")]),  # it only takes the focus
        ("click 5 5", []),
        ('type "leche y pan"', [field("Editor de texto", "document")]),
        ('type "leche y pan"', []),
        ('type "borrar la lista"', [field("Editor de texto", "document")]),
        ("press return", [field("Editor de texto", "document")]),
        ("press return", [field("Buscar")]),
        ("press space", [button("Reproducir")]),
        ("press backspace", [field("Editor de texto", "document")]),
        ("press ctrl+a", [field("Editor de texto", "document")]),
        ("press win", []),
        ('open "Notepad"', []),
    ],
)
def test_everyday_steps_run(line, els):
    assert outcome(line, els) == "allow"
    # Also in a task that names something sensitive, once the step has a name.
    if els or not line.startswith("click"):
        assert outcome(line, els, task="borrá el archivo viejo del escritorio") == "allow"


@pytest.mark.parametrize(
    "line,els",
    [
        ("click 5 5", [button("Pagar")]),
        ("click 5 5", [button("Eliminar")]),
        ("click 5 5", [button("Enviar")]),
        ("double 5 5", [button("Uninstall")]),
        ("click 5 5", [{"role": "text", "title": "ícono"}, button("Comprar ahora")]),  # the button around it
        ("click 5 5", [button("Aceptar", dialog="¿Eliminar el archivo Informe.docx?")]),
        ("click 5 5", [button("Desinstalar")]),
        ("click 5 5", [{"role": "menuitem", "title": "Vaciar Papelera de reciclaje"}]),
        ("click 5 5", [button("Sí", dialog="Informe.docx ya existe. ¿Desea reemplazarlo?")]),
        ("press return", [button("Eliminar")]),
        ("press space", [button("Send")]),
        ("press return", [field("Escribe un mensaje")]),
        ("press return", []),  # nobody can tell: it may send
        ('type "secreto"', [{"role": "password"}]),
        ('type "4111"', [field("Número de tarjeta")]),
        ("press delete", [{"role": "row", "title": "Informe.docx"}]),
        ("press alt+f4", []),
        ("press ctrl+s", [field("Editor de texto", "document")]),
        ("press ctrl+enter", [field("Cuerpo", "document")]),
    ],
)
def test_sensitive_steps_ask(line, els):
    assert outcome(line, els) == "asks"


def test_return_asks_in_chat_mail_and_consoles():
    for app in ("whatsapp", "outlook", "windowsterminal"):  # there, a line nobody typed
        assert outcome("press return", [field("Texto", "document")], app=app) == "asks", app


def test_a_click_nobody_can_name_asks_in_a_sensitive_task():
    assert outcome("click 5 5", [], task="pagá la factura de luz: pay the bill") == "asks"


def test_rules_that_deny_still_deny():
    line = r'type "rm -rf /"'
    assert outcome(line, [field("Texto")]) == outcome(line, [field("Texto")], only=False) == "deny"


def test_without_it_every_return_still_asks():
    assert outcome("press return", [field("Editor de texto", "document")], only=False) == "asks"


def test_words_meant_for_another_window_ask_in_a_console(monkeypatch):
    # The task said "open clarin.com" and the words went to the terminal in front.
    line = 'type "clarin.com"'
    monkeypatch.setattr("freefall.server.dispatch.CHANGES", "")  # held back once first: test_bar_console.py
    assert outcome(line, [field("Terminal", "document")], app="windowsterminal") == "asks"
    assert outcome(line, [field("Terminal input")], app="code") == "asks"
    assert outcome(line, [field("Address and search bar")], app="chrome") == "allow"


def test_only_the_whole_screen_windows_client_is_told_to_open_pages():
    from freefall.brain.prompt import system_prompt

    told = system_prompt(platform="windows", app_client=True, opens=True)
    assert 'open "https://example.com"' in told and "often a terminal" in told and "press ctrl+n first" in told
    assert "Press win to open Start" not in told
    assert "Press win to open Start" in system_prompt(platform="windows", app_client=True)
    assert system_prompt(platform="linux", opens=True) == system_prompt(platform="linux")
    assert system_prompt(platform="windows", opens=True, guide=True) == system_prompt(platform="windows", guide=True)


def test_a_document_of_the_users_is_neither_cleared_nor_written_in_unasked():
    doc = [field("Editor de texto", "document")]

    def run(*lines, filled=False):
        async def landing(at=None):
            return "notepad", doc

        s = SimpleNamespace(cfg=Config(), mode="drive", state={}, held=set(), typed_line=TypedLine())
        s.platform, s.confirmations, s.only_sensitive, s.landing = "windows", True, True, landing
        gate = WireGate(s, LocalDecider())
        gate.filled_document = filled

        async def go():
            return [(await gate.sensitive(c, await gate.assess(c, None, ""))).action for c in map(parse_line, lines)]

        return asyncio.run(go())

    assert run("press ctrl+a", "press backspace") == ["allow", "confirm"]
    assert run("press ctrl+a", "press right", "press backspace") == ["allow", "allow", "allow"]
    assert run('type "hola"', filled=True) == ["confirm"]
    assert run("press ctrl+n", 'type "hola"', filled=True) == ["allow", "allow"]


def test_done_does_not_count_while_the_text_was_refused():
    from freefall.server.dispatch import SessionBrain

    brain = SessionBrain.__new__(SessionBrain)
    brain._opened = None
    assert brain._app_check() is None
    brain.unwritten = True
    assert "refused" in brain._app_check()


def test_the_bars_tasks_get_more_turns_unless_the_user_set_a_limit():
    from freefall.server.session import BAR_MAX_SECONDS, BAR_MAX_TURNS, Session

    def limits(only=True, **cfg):
        return Session.limits(SimpleNamespace(cfg=Config(**cfg), mode="drive", only_sensitive=only))

    assert limits() == (BAR_MAX_TURNS, BAR_MAX_SECONDS)
    assert limits(max_turns=3, max_seconds=60.0) == (3, 60.0)
    assert limits(only=False) == (Config().turns_for("drive"), Config().max_seconds)


def steps(*rows, title="Scanopy", app="chrome"):
    """Each line of one task with what it lands on (a list per read of the
    client): what the gate says."""

    async def quiet(*a, **k):
        pass

    async def run():
        reads = []

        async def landing(at=None):
            return app, reads.pop(0) if len(reads) > 1 else reads[0]

        s = SimpleNamespace(cfg=Config(), mode="drive", state={}, held=set(), typed_line=TypedLine(), cmd_id="c")
        s.platform, s.confirmations, s.only_sensitive, s.landing, s.emit = "windows", True, True, landing, quiet
        s.ring = SimpleNamespace(newest=lambda: SimpleNamespace(meta={"front_title": title}))
        gate, out = WireGate(s, LocalDecider()), []
        for line, *found in rows:
            reads[:] = found
            cmd = parse_line(line)
            context = "Task: corregí estos puntos\nRecent: press return (ok); click 9 9 (delete, ok)"
            out.append((await gate.sensitive(cmd, await gate.assess(cmd, None, context))).action)
        return out

    return asyncio.run(run())


def test_looking_at_credentials_does_not_ask_but_changing_them_does(monkeypatch):
    # Real case, 2026-12-24 17:49: five questions, all only to look.
    monkeypatch.setattr("freefall.server.dispatch.LANDS_AGAIN_S", 0)
    dialog = {"dialog": "Edit credentials"}
    row = {"role": "cell", "title": "Edit Delete"}
    looks = [
        ("click 5 5", [button("Credentials")]),
        ("click 5 5", [row], [button("Edit"), row]),  # the page was still opening
        ("click 5 5", [], [button("Assignments", **dialog)]),
        ("click 5 5", [button("Credential", **dialog)]),
        ('type "epson"', [field("Filter credentials", "searchfield")]),
    ]
    assert steps(*looks) == ["allow"] * len(looks)
    for line, el in [
        ("click 5 5", button("Update", **dialog)),
        ("click 5 5", button("Show value", **dialog)),
        ("click 5 5", button("Copiar")),
        ("click 5 5", button("Delete")),
        ('type "otra"', field("Community String")),
        ("press return", field("Name")),
    ]:
        assert steps(looks[0], (line, [el])) == ["allow", "confirm"], el
    assert steps(looks[0], ("click 5 5", [])) == ["allow", "confirm"], "nobody can tell what it is"


@pytest.mark.parametrize(
    "el",
    [
        button("Sign in"),
        button("Change password"),
        button("Continue", dialog="Enter your password"),
        button("Credentials", dialog="Delete these credentials?"),
        button("Assignments", dialog="Sign in with your password"),
        {"role": "cell", "title": "Edit Delete"},
        button("Pay now"),
    ],
)
def test_what_is_more_than_looking_still_asks(monkeypatch, el):
    monkeypatch.setattr("freefall.server.dispatch.LANDS_AGAIN_S", 0)
    assert steps(("click 5 5", [el])) == ["confirm"]


def test_a_click_nobody_can_name_is_judged_by_the_request(monkeypatch):
    monkeypatch.setattr("freefall.server.dispatch.LANDS_AGAIN_S", 0)
    assert steps(("click 5 5", [])) == ["allow"], "not by the lines that ran before"
