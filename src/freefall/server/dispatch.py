"""Per-run bridge from the streaming planner to an acknowledging client."""

import asyncio
import base64
import math
import os
import re
import uuid
from contextlib import suppress
from io import BytesIO

from PIL import Image
from .. import draw
from ..act.quartz import DryRunBackend
from ..act.events import sync_held
from ..act.executor import Executor, ExecResult
from ..brain import circles, sent_images
from ..brain.loop import NO_ACKNOWLEDGEMENT, STOPPED_BEFORE_SEND, Brain
from ..clock import ActionTiming
from ..commands import (
    COORD_VERBS,
    ELEMENT_REF_VERBS,
    GUIDE_VERBS,
    MAX_ACT_LINES,
    MUTATING,
    Command,
    describe_command,
    quote,
    element_describe,
    element_dialog,
    element_name,
    element_names,
    parse_line,
)
from ..decide.local import BACKS_OUT, risky
from ..elements import _clean_text
from ..platforms import resolve_platform
from ..act.keys import normalize_key
from ..safety.gate import (
    MODIFIER_KEYS,
    BREAK_UNREAD,
    TAB_UNREAD,
    TEXT_INPUT_ROLES,
    TEXT_VERBS,
    SafetyGate,
    Verdict,
    _unside,
    always_ask_category,
    presses_focus,
    presses_return,
    search_or_address_field,
)
from ..tasks.routines import Recording
from ..brain.sent_images import command_lines
from .console import (
    BROWSERS,
    CHANGES,
    ConsoleLine,
    about,
    changes,
    log_hides,
    own_changes,
    removes_files,
    same_look,
    why_ask,
)


