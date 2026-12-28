//! Freefall client for Windows.
//!
//! The session, protocol, safety and privacy rules come from
//! `freefall-client-core`. This crate adds the Windows backends:
//!
//! - capture: Windows.Graphics.Capture. Full screen (the default): one
//!   monitor item. Private mode (opt-in): one item per top-level window of
//!   the bound process (pid plus creation time), composited on black; no
//!   window, no frame ([`frame`], [`winlist`], `win::capture`).
//! - accessibility: UI Automation, one cache request on the target's own
//!   windows; password fields are never read, only listed by role and frame
//!   and focused by element ([`uia`], `win::ax`).
//! - input: UIA patterns (Invoke, Toggle, Select, Value, SetFocus) for
//!   element lines and posted window messages for raw lines in background
//!   mode, never moving the pointer ([`background`]); SendInput tagged with
//!   EVENT_TAG only in drive mode, refused while a modifier is held ([`keys`]).
//! - open: `open "name"` starts an app from the Start menu's app list, brings a
//!   running one forward, or shows a folder in Explorer ([`open`], `win::open`).
//! - user monitor: low-level keyboard and mouse hooks; Esc twice stops
//!   everything, user input takes over ([`hooks`], `win::monitor`).
//!
//! Everything that decides something is OS-neutral and tested on any OS.
//! The `win` module only calls the Windows APIs and is compiled on Windows
//! (checked from a Mac with `make check-windows`).

pub mod background;
pub mod brain;
pub mod frame;
pub mod hooks;
pub mod keys;
pub mod open;
pub mod uia;
pub mod winlist;

#[cfg(windows)]
pub mod win;

use std::rc::Rc;

#[cfg(windows)]
use freefall_client_core::consent;
use freefall_client_core::consent::Gate;
use freefall_client_core::fakes;
use freefall_client_core::runner::{self, Args, FAKE_TARGET, RunHooks};
use freefall_client_core::ui::Ui;

pub const CLIENT_NAME: &str = concat!(
    "freefall-windows/",
    env!("CARGO_PKG_VERSION_MAJOR"),
    ".",
    env!("CARGO_PKG_VERSION_MINOR")
);

/// Shown before the first frame: what is shared, with whom, and how to stop.
pub fn disclosure(a: &Args) -> String {
    let what = match &a.private {
        Some(name) => format!("only the windows of {name} (Private mode)"),
        None => "your full screen (display 1)".into(),
    };
    format!(
        "Freefall is sharing {what} with the brain at {} until this run ends. \
         Windows draws a yellow border around what is shared. Press Esc twice to stop everything. \
         Esc twice may not reach Freefall while a window running as administrator has focus; \
         click another window first, or close this terminal to stop.",
        a.brain
    )
}

/// The binary: `--fake` runs the fake backends on any OS; otherwise the real
/// Windows backends (Windows only).
pub fn main() -> i32 {
    let windowed = std::env::args().skip(1).any(|a| a == UI_FLAG);
    let parsed = if windowed {
        let args: Vec<String> = std::env::args().skip(1).filter(|a| a != UI_FLAG).collect();
        runner::or_exit_code(runner::parse_window_args(&args))
    } else {
        runner::cli_args()
    };
    let a = match parsed {
        Ok(a) => a,
        Err(code) => return code,
    };
    if windowed {
        return main_ui(a);
    }
    let print = |line: String| println!("{line}");
    let result = if a.fake {
        // --fake never starts a brain: it is the Start menu entry's check
        // for one that already answers.
        let backends = fakes::backends(a.private.as_ref().map(|_| FAKE_TARGET)).0;
        runner::run_with_output(CLIENT_NAME, &a, backends, RunHooks::fake(), print).map_err(explain)
    } else {
        run_real(&a, print, None)
    };
    runner::exit_code(result)
}

/// The title of the window in front, for the record of a task.
fn front_title() -> Option<String> {
    #[cfg(windows)]
    return win::probe::front_title();
    #[cfg(not(windows))]
    None
}

/// Started by the bar: JSON lines instead of a terminal, the task on stdin
/// (`freefall_client_core::ui`).
const UI_FLAG: &str = "--ui";

fn main_ui(mut a: Args) -> i32 {
    // Even a recorded --fake run must not ask the real desktop for its
    // foreground title. It uses fake backends and a no-op title reader.
    let front: fn() -> Option<String> = if a.fake { || None } else { front_title };
    let (ui, task) = match Ui::stdio(front) {
        Ok(started) => started,
        Err(e) => {
            eprintln!("{e}");
            return 2;
        }
    };
    a.text = Some(task);
    let mut by_esc = false;
    let output = |line: String| {
        by_esc |= line == runner::STOPPED_BY_ESC;
        ui.log(&line);
    };
    let result = if a.fake {
        let backends = fakes::backends(a.private.as_ref().map(|_| FAKE_TARGET)).0;
        runner::run_with_ui(CLIENT_NAME, &a, backends, RunHooks::fake(), output, Some(&ui)).map_err(explain)
    } else {
        run_real(&a, output, Some(&ui))
    };
    if ui.stopped() || by_esc {
        ui.end_stopped();
        return 0;
    }
    match &result {
        Ok(()) => ui.end(true, ""),
        Err(e) => ui.end(false, &ui.why(e)),
    }
    runner::exit_code(result)
}

