# Freefall for Windows

The Windows client: the shared Rust core (`../core`) plus real Windows
backends. One binary, `freefall-windows`, talks to the brain over the loopback
WebSocket like the macOS app does.

```
freefall-windows [--brain ws://127.0.0.1:8765/v1/session] [--text "..."]
                 [--mode dry-run|background|guide] [--private APP] [--seconds N]
freefall-windows --fake ...      # fake backends, any OS: nothing captured or touched
```

Dry-run is the default. Full screen is the default capture scope; `--private
APP` (the executable name, e.g. `notepad`) binds the session to the topmost
running instance of that app (pid plus process creation time). Background
mode needs `--private APP`: it only acts on the bound app, and a full-screen
session binds none. The client prints what it shares before the first
frame, and Windows draws its yellow capture border around it while the run
lasts. `--private WindowsTerminal` is refused: its tabs can hold other
programs, so the agent could see or type into the wrong one. Start a shell in
a console window of its own (`conhost.exe powershell`) and name the shell.
A Store app is found by its own executable (`Notepad`, `CalculatorApp`), not by
ApplicationFrameHost, which draws every Store app's frame:
`--private ApplicationFrameHost` is refused for that reason. When no window
matches, the error lists the visible windows it considered (title, executable
file name, and why each did not count); titles can name your files, so edit
them before sharing that list.
Esc twice stops everything.

Command results and replies go to stdout. The exit status is 0 when the task
is done, when you stopped it with Esc twice, or when there was no `--text`
(a connection check); 1 when the brain stopped the task, `--seconds` ran out
first or the run failed (no brain, for one), with the reason on stderr; 2 for bad arguments, including a blank
`--text`. The Linux client (`freefall-linux`) shares this runner.

If every build script fails on Windows with `LNK1104: cannot open file
...build_script_build-*.exe`, the checkout path is too long: files under
`clients\target` add about 130 characters, and the linker cannot open paths
over 260. Clone to a shorter path, or point Cargo at a short folder for the
session:

```powershell
$env:CARGO_TARGET_DIR = "C:\ft"
```

## What each part does