def target(cmd, frame):
    if cmd.verb in ELEMENT_REF_VERBS:
        el = cmd.args["element"]
        return dict(x=el["x"] + el["w"] // 2, y=el["y"] + el["h"] // 2, display=frame.meta.get("display", 0))
    if cmd.verb not in COORD_VERBS:
        return None
    a = cmd.args
    return dict(
        x=a.get("x", a.get("x1")),
        y=a.get("y", a.get("y1")),
        display=frame.meta.get("display", 0),
    )


CLIPBOARD_NOTICE = "I copied a picture to your clipboard. It replaced what you had copied before."

# Windows Drive types one character per SendInput call with a 15 ms pause
# (keys.rs TYPE_GAP_MS, public #939, #1129): 1,000 characters take about 15 s,
# inside the 30 s the brain waits for a command. A longer line is refused here
# before it gets a command id, and the model is told to split it.
WINDOWS_DRIVE_TYPE_CHARS = 1_000


def type_too_long(cmd: Command, mode: str, platform: str | None) -> str | None:
    """The refusal for a Windows Drive `type` line over
    WINDOWS_DRIVE_TYPE_CHARS characters, else None."""
    if cmd.verb != "type" or mode != "drive" or resolve_platform(platform) != "windows":
        return None
    n = len(cmd.args.get("text", ""))
    if n <= WINDOWS_DRIVE_TYPE_CHARS:
        return None
    return (
        f"type of {n} characters refused: Windows Drive types at most {WINDOWS_DRIVE_TYPE_CHARS} "
        f"characters in one type line. Nothing was typed. Split the text into type lines of at most "
        f"{WINDOWS_DRIVE_TYPE_CHARS} characters each."
    )


def crop_png(frame, a):
    """`copy X Y W H`: that region of `frame` as a base64 PNG with its size,
    clipped to the frame, or None when nothing of it is inside."""
    try:
        img = Image.open(BytesIO(frame.jpeg))
        box = (max(0, a["x"]), max(0, a["y"]), min(img.width, a["x"] + a["w"]), min(img.height, a["y"] + a["h"]))
        if box[2] - box[0] < 2 or box[3] - box[1] < 2:
            return None
        crop = img.crop(box).convert("RGB")
        buf = BytesIO()
        crop.save(buf, "PNG")
    except Exception:
        return None
    return dict(png=base64.b64encode(buf.getvalue()).decode("ascii"), width=crop.width, height=crop.height)


# Coordinate lines that post no input and read the turn's own frame (the
# brain crops inspect's zoom from it before the client runs the line): a
# screen that changed since cannot make them act on the wrong thing.
READS_ITS_FRAME = frozenset({"inspect"})


JPEG_NOISE = 12  # levels (0-255) a pixel differs between two pictures of the same thing


def stale(cmd, frame, latest, now):
    if cmd.verb in ELEMENT_REF_VERBS:
        return False  # the client re-reads the element itself before acting
    if cmd.verb in READS_ITS_FRAME:
        return False  # posts no input; its zoom comes from the turn's own frame (public #938)
    point = target(cmd, frame)
    if not point or latest is frame or now - frame.t <= 1.5:
        return False
    if (frame.width, frame.height, frame.meta.get("display")) != (
        latest.width,
        latest.height,
        latest.meta.get("display"),
    ):
        return True
    if frame.jpeg == latest.jpeg:
        return False
    x, y = point["x"], point["y"]
    u, v = cmd.args.get("x2", x), cmd.args.get("y2", y)
    box = (min(x, u) - 8, min(y, v) - 8, max(x, u) + 9, max(y, v) + 9)

    def pixels(f):
        with Image.open(BytesIO(f.jpeg)) as im:
            return im.convert("RGB").crop(box).tobytes()

    a, b = pixels(frame), pixels(latest)
    # A change elsewhere on the screen moves these by a level or two (JPEG).
    return len(a) != len(b) or any(abs(p - q) > JPEG_NOISE for p, q in zip(a, b))


def _reported_name(name: str) -> str:
    """A client's held-key name as the gate names it: mouse_left -> mouse,
    ctrl -> control, alt -> option, win -> cmd, rightctrl -> control. A name
    normalize_key does not know stays as sent, lowercased."""
    k = name.strip().lower()
    if k.startswith("mouse"):
        return "mouse"
    return _unside(normalize_key(k) or k)


# Whole-screen Drive that asks only before sensitive steps. Return sends, or
# runs a command, in these apps whatever has the focus (program names)...
CONSOLES = frozenset(
    "cmd powershell pwsh powershell_ise windowsterminal openconsole conhost wsl bash mintty putty alacritty "
    "wezterm-gui".split()
)
RETURN_ACTS_IN = CONSOLES | frozenset(
    "whatsapp whatsapp.root telegram slack discord teams ms-teams signal skype messenger zoom outlook olk hxoutlook "
    "thunderbird".split()
)
# ...and elsewhere in a field with a name like these (web chat, comments).
COMPOSES = re.compile(
    r"messag|mensaj|reply|respond|respuesta|comment|coment|\bchat|\bsend|\benvi|tweet|\bpost\b|publi", re.IGNORECASE
)
# Names that lose something and that the shared list (decide/local.py RISKY)
# does not have.
LOSES = re.compile(
    r"\b(desinstal|format(ea|e?ar\b)|vaciar|suprim|descart|restablec|sobrescrib)|\b(a|to) (la |the )?"
    r"(papelera|recycle bin|trash)\b|\bempty (the )?(recycle bin|trash)|\bdiscard|\bfactory reset|\boverwrite",
    re.IGNORECASE,
)
REPLACES = re.compile(r"reemplaz|\breplace", re.IGNORECASE)  # asked in a dialog; a menu item only opens one
CLICKS = frozenset({"click", "double", "drag"})
# A question of the bar's pauses the task, this long at most. After a yes that
# took longer than BAR_QUICK_S the user may have been elsewhere, so the planner
# looks at the screen again before the line runs.
BAR_WAITS_S = 1800
BAR_QUICK_S = 30
NOBODY = "nobody answered in 30 minutes"
UNKNOWN_FOCUS = "the focused element is unknown"
DANGEROUS = "dangerous shell text"
REFUSED = (
    "was not run: Freefall never runs text like that. Do it another way (no rm of a folder or a pattern, no sudo, no "
    "script from the web), or say what is left to do and why."
)
# Before the first line of a task that may change something in a console.
CHECK_FIRST = (
    "was not run yet: it may change something, so check it once. What does the documentation in your notes and pictures "
    "say about this change on this installation, above all where it says to leave it as it is? If it advises against it, "
    "do not do it, also when an earlier answer of yours proposed it: say why and end with done. Undoing what this app changed and broke is fine. Is it already as wanted? "
    "Then nothing is left to change. Does the line you edit exist as you wrote it (one that starts with # is a comment)? "
    "Never make up a value: use only one the documentation lists. If all of it holds, send the command again; after it, check the new value itself, not only that the service is active."
)
REJECTED = (
    "was not run: the user looked at it and said no. Do not send it again, nor the same thing in other words. If "
    "something of it is typed already, clear it. Go on with what is left of the task without it. If nothing can be done "
    "without it, tell the user with say what is left to do and end with done."
)
LOOK_AGAIN = (
    "was not run yet: the user said yes, but the screen may have changed while they decided. Look at the screenshot. If "
    "another window is in front, go back to the one it was for. If it still makes sense, send exactly the same line: "
    "it runs without asking again."
)
# Once, when a task that changed something, or that is about something an
# earlier one changed, wants to finish.
BEFORE_DONE = (
    "You want to finish. Check this once first.\n{}"
    "- Where did the error show? Read the log of the very part that reported it (the daemon or agent that could not "
    "connect, not only the server you restarted) and only what came after the last change: journalctl -u NAME --since "
    "-2min --no-pager -n 15. A service that is active, or a log of another one without errors, proves nothing.\n"
    "- If the error is still there the task is not done: go on. If you saw that it is gone, or no console is within "
    "reach, or the task had nothing to do with this, send your last reply again, with what is left to do.\n"
    '- If the user said that a page or a domain does not open, open it now (open "https://...") and see it load: a '
    "service that is active is no proof. If a later upgrade can undo your fix (you replaced a file that a package owns), "
    "say so in your answer, and how to keep it.\n"
    "- Compare what the user showed you with how it is now: say which problems are gone, which stay and which are new. "
    "Say for each thing the user asked about whether it is fixed, better left and why, or what is missing; one you can "
    "still fix from here (an upgrade too) is not finished: do it now. "
    "If a fix brought another problem back, do not undo it again: tell the user both ways, what each costs, and which "
    "one is in place now."
)
# The user's words for something that is seen in a browser.
PAGES = re.compile(r"\b(domini|domain|p[aá]gina|page|sitio|site|web\b|url|https?:|certificad)", re.IGNORECASE)
OPEN_IT = (
    "Not done yet: the user said that a page or a domain does not work, and you have not opened one since your fix. "
    'Write open "https://NAME" now, with a name from the service\'s settings, your notes or a tab. A tab that was open '
    "before still shows what it loaded then, so going to it proves nothing. If the page loads, finish. If it does not, go "
    "on. Your last answer must say three things: what was wrong and what you did, which page you saw load, and, if you "
    "replaced a file that a package owns, that the next upgrade of the package can undo it and how to avoid that."
)
# A file of a package put in place by hand, and an answer that says what that means.
OWNED = re.compile(
    r"\b(install|cp|mv|ln)\b[^;|&]*\s/(usr/(s?bin|lib|share)|s?bin|lib)/(?!local)\S+\s*($|[;|&])", re.MULTILINE
)
SAYS_UPGRADE = re.compile(r"actualizaci|actualic|actualiz[aeo]|pr[oó]xima|upgrad|\bapt\b|next update", re.IGNORECASE)
CAN_BE_UNDONE = (
    "One thing is missing in your answer: you replaced a file that a package may own, so the next upgrade of that package "
    "can bring the old problem back. Send the same answer again in the user's language with one more sentence that says so "
    "and how to avoid it (on Debian apt-mark hold PACKAGE, which also holds back its security fixes). Run nothing more."
)
# Consoles `open` starts, always as a new window with an empty prompt.
OPENS_CONSOLE = re.compile(
    r"(windows )?powershell( \(x86\))?|pwsh|cmd|command prompt|s[ií]mbolo del sistema|(windows )?terminal",
    re.IGNORECASE,
)
STILL_THERE = (
    "- These changes of yours are still in place:\n{}\n  Undo now each one that has to do with what the user reported, "
    "all of them. If the user only asked why, name them as the likely cause. Leave the ones the user wants.\n"
)
REPEATED = (
    "was not run: you ran the same command twice and changed nothing since, so it shows the same again. If its output is "
    "longer than the console, scroll up over it (scroll X Y 0 -400) and read it, or run only the part you need: no log "
    "in the same line, and | cut -c1-200 for long lines. If a log says nothing about the error, read the log of the part "
    "that reported it: often another service (the daemon or agent, not the server)."
)
ONE_LOOK = (
    "was not run: the log at its end pushes what comes before it off the screen. Run the first part alone, note what it "
    "shows, and the log in a line of its own."
)
CANCELS = (
    "was not run: it would cancel the command you started, which may still be working. A download, a build or an "
    "upgrade can show nothing for minutes. If the last line is not a prompt (root@NAME), wait for it (wait 10000). "
    "Only if the console shows an error, a question or a pager, or it stood still for more than 10 minutes, send ctrl+c again."
)
LOOK_FIRST = (
    "was not run: the screen is another one since your click. Look at the screenshot first: the prompt in the console "
    "(root@NAME) says which machine it is. Type only if it is the one this command is for."
)
CHANGED_THERE = (
    "was not run: that place on the screen changed after your screenshot. Often your last click worked and the page only "
    "showed it now. Look at the new screenshot: if it already shows what you wanted, go on from there and do not click again."
)
# Looking at a list of credentials changes nothing: the name of a section or a
# tab, whole. What is done there (save, show, copy, type) asks.
SECTION = re.compile(
    r"(api |access |saved |guardad\w+ )?(credentials?|credencial(es)?|passwords?|contraseñas?|passkeys?|"
    r"api keys?|claves?( de api)?|secrets?|secretos?|tokens?)( guardad\w+)?( ?\(?\d+\)?)?",
    re.IGNORECASE,
)
SECTION_ROLES = frozenset({"button", "link", "tab", "menuitem", "listitem", "text"})
KEEPS = re.compile(
    r"\b(save|update|apply|submit|create|add|ok|accept|confirm|reveal|show|view|copy|download|export|generate|rotate|"
    r"regenerate|renew|enable|disable|guardar|actualizar|aplicar|crear|agregar|añadir|aceptar|confirmar|revelar|mostrar|"
    r"ver|copiar|descargar|exportar|generar|renovar|activar|desactivar)\b",
    re.IGNORECASE,
)
# In a window about credentials: these send, or take what was typed.
GOES_ON = re.compile(r"\b(continue|next|yes|done|finish|siguiente|continuar|s[ií]|listo|finalizar)\b", re.IGNORECASE)
SIGNS_IN = re.compile(r"\b(sign|log)[ -]?(in|on|up)\b|\blogin\b|inici\w+ sesi|registr|acceder|ingres", re.IGNORECASE)
REMOVES = re.compile(r"\b(delete|remove|revoke|elimin|borr|quitar|revoc)", re.IGNORECASE)
LANDS_AGAIN_S = 0.4
MAX_TOLD = 3  # refused console lines a task goes on after


def front_window(frame) -> str:
    """The title of the window in front, without the counters in it."""
    return re.sub(r"[\d()]+", "", (frame.meta.get("front_title") or "") if frame is not None else "").strip()


class WireGate(SafetyGate):
    def __init__(self, session, decider):
        self.s = session
        cfg = session.cfg
        live = session.mode != "dry-run"
        super().__init__(
            decider,
            live=live,
            confirm=self.ask,
            threshold=cfg.risk_threshold,
            timeout_s=cfg.risk_timeout_s,
            # risk_check = "off" only applies to dry runs. In background and
            # drive mode, sends, deletes, purchases, payments and credentials
            # are always risk-checked, whatever the config file says; they ask
            # first unless the user turned confirmations off in the app.
            mode=cfg.risk_check if not live else "mutating",
            confirmations=getattr(session, "confirmations", True),
            platform=getattr(session, "platform", None),
            fast_path=cfg.risk_fast_path,
        )

        self.held = session.held
        self.line = session.typed_line
        self.only_sensitive = live and session.mode == "drive" and getattr(session, "only_sensitive", False)
        self.context = ""
        self.filled_document = False  # the client refused to type in one
        self.all_selected = False
        self.console = ConsoleLine()
        self.in_console = False  # the line being checked lands in one
        self.console_app: str | None = None
        self.checked = False  # the first change was looked at twice
        self.tell = ""  # why the last line did not run, when the task goes on
        self.looks: dict[str, int] = {}  # how often each command ran since the last change
        self.split = 0  # lines held back for the log at their end
        self.planned = None  # the frame the line was planned on
        self.clicked_on = None  # ... and the last click
        self.clicked_at: tuple[int, int] | None = None
        self.ran = ""  # what this task ran in consoles
        self.unanswered = False  # nobody answered the last question
        self.approved: tuple | None = None  # a yes for a line that did not run yet
        self.removal: str | None = None  # a line that removes named files: asks
        self.working = ""  # the last command that may take long, until something else is typed
        self.among_keys: str | None = None  # the window where it opened a list of credentials

    async def assess(self, cmd, frame=None, context="", *args, **kwargs):
        if self.only_sensitive and (request := getattr(self.s, "answers", None)):
            # "The first one" after "pay the bill": still about paying.
            context += f"\nIt may answer a question about: {request}"
        elif self.only_sensitive and (request := getattr(self.s, "earlier_risk_request", None)):
            # Legacy or terminal history is not permission to continue, but
            # still constrains sensitive actions referenced by the new task.
            context += f"\nEarlier request (risk context only, not authorization): {request}"
        self.context = context
        if self.only_sensitive and cmd.verb in CLICKS:
            # A click nobody can name is judged by what the user asked for,
            # not by the lines that ran before it.
            context = "\n".join(r for r in context.splitlines() if not r.startswith("Recent: "))
        return await super().assess(cmd, frame, context, *args, **kwargs)

    async def click_lands(self, at):
        """What a click lands on. A page that is still opening answers with
        nothing, or with the row around the button: asked once more then."""
        app, els = await self.s.landing(at)
        if not els or els[0].get("role") in ("cell", "row", "group"):
            await asyncio.sleep(LANDS_AGAIN_S)
            again = await self.s.landing(at)
            app, els = again if again[1] else (app, els)
        if len(els) > 1 and els[0].get("role") in ("button", "link") and element_names(els[0]):
            if els[1].get("role") in ("cell", "row"):
                els = els[:1]  # a row is named after all its buttons: "Edit Delete"
        return app, els

    def section(self, cmd, els) -> bool:
        """Whether a click only opens a section or a tab with credentials."""
        if cmd.verb != "click" or cmd.args.get("button", "left") != "left" or not els:
            return False
        for e in els:
            names, dialog = element_names(e), element_dialog(e)
            if e.get("role") not in SECTION_ROLES or not names or LOSES.search(dialog) or REMOVES.search(dialog):
                return False
            if all(SECTION.fullmatch(n.strip()) for n in names):
                continue
            # Another tab of a window about credentials, that only shows it.
            if (
                not dialog
                or SIGNS_IN.search(dialog)
                or any(r.search(n) for n in names for r in (KEEPS, GOES_ON, SIGNS_IN, REMOVES, LOSES))
                or any(risky(n) or always_ask_category(n) for n in names)
                or always_ask_category(dialog) != "credentials"
            ):
                return False
        return True

    def among(self, cmd, els, typing) -> str:
        """Why a step asks in the window where a list of credentials was
        opened, or "": it may save, show or write one."""
        if self.among_keys is None or self.among_keys != front_window(self.s.ring.newest()):
            return ""
        if typing:
            search = els and (search_or_address_field(els[0]) or els[0].get("role") == "searchfield")
            return "" if search else "it writes among credentials"
        if cmd.verb in CLICKS and not els:
            return "nobody can tell what this is, among credentials"
        if cmd.verb in CLICKS and not (els and els[0].get("role") in TEXT_INPUT_ROLES) or presses_focus(cmd):
            for e in els:
                if any(KEEPS.search(n) for n in element_names(e)):
                    return f"{element_describe(e)}, among credentials"
        return ""

    def text_rules(self, text):
        v = super().text_rules(text)
        if v is not None and v.reason == DANGEROUS and self.removal is not None and text == self.removal:
            return None  # looked at in `sensitive`, and the user was asked
        return v

    @staticmethod
    def is_console(app, els):
        """The user's terminal, or one inside an editor or a page."""
        names = element_names(els[0] if els else {})
        return app in CONSOLES or any(re.search(r"\bterminal\b", n, re.IGNORECASE) for n in names)

    async def denied(self, cmd, v):
        """A denied text in a console: None when it only removes files it
        names, in a page's console (the Windows rules refuse any `rm`), which
        asks like any change. Else it stays denied, and the task goes on."""
        if cmd.verb not in TEXT_VERBS or v.reason != DANGEROUS:
            return v
        app, els = await self.s.landing()
        if not self.is_console(app, els):
            return v
        line = (self.console.text or "") + cmd.args["text"]
        rest = removes_files(line) if app in BROWSERS and self.console.text is not None else None
        if rest is not None and super().text_rules(rest) is None:
            self.removal = line
            return None
        sent_images.keep_console(line, "refused: ")
        self.tell = REFUSED
        return v

    async def sensitive(self, cmd, v):
        """The verdict on the name of what the line lands on, read from the
        client now, in command order. `assess` ran earlier and had no names,
        so it asked before every Return and every text with a space, and
        could not tell a Pay button from a folder. Not knowing is a reason to
        ask only for Return, and for a click in a task that is itself about
        something sensitive."""
        self.in_console, self.tell = False, ""
        a, text = cmd.args, cmd.verb in TEXT_VERBS
        # Forced only for the Tabs or line breaks in the text, which in a
        # console are part of the command.
        keys_in = v.force and text and (BREAK_UNREAD in v.reason or v.reason.startswith(("risk ", UNKNOWN_FOCUS)))
        if v.action == "deny":
            if (v := await self.denied(cmd, v)) is not None:
                return v
            v = Verdict("confirm", "removes files")
        if v.force and TAB_UNREAD not in v.reason and not keys_in:
            return v
        rule = self.rule_check(cmd)
        if rule is not None and rule.action == "deny":
            if (rule := await self.denied(cmd, rule)) is not None:
                return rule
        app, els = None, []
        if cmd.verb in CLICKS:
            app, els = await self.click_lands((a.get("x2", a.get("x")), a.get("y2", a.get("y"))))
        elif text or cmd.verb in ("press", "hold") and a.get("key") != "mouse":
            app, els = await self.s.landing()
        elif cmd.verb != "open":
            return rule or v  # the mouse button held or let go: as assessed
        opens = self.section(cmd, els)
        if not opens and (why := self.always_ask(cmd, "", els, self.context, els)):
            return Verdict("confirm", f"always asks: {why}", force=True)
        if rule is not None:
            return rule
        if opens:
            self.among_keys = front_window(self.s.ring.newest())
            return Verdict("allow", "opens a section")
        typing = (text or presses_return(cmd)) and not self.is_console(app, els)
        if why := self.among(cmd, els, typing):
            return Verdict("confirm", why)
        keys = self.keys_down(cmd)
        all_selected, self.all_selected = self.all_selected, keys == {"control", "a"}
        if keys == {"control", "n"}:
            self.filled_document = False
        if {"control", "s"} <= keys:
            return Verdict("confirm", "saves over the open file")
        if all_selected and keys & {"delete", "forwarddelete"} or keys == {"control", "x"}:
            return Verdict("confirm", "deletes what is selected")
        if self.filled_document and (text or presses_return(cmd)):
            return Verdict("confirm", "it writes in a document that already has text")
        field = bool(els) and els[0].get("role") in TEXT_INPUT_ROLES
        returns = presses_return(cmd)
        presses = cmd.verb in CLICKS or presses_focus(cmd)
        if presses and not field and (why := self.floor(cmd, "", els)):
            return Verdict("confirm", why)
        if presses and not field:
            for e in els:
                dialog = "" if BACKS_OUT.match(element_name(e)) else element_dialog(e)
                if any(LOSES.search(n) for n in element_names(e)) or LOSES.search(dialog) or REPLACES.search(dialog):
                    return Verdict("confirm", element_describe(e))
        # Words meant for another window end up as commands there.
        if self.is_console(app, els) and cmd.verb not in CLICKS:
            # What a command does decides, once for the text and its Return.
            self.in_console, self.console_app = True, app
            if text:
                if await self.moved_on():
                    self.tell = LOOK_FIRST
                    return Verdict("deny", "the screen changed after a click")
                look = same_look((self.console.text or "") + a["text"])
                if self.looks.get(look) == 2:
                    self.looks[look] += 1  # said once
                    self.tell = REPEATED
                    sent_images.keep_console((self.console.text or "") + a["text"], "repeated: ")
                    return Verdict("deny", "the same command again")
                whole = (self.console.text or "") + a["text"]
                if self.split < MAX_TOLD and log_hides(whole):
                    self.split += 1
                    self.tell = ONE_LOOK
                    sent_images.keep_console(whole, "split: ")
                    return Verdict("deny", "a log hides the rest")
                if cmd.verb == "type" and (typed := self.console.as_typed(a["text"], app)) != a["text"]:
                    a["text"], cmd.raw = typed, f"type {quote(typed)}"  # the client types `raw`
                why = self.console.ask_type(a["text"], app)
                if why == CHANGES and not self.checked and changes((self.console.text or "") + a["text"]):
                    self.checked, self.tell = True, CHECK_FIRST
                    sent_images.keep_console((self.console.text or "") + a["text"], "checked first: ")
                    return Verdict("deny", "checked before the first change")
            elif returns:
                why = self.console.ask_return(app)
            else:
                if keys == {"control", "c"} and self.working:
                    sent_images.keep_console(self.working, "still running: ")
                    self.working, self.tell = "", CANCELS  # said once
                    return Verdict("deny", "it would cancel a command")
                why = self.console.ask_key(keys)
            return Verdict("confirm", f"in a console: {why}") if why else Verdict("allow", "it reads or restarts")
        if keys_in:
            return v
        if returns:
            if app in RETURN_ACTS_IN:
                return Verdict("confirm", f"Return in {app or 'a console'} sends or runs what is typed")
            if not els:
                return Verdict("confirm", "the focused element is unknown")
            if field and not search_or_address_field(els[0]) and COMPOSES.search(" ".join(element_names(els[0]))):
                return Verdict("confirm", f"the focused element is {element_describe(els[0])}, where Return may send")
        if cmd.verb in CLICKS and not els:
            return v
        if not field and self.keys_down(cmd) & {"delete", "forwarddelete"}:
            return Verdict("confirm", "deletes what is selected")
        return Verdict("allow", "names nothing sensitive")

    async def moved_on(self) -> bool:
        """Whether a click of this very turn led to another screen: what is
        typed now was meant for one the planner has not seen."""
        if self.planned is None or self.clicked_on is not self.planned:
            return False
        if not await self.s.ring.wait_for(lambda f: f.t > self.clicked_t, 1.5):
            return False
        now = self.s.ring.newest()
        if self.clicked_at and circles.same_around(self.planned, now, *self.clicked_at):
            return False  # it clicked into the console; something else on the screen moved
        return not circles.alike(circles.thumb(self.planned), circles.thumb(now))

    def reported_held(self) -> set[str]:
        """Keys the client says are down (client.state `held`), named as the
        gate names them (mouse_left is the mouse). The Windows and Linux
        clients send ctrl, alt and win, the gate's rules say control, option
        and cmd, so each name goes through normalize_key and loses its side
        (rightctrl is control). A report the gate cannot read counts as every
        modifier held."""
        names = self.s.state.get("held") or []
        if not isinstance(names, list) or not all(isinstance(k, str) for k in names):
            return set(MODIFIER_KEYS)
        return {_reported_name(k) for k in names}

    # The gate's own held set holds only keys it approved; the client
    # reports what is really down. After a desync (a reconnect with cmd
    # still down, the set cleared on Paused or Listening) either can miss a
    # key, so a key either one holds counts: `press delete` under a reported
    # cmd asks like `press cmd+delete`.
    def held_keys(self, held=()):
        return super().held_keys(set(held) | self.reported_held())

    def mouse_held(self, held=()):
        return super().mouse_held(set(held) | self.reported_held())

    asked_cmd = None  # the last command the user was asked about

    async def ask(self, cmd, verdict):
        s = self.s
        self.asked_cmd = s.cmd_id
        key = uuid.uuid4().hex
        await s.label("Waiting for you")
        # A floor on the target names what the line lands on: `press space
        # (button "Delete selected")`, `press #2 (button "OK" in dialog ...)`.
        target = (
            verdict.reason.removeprefix("target is ")
            if verdict.reason.startswith("target is ")
            else (verdict.reason if verdict.reason.startswith("the focused element") else "")
        )
        what = f"{cmd.raw} ({target})" if target else describe_command(cmd)
        # Credentials, a signature, a payment or a second send: say which, it
        # asks even with confirmations off.
        if (verdict.force or self.only_sensitive) and verdict.reason.removeprefix("target is ") != target:
            what += f" ({verdict.reason})"
        summary = what + (" (held: " + ", ".join(sorted(self.held)) + ")" if self.held else "")
        if not self.only_sensitive:
            approved = await s.request(
                key, "confirm.request", 60, confirm_id=key, cmd_id=s.cmd_id, summary=summary, countdown_s=60
            )
            await s.label("Working")
            return approved is True
        before = s.ring.newest()
        if cmd.verb in CLICKS and self.planned is not None and stale(cmd, self.planned, before, s.clock.now()):
            await s.label("Working")
            self.tell = CHANGED_THERE  # it would not run after a yes either
            return False
        this = (summary, self.console.text or "", front_window(before))
        known, self.approved = self.approved == this, None
        if known:
            await s.label("Working")
            return True
        if self.in_console:
            typed = cmd.args["text"] if cmd.verb in TEXT_VERBS else ""
            if line := (self.console.text or "") + typed:
                sent_images.keep_console(line, "asked: ")
        # The task's limits stand still meanwhile: moved now, as they would
        # end it during the wait, and set right after it.
        clock = asyncio.get_running_loop().time
        began = clock()
        s.waited_for_user(BAR_WAITS_S)
        try:
            # The client waits a little longer, so that silence is not a no.
            approved = await s.request(
                key,
                "confirm.request",
                BAR_WAITS_S,
                confirm_id=key,
                cmd_id=s.cmd_id,
                summary=summary,
                countdown_s=BAR_WAITS_S + 5,
            )
        finally:
            waited = clock() - began
            s.waited_for_user(waited - BAR_WAITS_S)
        await s.label("Working")
        if approved is not True:
            self.unanswered = approved is None
            self.tell = "" if self.unanswered else REJECTED
            return False
        # The client sends no screen while it asks: the next one is from after.
        now = await s.ring.wait_for(lambda f: f.seq > s.answered_seq and f.meta.get("meta_received"), 5)
        moved = now is None or (this[2] and front_window(now) != this[2])  # no title: as before
        if waited > BAR_QUICK_S or moved:
            self.approved, self.tell = this, LOOK_AGAIN
            return False
        return True

    async def finalize(self, cmd, v):
        if self.only_sensitive:
            v = await self.sensitive(cmd, v)
        v = self.ordered_verdict(cmd, v)
        s = self.s
        await s.emit(
            "computer.safety.finished",
            cmd_id=s.cmd_id,
            outcome="confirm" if self.tell == CHECK_FIRST else "block" if v.action == "deny" else v.action,
            risk=v.risk,
            reason=v.reason,
        )
        v = await super().finalize(cmd, v)
        if self.only_sensitive and v.action != "deny":
            self.follow_console(cmd, v.confirmed)
        return v

    def follow_console(self, cmd, confirmed):
        """Keep what this task has on the command line, after a line that runs."""
        if cmd.verb in CLICKS or cmd.verb == "open":
            if self.planned is not None:
                self.clicked_on, self.clicked_t = self.planned, self.s.clock.now()
                self.clicked_at = (cmd.args["x"], cmd.args["y"]) if {"x", "y"} <= cmd.args.keys() else None
            self.console.elsewhere(pastes=cmd.args.get("button", "left") != "left")
        if not self.in_console:
            return
        ran = ""
        if cmd.verb in TEXT_VERBS:
            ran = self.console.typed(cmd.args["text"], confirmed, self.console_app)
        elif presses_return(cmd):
            ran = self.console.returned()
        elif cmd.verb in ("press", "hold"):
            self.console.key(self.keys_down(cmd))
        if ran:
            self.ran += ran + "\n"
            self.working = ran if why_ask(ran, self.console_app) else ""
            if changes(ran):
                self.looks.clear()
            elif look := same_look(ran):
                self.looks[look] = self.looks.get(look, 0) + 1
            sent_images.keep_console(ran)


class DryRunOnly(ValueError):
    """A scripted (fake:) planner asked to act outside dry-run."""

    MESSAGE = (
        "The Demo model is scripted and runs in dry-run only. "
        "Switch to Dry-run, or pick a real model for Background or Drive."
    )

    def __init__(self, message: str = MESSAGE):
        super().__init__(message)


# How the apps name each keyed vendor (Settings > Models).
VENDOR_NAMES = {
    "openrouter": "OpenRouter",
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "gemini": "Gemini",
    "deepseek": "DeepSeek",
    "vercel": "Vercel AI Gateway",
    "typesafe": "Typesafe",
}


class MissingKey(ValueError):
    """The chosen model needs an API key that is not set (code `missing_key`).

    The message leads with "No key for <provider>." so it survives the Mac
    overlay's 40 characters."""

    def __init__(self, vendor: str, env: str, platform: str | None = None):
        """`platform`: the client's, from session.create (the Mac app sends none)."""
        self.vendor, self.env = vendor, env
        name = VENDOR_NAMES.get(vendor, vendor)
        if os.environ.get("FREEFALL_APP_KEYS") is not None:
            # Freefall.app started this brain (cli.APP_KEYS_ENV) and strips
            # inherited keys from it: a variable would never reach it.
            super().__init__(f"No key for {name}. Paste it in Settings > Models.")
        elif platform == "windows":
            # The Windows client has no settings screen. The brain keeps the
            # user's environment, and setx keeps the key for every later start.
            super().__init__(f"No key for {name}. Run setx {env} <your key> in a terminal, then start Freefall again.")
        elif platform == "linux":
            super().__init__(f"No key for {name}. Run export {env}=<your key>, then start Freefall from that terminal.")
        else:
            super().__init__(f"No key for {name}. Add it in Settings > Models, or export {env}=<your key>.")


SCRIPTED_VENDORS = {"fake"}


def scripted(spec: str | None) -> bool:
    """True for providers that replay a fixed script instead of looking at the screen."""
    return (spec or "").partition(":")[0].strip().lower() in SCRIPTED_VENDORS


class WireSink(Executor):
    def __init__(self, session, scripted=False):
        super().__init__(DryRunBackend(), session.clock)
        self.s = session
        # Set when a scripted planner drives this sink: its lines never leave dry-run.
        self.scripted = scripted
        self.clipboard_said = False
        # The brain's stop check (SessionBrain sets it): asked again after the
        # last await before a line is posted.
        self.stopping = lambda: False
        self.releasing = lambda: False
        # Words of a streaming say line are on the client's card, and its
        # complete `say` has not been sent yet (SayStream).
        self.say_open = False
        self._sending: set[asyncio.Task] = set()

    async def partial(self, text: str) -> None:
        """SayStream: the words of a say line the model is still writing."""
        self.say_open = True
        with suppress(Exception):  # never fails the turn: the line still comes whole
            await self.s.emit("say.partial", text=text)

    def withdraw(self) -> None:
        """SayStream: the streamed words' line will not run; the client takes them back.
        Sync, so a stopped or cancelled turn can call it on its way out."""
        if self.say_open:
            self.say_open = False
            task = asyncio.ensure_future(self._withdrawn())
            self._sending.add(task)
            task.add_done_callback(self._sending.discard)

    async def _withdrawn(self) -> None:
        with suppress(Exception):  # a closed connection has no card left to clear
            await self.s.emit("say.partial", text="", withdrawn=True)

    async def execute(self, cmd, frame):
        s = self.s
        if self.scripted and not s.scripted_ok(s.mode):
            return ExecResult(cmd, error="dry_run_only")
        if s.mode == "guide" and cmd.verb not in GUIDE_VERBS:
            # The brain refuses these first; this holds even if a caller skips it.
            return ExecResult(cmd, error="guide_mode: Guide never acts")
        if cmd.verb == "say":
            self.say_open = False  # the complete line replaces the streamed words
            await s.emit("say", text=cmd.args["text"])
        if cmd.verb == "task":
            await s.publish_tasks()
        if s.local:
            s.sent_cmd_id = s.cmd_id  # runs here, in the brain: not withdrawn
            res = await super().execute(cmd, frame)
            if cmd.verb == "scroll" and res.error is None:
                s.last_scroll = (s.clock.now(), cmd.args["dx"], cmd.args["dy"])
            return res
        s.validate_mode(s.mode)
        if stale(cmd, frame, s.ring.newest(), s.clock.now()):
            return ExecResult(cmd, error="stale_target")
        if cmd.verb == "inspect":
            await s.emit("ink.draw", shape="rect", params=cmd.args, color="#4285ff", ttl_ms=1200)
        item = dict(
            cmd_id=s.cmd_id,
            line=cmd.raw,
            seq=frame.seq,
            frame_seq=frame.seq,
            mode=s.mode,
        )
        if point := target(cmd, frame):
            item["target"] = point
        if cmd.verb == "copy":
            # The picture is cut from the frame the model looked at, so it is
            # exactly what it asked for and nothing the client did not send.
            image = crop_png(frame, cmd.args)
            if image is None:
                return ExecResult(cmd, error="bad_command: nothing to copy in that region")
            item["image"] = image
        if cmd.verb in ELEMENT_REF_VERBS:
            if cmd.args.get("table") is None:
                return ExecResult(cmd, error="no element table")
            # The client resolves #N in this table and re-reads the element.
            item["element"] = dict(table=cmd.args["table"], n=cmd.args["el"])
            if cmd.args.get("ax_only"):
                # The line took the gate's fast path: no click or keys at the
                # element's centre if AX focus fails (ax_focus_failed).
                item["ax_only"] = True
        if cmd.args.get("confirmed"):
            # The user said yes to this line: the client types into a
            # password field only then.
            item["confirmed"] = True
        decided = s.clock.now()
        await s.label("Working")
        if self.stopping():
            # A stop or interrupt landed while the label went out: post nothing.
            return ExecResult(cmd, error=STOPPED_BEFORE_SEND)
        if cmd.verb != "release" and not self.releasing() and s.frame_hold(frame) is not None:
            # A hold can arrive during the gate, confirmation or label. Even
            # after recovery this line still belongs to its pre-hold frame.
            return ExecResult(cmd, error=s.held_message())
        s.sent_cmd_id = s.cmd_id
        reply = await s.request(s.cmd_id, "computer.commands", 30, cmds=[item])
        if (
            not isinstance(reply, dict)
            or (reply.get("ok") is not True and reply.get("ok") is not False)
            or (reply.get("error") is not None and not isinstance(reply["error"], str))
            or (reply["ok"] is True and reply.get("error"))
        ):
            # Sent, but missing or contradictory acknowledgement: it may
            # have run. An invalid result must never trigger AX fallback or
            # be recorded as a success. Check the screen before retrying.
            return ExecResult(cmd, error=NO_ACKNOWLEDGEMENT)
        if reply["ok"] is False:
            return ExecResult(cmd, error=reply.get("error") or "refused by the app")
        client_t = finite_clock(reply.get("at"))
        if cmd.verb in MUTATING:
            acked = s.clock.now()
            s.acted.append((acked, cmd.verb, cmd.raw))
            s.action_times.append(
                dict(
                    line=cmd.raw,
                    frame_t=frame.t,
                    decided_t=decided,
                    posted_t=client_to_session(client_t, s.ring.newest()),
                    acked_t=acked,
                )
            )
        if cmd.verb == "copy" and s.mode != "dry-run" and not self.clipboard_said:
            # The picture replaced whatever the user had copied: say so, once per task.
            self.clipboard_said = True
            await s.emit("say", text=CLIPBOARD_NOTICE)
        if cmd.verb == "scroll":  # "again" / "a little more" repeat it (instant.py)
            s.last_scroll = (s.clock.now(), cmd.args["dx"], cmd.args["dy"])
        result = ExecResult(cmd, posted_t=s.clock.now(), posted_client_t=client_t)
        observed = reply.get("observed")
        if cmd.verb == "open" and isinstance(observed, dict) and observed.get("open") in OPEN_KINDS:
            result.opened_kind = observed["open"]
        if cmd.verb == "open" and s.mode == "drive" and isinstance(observed, dict):
            display = observed.get("opened_app")
            if isinstance(display, str) and display.isprintable() and len(display) <= 256:
                result.opened_app = display
        return result


# Client refusals the planner can work around. Nothing was posted for any of
# them, so another turn is safe. A safety denial, a failed post or anything
# unknown still stops the task, and so does every refusal in Drive mode, where
# the real pointer and keyboard are in play.
# What a client's `observed.open` may say an `open` opened (docs/PROTOCOL.md).
OPEN_KINDS = frozenset({"app", "folder", "url", "draft"})

RECOVERY_HINTS = {
    "no_target_app": 'no app is receiving input yet. Write open "App name" for the app you need, or click '
    "inside one of its windows first; system-wide shortcuts such as Spotlight do not work here.",
    "open_not_found": "no app or folder has that name on this computer. Use the exact app name (a web page needs "
    "its whole address: https://...), or do the job in an app that is already open.",
    "open_ambiguous": "more than one app has that name. Use the full name as the Start menu shows it, or click it.",
    "open_blocked": "Freefall opens no script hosts, other shells or the registry editor. For a command on this computer "
    'open "Windows PowerShell"; for one on a server use its console in the browser. Or do the task in another app.',
    "open_timeout": "it did not come to the front in time, and may still be opening. Look at the screenshot: if its "
    "window is there, click it; otherwise wait 2000.",
    "off_target_app": "this session is limited to one app, so another app or a folder cannot be opened. Do the "
    "task inside the shared app, or tell the user with say what you need them to share.",
    "element_disabled": "that element is disabled right now. Look at the screenshot for what must happen first.",
    "off_target_element": "that element is not in the app you are working in. Use the elements listed this turn.",
    "background_focus": "focusing that element would bring its app to the front, which Background mode never "
    "does. Click it by its position, or type into it with type #N; for a password field, click it, then type "
    '(type "text", not type #N); if it really needs focus, say so with say and ask the user to switch to Drive '
    "mode.",
    "filled_document": "the document in front already has text that is the user's. Nothing was typed. Press ctrl+n for a "
    "new one and look at the screenshot before typing. Only if the task is to change this very document, type again: "
    "the user is asked first.",
    "hidden_window": "a window that is not in the screenshot (the Freefall bar or a password manager) covers that "
    "spot or has the keyboard, and did not move away. Nothing was sent. Reach it another way, or ask the user with say to move that window.",
    # Windows, Background mode: refused before anything was sent to the app.
    "element_no_press": "that control has no press action, so nothing was pressed. Click it by its position, use "
    "another listed element that leads to the same place, or say so with say.",
    "element_read_only": "that field cannot be written to, so nothing was typed. Look for another way to change it, "
    "or say so with say.",
    "background_drag": "the mouse button cannot be held down in Background mode on Windows, so nothing was drawn, "
    "selected or moved. Use the listed elements, menus or single keys instead, or say so with say.",
}
# The Windows client says these as bad_command, before it sends anything.
WINDOWS_REFUSALS = {
    "bad_command: element has no press action": "element_no_press",
    "bad_command: the field is read-only": "element_read_only",
    "bad_command: could not read the current field value": "element_read_only",
    "bad_command: no point for the click": "background_drag",
}
# In Drive only refusals that sent no click and no key.
DRIVE_RECOVERIES = frozenset(
    {"filled_document", "hidden_window", "open_not_found", "open_ambiguous", "open_blocked", "open_timeout"}
)
MAX_RECOVERIES = 2  # refusals in a row before the task stops
FOCUS_REPORT_LAG_S = 1.2  # a client.state this long after a focus move reflects it


def _cmd_serial(cmd_id) -> int:
    """c_000000000012 -> 12; 0 for anything else (no command run yet)."""
    if isinstance(cmd_id, str) and cmd_id.startswith("c_") and cmd_id[2:].isdigit() and len(cmd_id) <= 24:
        return int(cmd_id[2:])
    return 0


def recoverable(error, mode):
    """The planner hint for a client refusal it may recover from, else None."""
    if not isinstance(error, str):
        return None
    code = next(
        (code for text, code in WINDOWS_REFUSALS.items() if error.startswith(text)), error.split(":")[0]
    ).strip()
    if mode not in ("background", "dry-run") and not (mode == "drive" and code in DRIVE_RECOVERIES):
        return None
    return RECOVERY_HINTS.get(code)


def in_parts(cmd):
    """The Windows app sends these as several messages and looks for another
    window over the point before each, so a refused one may be half done. A
    text with a Return or Tab in it may be sent the same way."""
    return (
        cmd.verb in ("click", "double", "drag")
        or (cmd.verb == "scroll" and cmd.args["dx"] and cmd.args["dy"])
        or (cmd.verb == "type" and any(c in cmd.args["text"] for c in "\n\r\t"))
    )


def covered(error, cmd, session):
    """The feedback for a Background line the Windows app refused because
    another window is in front there, else None. Not for a drag, which may have
    let go in the wrong place. The Mac app says "off_target_window: ..." for other causes."""
    if error != "off_target_window" or session.mode != "background" or session.platform != "windows":
        return None
    if cmd.verb == "drag":
        return None
    instead = (
        "Use a listed element (press #N, type #N) where there is one: that works behind other windows. "
        "If there is none, ask the user with say to bring the window back."
    )
    if in_parts(cmd):
        return (
            f"{cmd.raw} was refused: another window is over that place. It may have been partly done, so look at "
            f"the new screenshot before you try again. {instead}"
        )
    return f"{cmd.raw} did not run: another window is in front there, or the app's window is minimized. {instead}"


def held_back(error, session, frame):
    """A line that did not run because the client holds its pictures: the brain
    kept it, or the client refused it while the window was out of view."""
    return isinstance(error, str) and (
        error.startswith("held:")
        or (error in ("stale_target", "off_target_window") and session.frame_hold(frame) is not None)
    )


def posted_nothing(error, cmd, session):
    """A refusal after which the app has surely done nothing. Not for a place
    that changed while the model thought (stale_target): three of those in a
    row, beside a blinking caret, must not end the task as refused."""
    if error == "off_target_window" and in_parts(cmd):
        return False
    return held_back(error, session, None) or bool(covered(error, cmd, session) or recoverable(error, session.mode))


def finite_clock(value):
    """Optional wire timing metadata, never an acknowledgement requirement."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except OverflowError:
        return None
    return value if math.isfinite(value) else None


def client_to_session(at, frame):
    """A client-clock time on the session clock, offset by the newest frame
    (its client timestamp vs when it reached the brain; on loopback the
    upload time, a few ms, is the error). None without both."""
    client_ts = finite_clock(frame.meta.get("client_ts")) if frame is not None else None
    at = finite_clock(at)
    received_t = finite_clock(frame.t) if frame is not None else None
    if at is None or client_ts is None or received_t is None:
        return None
    return finite_clock(at + (received_t - client_ts))


class SessionBrain(Brain):
    recording: Recording | None = None
    _recoveries = 0
    _told = 0
    _left_checked = False
    _page_checked = False
    _upgrade_told = False
    unwritten = False  # the last text was refused and nothing was typed since
    _refused_line = None  # the last action line, when the client refused it
    stops_on_refused_line = False  # _dispatch below stops or recovers on each line
    # Planner turns of the last refused line and of the last line that ran:
    # a turn whose last line was refused counts as refused even when a line
    # before it ran, or the limit is never reached by a batch that ends in a
    # refusal every turn (type, then open a folder that is not there).
    _refused_turn_no = 0
    _ran_turn_no: int | None = None

    def _posted_nothing(self, cmd, error):
        return posted_nothing(error, cmd, self.executor.s)

    def _ended_unrefused(self):
        """The refusals in a row start over once an earlier planner turn ran
        a line and ended without a refusal after the last refused one."""
        if self._ran_turn_no is not None and self._refused_turn_no < self._ran_turn_no < self._turn_no:
            self._recoveries = 0

    def _count_refusal(self):
        """A refused line. Instant commands and routine steps (no planner
        turn) count as before. Returns the refusals in a row before this one."""
        if self._turn_no >= 1:
            self._ended_unrefused()
            self._refused_turn_no = self._turn_no
        return self._recoveries

    def _app_check(self):
        if self.unwritten:
            return "the last text was refused and is not in any document yet"
        return super()._app_check()

    def _bar(self) -> bool:
        return bool(getattr(self.gate, "only_sensitive", False))

    def _has_changed(self) -> bool:
        return changes(getattr(self.gate, "ran", ""))

    def _more_time(self, seconds: float) -> None:
        self.executor.s.waited_for_user(seconds)

    def _did(self) -> str:
        if not getattr(self.gate, "only_sensitive", False):
            return ""
        ran = [line for line in command_lines(self.gate.ran) if line.strip() and changes(line)]
        if not ran:
            return (
                "In this task you ran no console command that changes something. Do not say that you set, removed or "
                "restarted anything there now: what earlier tasks did, name as done before."
            )
        return (
            "All you changed in this task, in a console: "
            + "; ".join(sent_images.masked(f"type {quote(r)}")[6:-1] for r in ran[-6:])
            + "."
        )

    def _page_unseen(self) -> bool:
        """Whether the user spoke of a page, this task changed something, and
        no page was opened after it."""
        if not self._bar() or not self._has_changed():
            return False
        s = self.executor.s
        asked = [self.task, *(q for q, *_ in [*getattr(s, "earlier", []), *getattr(s, "history", [])][-2:])]
        if not PAGES.search(" ".join(asked)):
            return False
        for line in reversed(self.confirmed):
            if re.match(r"open \W?https?:", line) and "(ok" in line:
                return False
            if line.startswith(("type", "write")) and "(ok" in line and changes(line):
                return True
        return True

    def _leftover(self) -> str | None:
        gate = self.gate
        if self._left_checked and not self._page_checked and self._page_unseen():
            self._page_checked = True
            return OPEN_IT
        if self._left_checked and not self._upgrade_told and OWNED.search(gate.ran):
            self._upgrade_told = True
            answer = " ".join([self._done_summary or "", *self.said[-1:]])
            if not SAYS_UPGRADE.search(answer):
                return CAN_BE_UNDONE
        if self._left_checked or not getattr(gate, "only_sensitive", False):
            return None
        left = [(text, items) for text, _, items in own_changes(this_task=True) if items]
        title = self._start.meta["front_title"] if self._start is not None else ""
        topic = " ".join([self.task, title, self._front_title or "", gate.ran])
        rows = [f"  {text}" for text, items in left if about(items, topic)]
        if not rows and not changes(gate.ran):
            return None
        self._left_checked = True
        self._reviewed = True  # the same questions
        return BEFORE_DONE.format(STILL_THERE.format("\n".join(rows[-6:])) if rows else "")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if isinstance(self.executor, WireSink):
            self.executor.stopping = self._stopping
            self.executor.releasing = lambda: self._releasing

    def _may_have_sent(self, cmd, error):
        """A line the Windows app refused for another window in front, after
        it may have sent part of it (a Return in a typed text can have gone
        out): a send in it counts as sent, so the next send there asks."""
        if super()._may_have_sent(cmd, error):
            return True
        return bool(covered(error, cmd, self.executor.s)) and in_parts(cmd)

    def frontmost_app(self):
        """The client's last report (client.state); None in Private mode when
        another app is in front, or before the first report."""
        name = self.executor.s.state.get("frontmost_app")
        return name if isinstance(name, str) else None

    def notes_app(self):
        """The target app when the session has one (input goes only there),
        else the app the client reports in front."""
        return self.executor.s.target_app or self.frontmost_app()

    def clicks_keep_app(self):
        """Keys go to the target's process whatever a click hits: Background
        mode with a target app, or Private capture (Drive posts keys to the
        target's pid there). In Drive with Screen capture, or without a
        target, keys follow the app in front or the app last pointed at, and a
        click on a covered part of a window moves them."""
        s = self.executor.s
        return bool(s.target_app) and (s.mode == "background" or bool(s.private_capture))

    async def front_bundle(self):
        """The bundle id the client reports for the app input goes to
        (client.state `frontmost_bundle`: in Private mode the target's, only
        while it is in front). Trusted only from a report whose focus was read
        after the last command this session sent finished (`after_cmd` is that
        command): an older one may name Notes while a scroll since sent keys
        to Slack (a move or scroll does not mark focus as moved). No report
        that fresh: None, and Return asks."""
        s = self.executor.s
        bundle = s.state.get("frontmost_bundle")
        if not isinstance(bundle, str) or len(bundle) > 255 or self.client_focus() is None:
            return None
        focus = s.state.get("ax_focus")
        if not isinstance(focus, dict) or _cmd_serial(focus.get("after_cmd")) != s.serial:
            return None
        return bundle

    def _note_focus_moved(self):
        # Kept on the session, not this brain: each task (and each Insert)
        # gets a new brain, and the client's report may predate any of them.
        super()._note_focus_moved()
        s = self.executor.s
        s.focus_moved_t = self._focus_moved_t
        s.focus_moved_serial = s.serial

    def client_focus(self):
        """The focused element of the target app (the frontmost app without
        one) from the client's last client.state `ax_focus`: {role, title,
        context?}, where context is the title and text of the dialog around
        it. Untrusted app text, read only by the safety gate.

        None when the report may predate the last line that moved focus.
        `after_cmd` names the last command the client had run when it started
        reading focus; a focus-moving line with a later id makes the report
        stale however recently it arrived (a slow read reports old focus).
        A report without `after_cmd` counts only before any line moved focus.
        Also, a report counts only once it arrived FOCUS_REPORT_LAG_S after
        that line ran."""
        s = self.executor.s
        if getattr(s, "state_t", 0.0) < getattr(s, "focus_moved_t", 0.0) + FOCUS_REPORT_LAG_S:
            return None
        f = s.state.get("ax_focus")
        if not isinstance(f, dict):
            return None
        after = _cmd_serial(f.get("after_cmd"))
        if after < getattr(s, "focus_moved_serial", 0) or after > s.serial:
            # Older than the last focus move, or naming a command this
            # session never sent (c_999999999999): not a report to trust.
            return None
        role, title, context = (_clean_text(f.get(k)) for k in ("role", "title", "context"))
        if not role:
            return None
        el = {"role": role[:64]}
        if title:
            el["title"] = title
        if context:
            el["dialog"] = context
        return el

    async def _start_cmd(self, cmd, frame):
        s = self.executor.s
        s.serial += 1
        s.cmd_id = f"c_{s.serial:012d}"
        # Where the line will act, so the overlay can fly there while the gate
        # decides (feedback only: nothing is posted before the gate allows it,
        # and a denied or stopped line never reaches the client).
        preview = target(cmd, frame) if cmd.verb in MUTATING and cmd.verb != "copy" and s.mode != "guide" else None
        if preview:
            await s.emit("computer.safety.started", cmd_id=s.cmd_id, target=preview, frame_seq=frame.seq)
        else:
            await s.emit("computer.safety.started", cmd_id=s.cmd_id)
        return preview

    async def _start_retry(self, cmd, frame) -> None:
        await self._start_cmd(cmd, frame)

    async def _dispatch(self, cmd, timing, frame, assessment=None, plan=None):
        if cmd.verb == "point" or self.refuses(cmd):
            # Not sent to the client: the pointer lane returns lines, and each
            # one comes back through this method (cmd id, gate, client ack).
            # Guide mode refuses acting lines before they get a command id.
            return await Brain._dispatch(self, cmd, timing, frame, assessment, plan)
        s = self.executor.s
        self.gate.planned = frame
        if (self.interrupted.is_set() or self.killswitch.stopped) and not self._releasing:
            self._not_run(cmd)
            if assessment:
                assessment.cancel()
            return
        if self.refuses_draw(cmd, timing, assessment):
            return  # over a limit or not drawable on this client: no command id, the run goes on
        if self.skips_past_stroke_limit(cmd, timing, assessment):
            return  # past this turn's mouse-drawing limit: no command id, the run goes on next turn
        if self.refuses_long_type(cmd, timing, assessment):
            return  # too long for Windows Drive: no command id, the model splits it next turn
        if not s.local:
            sync_held(self.executor.held, s.state.get("held", []))
        preview = await self._start_cmd(cmd, frame)
        try:
            await super()._dispatch(cmd, timing, frame, assessment, plan)
        finally:
            if preview and s.sent_cmd_id != s.cmd_id:
                # It showed where it would act but never went out (blocked,
                # declined, stale target, repeat guard, stopped): the client
                # takes the overlay back instead of leaving it on that target.
                with suppress(Exception):
                    await s.emit("computer.safety.finished", cmd_id=s.cmd_id, withdrawn=True)
        timing.extra["cmd_id"] = s.cmd_id
        await self.report(timing)
        if timing.extra.get("repeat_skipped") and self._refused_line == cmd.as_written:
            # The app refused this same line last time: skipping it now and
            # taking the `done` after it would end the task as if it had run.
            self._done_summary = None
            self.killswitch.trigger("command failed or denied")
            return
        if timing.extra.get("repeat_skipped") or timing.extra.get("skipped"):
            # The repeat guard skipped it, or a stop landed while it was gated
            # and it was never sent: the stop or interrupt already in force
            # decides what happens next.
            return
        error = timing.extra.get("error")
        tell = getattr(self.gate, "tell", "") if timing.extra.get("verdict") == "deny" else ""
        if tell and (tell != REFUSED or self._told < MAX_TOLD):
            self._told += tell == REFUSED
            self._done_summary = None
            self._refused_turn = True
            self.interrupt("command rejected")
            self.feedback.append(f"{cmd.as_written} {tell}")
            sent_images.keep_told(f"The line {tell}")
            return
        if error and (cmd.verb in draw.ALL_DRAW_VERBS or cmd.verb in READS_ITS_FRAME):
            # A drawing the client could not show (over a password field, too
            # many on screen, drawing paused), or an inspect the client failed:
            # the model gets the feedback line, nothing was acted on, the run
            # goes on. Interrupting here dropped the turn's `done` (public #938).
            return
        if error or timing.extra.get("verdict") == "deny":
            self._done_summary = None
            # A previous click may have succeeded. Its screen cannot verify the refused step.
            self._refused_turn = True
            self._refused_line = cmd.as_written
            if (
                self._turn_actions
                and self._turn_actions[-1] == cmd.as_written
                and self.gate.asked_cmd != s.cmd_id
                and posted_nothing(error, cmd, s)
            ):
                # Trying it again is no repeat. A line the user had to approve
                # still is: on a screen that stays the same they are not asked
                # a third time.
                self._turn_actions.pop()
            self.interrupt("command rejected")
            if held_back(error, s, frame):
                pass  # the next turn waits for the pictures, at most frames_held_max_s
            elif error == "stale_target":
                if self._bar():
                    self.feedback.append(f"{cmd.as_written} {CHANGED_THERE}")
                    sent_images.keep_told(CHANGED_THERE)
                if not await s.ring.wait_for(lambda f: f.seq > frame.seq, 5):
                    self.killswitch.trigger("no fresh frame")
            elif (why := covered(error, cmd, s)) and self._count_refusal() < MAX_RECOVERIES:
                self._recoveries += 1
                self.feedback.append(why)
                self._refused_may_have_run = in_parts(cmd)
                seen = s.ring.newest()
                if in_parts(cmd) and not await s.ring.wait_for(lambda f: f.seq > seen.seq, 5):
                    self.killswitch.trigger("no fresh frame")
            elif (hint := recoverable(error, s.mode)) and self._count_refusal() < MAX_RECOVERIES:
                # The client refused the line and posted nothing: tell the
                # planner why and let it try another way on the next turn.
                self._recoveries += 1
                if error == "filled_document":
                    self.gate.filled_document = self.unwritten = True
                line = f"type ({len(cmd.args['text'])} characters)" if cmd.verb == "type" else cmd.raw
                self.feedback.append(f"{line} did not run ({error.split(':')[0]}): {hint}")
            elif self._repeat_blocked and (why or hint):
                # The repeat guard already skipped a line of this turn, a third
                # copy of the last two: the turn ends as stuck with its reason.
                pass
            else:
                silence = NOBODY if getattr(self.gate, "unanswered", False) else ""
                self.killswitch.trigger(timing.extra.get("stop_reason") or silence or "command failed or denied")
        elif cmd.verb == "note":
            await s.publish_tasks()
        elif cmd.verb in MUTATING:
            if self._turn_no >= 1:
                self._ended_unrefused()
                self._ran_turn_no = self._turn_no  # starts the count over once its turn ends unrefused
            else:
                self._recoveries = 0
            self._refused_line = None
            if cmd.verb == "open" and OPENS_CONSOLE.fullmatch(cmd.args["text"].strip().removesuffix(".exe")):
                self.gate.console = ConsoleLine()
            self._console_ran = getattr(self.gate, "in_console", False) and (
                presses_return(cmd) or cmd.verb in TEXT_VERBS and cmd.args["text"].endswith("\n")
            )
            if cmd.verb in TEXT_VERBS:
                self.unwritten = False
            if self.recording is not None and timing.extra.get("verdict") in ("allow", "confirm"):
                hit = None
                if cmd.verb in COORD_VERBS:
                    x, y = ("x1", "y1") if cmd.verb == "drag" else ("x", "y")
                    hit = self._hit(cmd.args[x], cmd.args[y])
                self.recording.acknowledge(cmd, hit)

    def refuses_long_type(self, cmd, timing, assessment) -> bool:
        """A Windows Drive `type` line over WINDOWS_DRIVE_TYPE_CHARS is refused
        before it gets a command id or reaches the gate. The rest of the turn
        is skipped (a Return after it must not submit half a text) and the
        model is told to split the line; refused too often in a row, the task
        stops, as for a client refusal."""
        s = self.executor.s
        why = type_too_long(cmd, s.mode, s.platform)
        if why is None:
            return False
        self._not_run(cmd)
        if assessment is not None:
            assessment.cancel()
        timing.dispatched_t = self.clock.now()
        timing.extra["verdict"] = "deny"
        timing.extra["type_too_long"] = True
        self.confirmed.append(f"type ({len(cmd.args['text'])} characters) (refused: too long for Windows Drive)")
        self.print(f"  REFUSED type of {len(cmd.args['text'])} characters: over {WINDOWS_DRIVE_TYPE_CHARS}")
        self._log("type_too_long", chars=len(cmd.args["text"]))
        self._finish_timing(timing)
        self._done_summary = None
        self._refused_turn = True
        self.interrupt("command rejected")
        if self._recoveries < MAX_RECOVERIES:
            self._recoveries += 1
            self.feedback.append(why)
        else:
            self.killswitch.trigger("command failed or denied")
        return True

    async def report(self, timing):
        cmd_id = timing.extra.get("cmd_id")
        if cmd_id is None:
            # Refused in the brain before it got a command id (a system
            # shortcut in Background mode, guide mode, a drawing past its
            # limit): the client never ran it, so there is nothing to time.
            # Outside dry-run such a line still gets an app-response watcher,
            # and report_updates used to crash the task here (public #1226).
            return
        c = timing.clocks()
        await self.executor.s.emit(
            "clock.report",
            cmd_id=cmd_id,
            obs=c["observation"],
            net=c["transport"],
            inf=c["inference"],
            line=c["line"],
            disp=c["dispatch"],
            app=c["app_response"],
            fb=c["feedback"],
        )

    async def report_updates(self):
        """Re-send clocks that gained app response or feedback since."""
        for t in self.timings:
            if t.app_response_t is not None and t.extra.get("reported") != (
                t.app_response_t,
                t.feedback_t,
            ):
                await self.report(t)
                t.extra["reported"] = (t.app_response_t, t.feedback_t)

    async def _turn(self, turn):
        result = await super()._turn(turn)
        await self.report_updates()
        return result

    async def run(self, task, **kw):
        result = await super().run(task, **kw)
        await self.report_updates()
        return result

    async def raw(self, lines, untasked=True):
        """Run command lines the caller wrote (MCP act, Live act, Insert,
        Instant) through the gate and the client. `untasked`: no task text
        stands behind them, so a pixel line on no known element asks when the
        offline check scores it (gate.assess); Instant passes False, the
        user's own spoken command at their pointer."""
        frame = self.ring.newest()
        if not frame or not lines:
            raise ValueError("need a frame and at least one command")
        if any(not isinstance(line, str) for line in lines):
            # A batch is text. Refuse a number or a null here, where the caller
            # can see which of its lines was not a string, instead of letting the
            # line parser fail with an AttributeError deep in the call.
            raise ValueError("invalid command batch: every line must be a string")
        if len(lines) > MAX_ACT_LINES:
            # Refused before any line is parsed or posted: running only the first
            # few and reporting on them would make the caller retry the batch and
            # repeat what already ran.
            raise ValueError(
                f"invalid command batch: {len(lines)} lines; one act call takes at most {MAX_ACT_LINES} and none ran"
            )
        # The table read for this frame, as a planner turn waits for it
        # (BrainLoop._turn): the client sends it just after the frame.
        table = await self.elements.wait_for(frame.seq, frame.width, frame.height) if self.elements else None
        commands = [parse_line(line, width=frame.width, height=frame.height, elements=table) for line in lines]
        if any(not isinstance(c, Command) or "\n" in line or "\r" in line for c, line in zip(commands, lines)):
            raise ValueError("invalid command batch")
        self.task = "Direct commands"
        self._step_start_t = self.clock.now()  # a `wait` in this batch counts from its own lines
        # The gate names what a pixel click lands on from this table (a
        # password field, a Pay button), as in a model turn.
        self.table, self._table_for = table, frame.seq
        # Keys an earlier act holds down turn these lines into chords, as in a turn.
        self._planned_held = set(self.gate.held)
        # No task text stands behind these lines (gate.assess, `untasked`);
        # cleared when the batch ends.
        self.gate.untasked = untasked
        with self.acting():
            try:
                for i, cmd in enumerate(commands, 1):
                    if self.elements:
                        # The gate names what a pixel click lands on from this
                        # table (`_plan`, then the name and dialog floors). A
                        # direct command has no task words for the offline
                        # decider to score, so without it a click on Send ran
                        # as an ordinary click (public #1573). Each line reads
                        # the table for the newest frame: an earlier line of
                        # the batch may have opened a dialog.
                        newest = self.ring.newest() or frame
                        self.table = await self.elements.wait_for(newest.seq, frame.width, frame.height)
                        self._table_for = newest.seq
                    t = self.clock.now()
                    # The whole batch is known. `i` counts from 1, so
                    # commands[i:] is every line after this one.
                    self._lines_after = lambda i=i: list(commands[i:])
                    await self._dispatch(cmd, ActionTiming(1, i, cmd.raw, frame.t, t, t, t, t), frame)
                    last = self.timings[-1].extra
                    if self.interrupted.is_set() or last["verdict"] == "deny" and not last.get("soft"):
                        break
            finally:
                self._lines_after = lambda: None
                # MCP act, Live act and Insert end here, and the caller then goes
                # back to Listening: never leave the mouse button down.
                await self._let_go_bounded("direct commands ended")
                self.gate.untasked = False
        return self.confirmed

    async def _release_after_stalled_move(self):
        """The move back stalled: send `release mouse` without waiting for
        its acknowledgement. The client runs lines in order, so the button
        goes up after the move, where it went down."""
        s = self.executor.s
        frame = self.ring.newest()
        if s.local or frame is None:
            return
        s.serial += 1
        s.cmd_id = f"c_{s.serial:012d}"
        item = dict(cmd_id=s.cmd_id, line="release mouse", seq=frame.seq, frame_seq=frame.seq, mode=s.mode)
        await s.emit("computer.commands", cmds=[item])