/// A real run, with the bundled brain started first when none listens
/// (public #1213), before anything is shared.
fn run_real(a: &Args, mut print: impl FnMut(String), ui: Option<&Rc<Ui>>) -> Result<(), String> {
    let exe = std::env::current_exe().unwrap_or_default();
    let ensured = brain::ensure(&a.brain, &exe, brain::START_WAIT, ui.and_then(|ui| ui.images()))?;
    let mut started = ensured.started;
    if let Some(b) = &started {
        for note in b.notes() {
            match ui {
                Some(_) => print(format!("brain: {note}")),
                None => eprintln!("brain: {note}"),
            }
        }
    }
    // The brain may listen on the next free port (another program held the asked one).
    let a = &Args {
        brain: ensured.url,
        ..a.clone()
    };
    let owner_token = ensured.owner_token;
    // A run without --text only checks the connection: no capture backend,
    // no input hooks; the fake ones stand in and no frame is sent. It still
    // proves the token of the brain this run started.
    let result = if a.text.is_none() {
        let backends = fakes::backends(None).0;
        let hooks = RunHooks {
            owner_token,
            ..RunHooks::fake()
        };
        runner::run_with_output(CLIENT_NAME, a, backends, hooks, print)
    } else {
        real(a, owner_token, print, ui)
    };
    match &mut started {
        // The brain this run started: if it died, its own output says why.
        Some(b) => result.map_err(|e| match b.exited() {
            Some(why) => format!("{e}\n{why}"),
            None => e,
        }),
        None => result.map_err(explain),
    }
}

/// "cannot reach the brain" alone does not say what to do: add how to start
/// one. Only for a brain this run did not start.
pub fn explain(error: String) -> String {
    if error.starts_with("cannot reach the brain:") {
        format!("{error}\n{}", brain::START_HINT)
    } else {
        error
    }
}

#[cfg(windows)]
fn real(a: &Args, owner_token: Option<String>, output: impl FnMut(String), ui: Option<&Rc<Ui>>) -> Result<(), String> {
    win::init()?;
    let target = a.private.as_deref().map(win::find_target).transpose()?;
    let backends = win::backends(target, a.mode == freefall_client_core::protocol::Mode::Background)?;
    let monitor = win::monitor::Monitor::start()?;
    let gate = match ui {
        Some(ui) => Gate::new(consent::default_path(), a.yes, ui.consent()),
        None => Gate::terminal(a.yes),
    };
    let hooks = RunHooks {
        // Unused without --private (full screen binds nothing).
        target: target.unwrap_or(FAKE_TARGET),
        // The session owns the monitor; the hooks come off when it ends.
        user_events: Box::new(move || monitor.drain()),
        // What is shared, printed once the user said yes.
        consent: Some(gate.sharing(disclosure(a))),
        owner_token,
    };
    runner::run_with_ui(CLIENT_NAME, a, backends, hooks, output, ui.map(|u| &**u))
}

#[cfg(not(windows))]
fn real(a: &Args, owner_token: Option<String>, _: impl FnMut(String), _: Option<&Rc<Ui>>) -> Result<(), String> {
    let _ = RunHooks {
        target: FAKE_TARGET,
        user_events: Box::new(Vec::new),
        consent: Some(Gate::terminal(a.yes)),
        owner_token,
    };
    Err("the real Windows backends run on Windows only; use --fake here".into())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn client_name_reports_the_package_release() {
        let release = CLIENT_NAME.strip_prefix("freefall-windows/").unwrap();
        assert!(release.split('.').eq(env!("CARGO_PKG_VERSION").split('.').take(2)));
    }

    #[test]
    fn the_disclosure_names_what_is_shared() {
        let full = runner::parse_args(&["--fake".to_string()]).unwrap();
        assert!(disclosure(&full).contains("full screen"));
        assert!(disclosure(&full).contains("Esc twice"));
        assert!(
            disclosure(&full).contains("running as administrator has focus"),
            "the hooks' known gap is said"
        );
        let private = runner::parse_args(&["--private".to_string(), "notepad".to_string()]).unwrap();
        assert!(disclosure(&private).contains("only the windows of notepad"));
    }

    #[test]
    fn a_refused_brain_says_how_to_start_one() {
        let refused = "cannot reach the brain: connection refused (os error 10061)".to_string();
        let explained = explain(refused.clone());
        assert!(explained.starts_with(&refused));
        assert!(explained.contains("freefall-brain.cmd"), "{explained}");
        assert!(explained.contains("--port"), "{explained}");
        let other = "handshake failed: bad response".to_string();
        assert_eq!(explain(other.clone()), other);
    }

    #[test]
    fn real_backends_say_where_they_run() {
        #[cfg(not(windows))]
        assert!(
            real(&runner::parse_args(&[]).unwrap(), None, |_| {}, None)
                .unwrap_err()
                .contains("Windows only")
        );
    }
}