| Part | Windows API | Decisions (tested on any OS) |
|---|---|---|
| Process identity, window list | `OpenProcess` + `GetProcessTimes` (exited processes refused), `EnumWindows`, `IsWindowVisible`, `IsIconic`, `DWMWA_CLOAKED`, `DWMWA_EXTENDED_FRAME_BOUNDS` | `winlist.rs` |
| Capture, full screen | Windows.Graphics.Capture monitor item, D3D11 staging readback, WIC JPEG | `frame.rs` (crop, fit the longer edge to 1920) |
| Capture, Private mode | one capture item per top-level window of the target, composited on black; no window or a failed window capture means no frame; `Frame.owner` is the target | `frame.rs` (composite), `winlist.rs` (paint order) |
| Accessibility | `IUIAutomation`, `ElementFromHandleBuildCache` on the target's windows, one cache request (control view, subtree) | `uia.rs` (`to_ax`, rect mapping, re-locating an element) |
| Password manager windows (desktop apps) | The visible part blacked out of every frame before JPEG, full screen and Private mode: windows whose app image (QueryFullProcessImageNameW) is 1Password, Bitwarden, KeePassXC, KeePass, Dashlane, LastPass, Proton Pass or CredentialUIBroker, and Explorer's window titled exactly "Credential Manager"; a window above covers it unless it is layered, click-through (WS_EX_LAYERED, WS_EX_TRANSPARENT) or left out of capture (GetWindowDisplayAffinity); the list is read before and after each grab; `--show-password-managers` turns it off | `winlist.rs` (`password_manager_rects`), `win/capture.rs` |
| Secure fields | `IsPassword` cached; the value is never in the cache request and is read afterwards for plain fields only, never for a password field or under one; a password field is never acted on by element | `uia.rs` (`reads_value`, `plan_act`) |
| Act, background | `InvokePattern`, `TogglePattern`, `SelectionItemPattern`, `ExpandCollapsePattern`, `ValuePattern.SetValue`, `SetFocus`; raw lines as messages posted to the target's own windows (`WindowFromPoint` checked against the target; keys go to the target thread's focus or caret window, and a focus, caret or active window of another process (a WebView2 or browser embed) refuses the line with `off_target_window`; with neither, the window of the last `click` or `double` line (a drag, hold or scroll never sets it) or a unique visible writable `Edit`/`RichEdit*` child such as Windows 11 Notepad's `RichEditD2DPT`, never guessing across multiple fields; a window beyond focus and caret that is, holds or may be a password field (`ES_PASSWORD` on any edit by its real class, so WinForms and VCL too, or UIA `IsPassword` on it or inside it; unreadable counts as one) refuses the line rather than sending it to another field, and a click on the top window itself or on a window that is gone falls back to the active window (UIA calls time out after 2 s, and a hung app counts as unreadable); plain text typing is read back through UIA `TextPattern`/`ValuePattern` afterwards, never from a password field or one under it: text that changed in any way counts as delivered (autocomplete, autocorrect, a length limit), and only a field left unchanged for 1 s, and still unchanged 300 ms after its UI thread answers a message, fails with `type_not_delivered` (a thread that does not answer within 2 s is not checked)). The pointer never moves. Shortcuts with modifiers need drive mode. | `uia.rs` (`plan_act`), `background.rs` (`verify_typed`), `winlist.rs` (`background_key_target`) |
| Act, drive | `SendInput`, every record tagged `EVENT_TAG` in `dwExtraInfo`; typed text goes one character per call with a 15 ms pause at every length (one burst lost and repeated characters in Windows 11 Notepad, and squeezing long lines down to 6 ms still corrupted 2,000-character runs, public #939); the brain refuses a Drive `type` line over 1,000 characters (about 15 s) and tells the model to split it; before each character after the first, a user key or button press, a scroll, lost hooks, a held modifier or another window in front stops the line and lets go of held keys; refused while the user holds left or right Shift, Ctrl, Alt or Win (keys the agent holds itself are left out); in Private mode every point and press must be on the target's window and keys go out only while it is in front; punctuation through `VkKeyScanExW` on the foreground layout | `keys.rs` (`drive`, `pace_typing`, `modifier_guard`, `require_on_target`) |
| Open an app or folder | `open "name"`, drive mode on the full screen only: the Start menu's app list (`shell:AppsFolder`), started with `ShellExecuteExW`; a running app is brought forward instead; folders show in Explorer. It succeeds only once the app or folder is in front, so the next keys go there. Names match exactly; links, documents, files, uninstallers and `\\server\share` paths never open, and nothing does when two apps fit. PowerShell, the Command Prompt and Windows Terminal always open in a new window, and the brain asks before a command there that is not known to only read; other shells, script hosts and the registry editor never open (`open_blocked`). Another app's window coming forward does not count as success. In a whole-screen task of the bar the names of the apps `open` can start (names only, no paths) go to the planner, so that it can pick one made for the task. Private mode starts nothing: `open` can only bring its own app forward | `open.rs`, core `session.rs` (`open`) |
| Held keys and buttons | what the agent holds (`hold control`, `hold mouse`) is tracked and let go of on Esc twice, takeover, `release all`, a `SendInput` that Windows cuts short (including a character left half typed) and exit; `computer.input.nack` lists what was released | core `plan::Held`, `Input::release_all`; `keys.rs` |
| Esc twice, takeover | `WH_KEYBOARD_LL` and `WH_MOUSE_LL` on their own thread, never swallowing input; the session polls them between brain messages and before every command; if the hook loop fails (`GetMessageW` returns -1) the session stops as if Esc was pressed twice | `hooks.rs`, core `safety.rs`, `session.rs` (`poll_user`) |

Esc twice stops the session in every mode. Takeover (user input interrupting
the agent) applies while commands run or the agent holds a key or button,
and not in background or guide mode, as in the macOS app: the rest of the
batch never runs and held keys are let go.

Esc twice may not reach Freefall while a window running as administrator
has focus: Windows does not pass input meant for an elevated window to a
non-elevated process's hooks. Click a normal window first, or close the
terminal running `freefall-windows`. The client says so before the first frame.

Drive mode needs a yes once on this computer (`~/.freefall/client-drive-consent`;
delete it to be asked again), which only the bar can ask for (`--ui`): in a terminal `freefall-windows` refuses `--mode drive` (TODO in
`clients/core/src/runner.rs`). Without `--private` it works on the whole
screen, with two more rules. It never clicks or types where the screenshots
show nothing (the bar itself, a password manager): `hidden_window`. And it
asks before typing in a password field. It asks only before sensitive steps
(`only_sensitive` in `session.create`, with the owner proof): right before a
click, a text or a key, the brain asks for the name of what it lands on
(`ax.query` with `at` or `focus`; role and names, never a value, and never sent
to the model). The drive fixes above are tested with fakes on any OS and, on the
Windows runner, by `tests/e2e_windows.rs`.

The session sends `platform: "windows"` in `session.create`, so the brain plans
ctrl shortcuts (`cmd` is the Windows key there), the safety gate confirms
Shift+Delete and checks other combos for risk, and typed text goes through
the Windows shell deny rules.

Coordinates: the client is per-monitor DPI aware (v2), so global points are
physical pixels and every display reports scale 1. Full-screen capture uses
the primary monitor (display 1). At startup, `--private APP` picks the monitor
showing the largest part of the app's topmost visible window. It stays on
that monitor for the session. If you move the app to another monitor, start
a new session there.

## The bar

`FreefallBar.exe` (Start menu: "Freefall Bar") is a small always-on-top window
for the same client: type a task and press Enter. Ctrl+Alt+F opens and hides
it. The microphone button opens Windows voice typing (Win+H).

It works on the whole screen, in Drive mode on the main display: Freefall uses
your mouse and keyboard in any window, and can read anything on that display. It
asks once for the mouse and keyboard, then only before sensitive steps: pay, buy,
send, publish, delete, sign in or type a password, close a window, Return in a
chat or mail, or Return where the app does not say what has the focus.
It goes by the names apps give their buttons: a click on a button with no name
asks only when the task itself is about something sensitive. A question
pauses the task until you press Approve or Reject, for half an hour at most, then it ends; meanwhile
no screen is captured. Reject goes on without that step. After an Approve that took more than 30 seconds, or
with another window in front, Freefall looks at the screen again before the step, and does not ask twice. After a yes the step waits until your mouse is still, 5
seconds at most; later a move of 40 pixels or more, a click, the wheel or a key
stops the task, and its record says which. Esc twice stops it, except while a window running as
administrator has focus; so does moving the mouse while it acts. It can open
apps from the Start menu, folders, and web pages in your browser (`open`), but no
consoles. In a console that is open, commands known to only read run at once
(`ls`, `grep`, `systemctl status`, also inside `pct exec`, `docker exec` or `sh -c`);
a service restarts without asking too, except those the connection or the machine needs
(ssh, network, Proxmox). Any other asks, once for the text and its Return, and so does reading a file
named like one with passwords or keys. Text goes into Notepad and other edit
controls whole, not letter by letter. It does not write in a document that already
has text, nor save, without asking. For a plan
without clicks, or for one app only, use `freefall-windows` in a terminal.

The round button at its corner hides it; a running task goes on. The bar comes
back, without taking the focus, when the task asks something or ends, and with
Ctrl+Alt+F or its icon by the clock. `bar/Freefall.ico` is the macOS app's icon.

Each task leaves a record in `~/.freefall/bar-tasks/`, one file named by its date
and time (its icon by the clock, "Task records", opens the folder): the request,
every line the planner sent and how it went, the questions and your answers, what
Freefall said, and the titles of the windows that came to the front. Text it
typed is kept as its length only, except commands it ran in a console or asked to run: those are
in `console.txt`, without the passwords it recognises. A folder of the same name has the screenshots
and zooms the planner was sent, as they were sent, so whatever was on the screen
is in them, and what it was told about windows and tabs. It all stays on this computer: the newest 200 records, and the
screenshots of the newest 30. `bitacora.md` in the same folder is all of it as one text to
read, in Spanish: a section per task with its steps, commands, questions, answers and how it ended, and for each turn what the model was sent and what it replied, added when
the task ends ("Task log" in the menu of the icon by the clock). It is only added to; at 1 MB a new one begins.

When Freefall asks you something, type the answer in the bar: each task is told
the last six requests of the past half hour and how they ended. "Start over"
forgets them; they are only in memory. They are context, never a yes: sensitive
steps still ask. Each task is also told the commands with which Freefall changed something in a
console in the last 24 hours, read from the records, also after "Start over" or a restart: what broke
later may come from one of them. Each is marked as still in place or undone, and a task that changed something, or is about
something changed before, checks those and the log of the part that failed once before it ends. A task out of turns
or time uses its last turn to say what it found and what is left. The bar moves out of the way when a step lands under it, and
goes back when the task ends. With a browser in front the planner gets the titles
of all its tabs and where they are, also the ones cut off on the screen. In another window or tab it also gets the
first screenshot of the task again, and back from a page, or from a window inside it, the last one of that. A task that goes back and forth between the same
screens is told so, then stopped with what it found (`brain/circles.py`).

When the brain reports its screen routes may leave the computer but the client cannot name a
remote screen recipient, the consent prompt says the screen recipient is not verified. An
interactive yes (or an explicit `--yes` for a terminal run) applies only to that run; it
is never saved as a reusable answer for an unnamed destination. Check the brain's configured
model and screen destinations before accepting. This is a conservative warning, not proof
of every configured route.

An orange drop flies to where each step lands. It only draws. Clicks pass through it, screenshots
leave it out, and it goes a moment after the task ends.

It holds no rules: it starts `freefall-windows --ui`, which writes one JSON
object per line and reads the answers from stdin (`core/src/ui.rs`). Capture,
password manager masking, consent, the safety checks and Esc twice are the
client's and the brain's own. Closing the bar, its Stop button and a lost pipe
all stop the task. Clicks Freefall posts itself never press its buttons.

`bar/build.cmd` builds it with the C# compiler that ships with Windows; in a
checkout it uses `clients/target/release/freefall-windows.exe`, which needs a
running brain. Its look follows aalbaydhani's live bar (public #2767, MIT).

## Tests

```
make test-windows      # every decision above, on any OS
make check-windows     # the real backends type-check for x86_64-pc-windows-msvc, warnings denied
make test-clients      # plus the real brain: tests/brain_platform.rs checks ctrl is planned for this client
```

`tests/e2e_windows.rs` runs on a real Windows desktop only (the
`windows-latest` CI job sets `FREEFALL_WINDOWS_E2E=1`): it starts the brain
with a scripted fake model and the fixture app (`src/bin/fixture.rs`: a Name
field, a Password field holding a known secret, a button), binds to the
fixture in Private mode, types into the field and presses the button through
UI Automation, and checks that the fixture saw the press, the secret never
appeared in any tree, every read and frame was the fixture's, a full-screen
frame is a JPEG of the primary display, and the hooks turn the user's Esc
twice into a stop while ignoring the agent's own tagged Esc.

## Windows CI coverage

The [CI workflow](../../.github/workflows/ci.yml) runs Clippy and the Rust
client tests on a Windows runner, then the desktop end-to-end tests against
the fixture app: capture, UI Automation and the hooks. The separate `msi` job
builds the installer, then installs, checks and removes it.

Try the release on your own setup and report differences, especially for
particular apps, Windows versions and display configurations.

## Packaging

`packaging/build-msi.ps1` builds `Freefall-<version>-x64.msi` (WiX 5, pinned):
the release client in `bin\` (added to PATH), the python.org Windows
embeddable Python in `brain\python\` (version and SHA-256 pinned in the
script), the brain and its dependencies next to it, `freefall-brain.cmd`
to start it on loopback, and `freefall.cmd`, the Start menu entry. Only
`bin\` goes on PATH, so `bin\freefall-brain.cmd` runs the brain launcher one
folder up: `freefall-brain.cmd` (arguments pass through, e.g. `--port 8799`)
and `freefall-windows` both work by name in a new terminal (public #1105).

- **Started by hand.** `freefall-windows` run from a terminal, without
  `--fake`, starts the bundled brain itself when nothing listens at `--brain`
  (public #1213: it used to stop at "connection refused"). It finds the brain
  one folder above its own `bin\` (`brain\python\python.exe`), runs it the
  way `freefall-brain.cmd` does on the `--brain` port, waits up to a minute
  for it to listen, prints its notes (a missing model key, for one), and
  stops it when the run ends; the brain also exits when the client's pipe to
  it closes. If the brain exits before it listens, never listens, or dies
  during the run, the error ends with the brain's own output, one `brain:`
  line each. `--fake` never starts one (it is the Start menu entry's check),
  and a client outside an install adds how to start a brain to "cannot reach
  the brain".

- **The brain proves it is ours.** A brain the client or the Start menu entry
  starts gets a fresh 32-byte owner token in `FREEFALL_OWNER_TOKEN` (the
  entry makes it with the bundled Python). Every client run sends a fresh
  nonce and HMAC-SHA256(token, "freefall owner app\n" + nonce) in
  `session.create` and needs HMAC-SHA256(token, "freefall owner brain\n" +
  nonce) back in `session.created`: the Mac app's handshake. Until then the
  client acts on nothing the brain sends (no command, element table or
  confirmation reply), and without it the run stops with "brain not
  verified" before any frame. The token never crosses the socket. If another
  program (not a Freefall brain) holds the asked port, the client starts its
  brain on the next free one, up to 10 ports on. A brain started by hand
  (`freefall-brain.cmd`, no token) is used as it is, and the run prints
  "brain not verified: this launch did not start the brain".

- **A second launch.** A brain started with a token serves only the
  Freefall that started it. A second Start menu launch, or
  `freefall-windows` in a terminal, while that brain runs is refused by
  it: the client says "another Freefall is running ... Close that Freefall
  first (on Windows, the "Freefall brain" window on the taskbar)" and exits
  3, and the Start menu entry prints "Freefall is already running" at once
  instead of waiting a minute for a second brain that cannot get the port.
  If the first launch's brain window was closed, `freefall-windows` starts
  its own brain with a fresh token.

- **Keys and hosted services.** The brain the client or the Start menu entry
  starts keeps the keys set in the shell (that is where the planner's key
  lives on Windows), but runs with `serve --only-named-hosted`: the safety
  check and speech-to-text use a hosted model only when you named one
  (`decider` / `stt` in the brain's config file, `FREEFALL_DECIDER` /
  `FREEFALL_STT`, or `--decider` / `--stt` to `freefall-brain.cmd`).
  Otherwise the safety check is the offline `local` checker and push to talk
  is off, even with `OPENAI_API_KEY` set, and the brain prints a `note:`
  saying so (public #1250). Every run then prints which hosted services the
  brain sends the screen, text or audio to, from its `session.created`, for
  example `hosted services the brain sends screen, text or audio to:
  Anthropic (planner)`. A self-hosted server is named when its
  `FREEFALL_<VENDOR>_BASE_URL` in this shell is not loopback; an
  OpenAI-compatible server without one is named as "set in the brain's
  config". `freefall-brain.cmd` run by hand does not add the flag.

- **What a user sees.** The installer shows the license, its progress and a
  last page that says where Freefall was installed and that it is in the
  Start menu (WiX's UI extension, pinned to the WiX version). The Start menu
  entry "Freefall" (all users) runs `freefall.cmd`. It first says that the
  Windows preview plans each task and shows what it would do, and does not
  click or type yet. It starts the brain in its own minimized window through
  `freefall-brain.cmd`, unless a brain already answers. It waits up to a
  minute for the connection check to pass (`freefall-windows --fake` with no
  task: fake backends, so the check installs no input hooks and captures no
  screen), then asks for tasks and runs each one with `freefall-windows` in
  dry-run. `cmd.exe` runs both launchers, so no new program ships for them;
  the build writes them with CRLF line ends. Apps and features lists Freefall
  with links to the project and its issues, and removes it.
- **Package check.** Before installing anything, the `msi` CI job and the
  release job run `scripts/ci/check_msi.py tables` on the built MSI. It reads
  the MSI's own database and fails unless it ships `freefall.cmd`, both
  `freefall-brain.cmd` copies, the client, the brain's `python.exe` and
  `LICENSE.txt`, the Start menu entry running `freefall.cmd`, the PATH entry,
  the setup pages and the upgrade code. The v0.2.0 MSI had no launchers, no
  Start menu entry and no setup pages (public #1440, #1462). The same script
  runs locally with msitools: `python3 scripts/ci/check_msi.py tables <msi>`.
- **No Visual C++ runtime needed.** The client links the C runtime in
  (`+crt-static`): a clean Windows has no Visual C++ runtime, and the
  v0.2.0 client needed `VCRUNTIME140.dll`. The CI runners have that runtime,
  so the build checks the client's imports (`check_msi.py imports`) instead.
- **Install check.** The `msi` CI job and the release job run
  `packaging/check-msi.ps1` on the runner after the build. It installs the
  MSI silently and checks the Apps and features entry (name, version,
  publisher, uninstall command), the Start menu entry and its target, the
  installed files, that the installed brain imports, and, with the PATH a
  new terminal gets, that `freefall-brain.cmd` and `freefall-windows` are
  found by name and the brain starts by name. Then it uninstalls
  and checks that the entry, the Start menu entry and the folder are gone.

- **Signed Python.** Windows Smart App Control, which runs only signed or
  reputable code, blocked the unsigned `_asyncio.pyd` and `_overlapped.pyd` of
  the earlier standalone CPython, so the brain could not start (public #810).
  python.org's embeddable Python is signed, and the build fails unless every
  `.exe`, `.dll` and `.pyd` in it has a valid signature from an exact,
  expected signer, matched by certificate thumbprint and common name: the
  Python Software Foundation for everything except `vcruntime140.dll` and
  `vcruntime140_1.dll`, which are Microsoft's: their own signature ("Microsoft
  Windows Software Compatibility Publisher"), or the Windows system catalog's
  ("Microsoft Windows"), which Windows can report instead because it ships the
  same DLLs. The SHA-256 pin on the archive fixes the files themselves. A
  failed check lists every file that did not match.
- **Hash-locked dependencies,** as the macOS DMG does: every dependency is an
  exact pin in `pyproject.toml` (with `pywin32`, mcp's Windows-only
  dependency, under a `sys_platform == 'win32'` marker), installed from
  `scripts/brain-lock-windows.txt` (`python3 scripts/dmg_brain.py lock`
  regenerates it with `uv pip compile --python-platform x86_64-pc-windows-msvc
  --generate-hashes`) with `--require-hashes --no-deps`, wheels only, from
  PyPI only, with `PIP_CONFIG_FILE` set to the null device and no `PIP_*`
  variable from the build machine. The build fails if the lock and the pins
  differ or if pip installed anything that is not an exact pin. The embeddable
  Python has no pip, so a host Python of the same minor version installs into
  its `Lib\site-packages` through a throwaway build venv, and the brain itself
  is built offline (`--no-build-isolation --no-index`) with the locked
  setuptools.
- **Only what the brain runs,** as the macOS DMG does (`PRUNE_SITE` in
  `scripts/dmg_brain.py`). setuptools is left out after the build: its
  unsigned launchers would ship, and its `distutils-precedence.pth` would run
  at every brain start. Of pywin32 only what mcp imports stays: `pywintypes`,
  `win32api`, `win32con` and `win32job` (with `_win32sysloader` and the
  pywintypes DLL). Pythonwin, COM, ISAPI, the service host, the demos, tests,
  headers and the other extension modules are left out. The build, and the
  install check on the installed copy, import these modules and fail if they
  do not load.
- **Still unsigned:** the client and the compiled parts of some dependency
  wheels (cffi, cryptography, msgpack, pillow, pydantic-core, pywin32,
  rpds-py, websockets). The build prints them; Smart App Control judges those
  by reputation.
- **Isolated brain:** `freefall-brain.cmd` runs `python.exe -I -B`, so user
  site-packages, `PYTHONPATH` and `PYTHONUSERBASE` cannot load code into it.
- **No build-machine paths:** the client is built with `--remap-path-prefix`
  for the checkout and the cargo home, pip installs with `--no-compile`,
  `direct_url.json` and the console-script launchers are removed, byte-code is
  compiled once with
  `python -B -m compileall -f -s <stage> -p brain\python --invalidation-mode unchecked-hash`,
  and the build fails if any staged file still names the checkout, the stage
  folder or the cargo home.

It builds a file; it does not sign, upload or publish. The `msi` CI job runs it
on every pull request, with Python 3.13 as the host.

```
pwsh clients/windows/packaging/build-msi.ps1 -HostPython python
```
