//! The command line both client binaries share.
//!
//! ```text
//! freefall-windows [--fake] [--brain ws://127.0.0.1:8765/v1/session] [--text "..."]
//!                  [--mode dry-run|background|guide] [--private NAME] [--seconds N]
//!                  [--yes] [--show-password-managers]
//! ```
//!
//! Password manager windows are blacked out of every frame unless
//! `--show-password-managers` is given.
//!
//! Dry-run is the default. `--fake` uses the fake backends (fixture frame,
//! scripted accessibility tree, input recorder): nothing on this machine is
//! captured or touched. Without `--fake` the OS backends are used once they
//! exist. A headless client denies every confirmation.

use std::time::{Duration, Instant};

use crate::backend::Backends;
use crate::consent;
use crate::disclosure;
use crate::fakes;
use crate::owner;
use crate::privacy::{CaptureScope, TargetBinding, WindowInfo, private_display};
use crate::protocol::{BrainEvent, DEFAULT_BRAIN_URL, DisplayInfo, Mode};
use crate::safety::ConfirmPolicy;
use crate::session::{ANOTHER_FREEFALL, Client, ClientConfig, UserMonitor};
use crate::transport::{Transport, WsTransport};
use crate::ui::Ui;

#[derive(Debug, Clone, PartialEq)]
pub struct Args {
    pub brain: String,
    pub text: Option<String>,
    pub mode: Mode,
    pub private: Option<String>,
    pub fake: bool,
    pub seconds: u64,
    /// Accept the recipients the run names without being asked (real runs
    /// ask in the terminal before the first frame).
    pub yes: bool,
    /// Send password manager windows as they are (`--show-password-managers`);
    /// by default every frame blacks them out.
    pub show_password_managers: bool,
}

pub fn parse_args(args: &[String]) -> Result<Args, String> {
    parse(args, false)
}

/// [`parse_args`] for a run with a window (`ui`), which can ask before Drive.
pub fn parse_window_args(args: &[String]) -> Result<Args, String> {
    parse(args, true)
}

fn parse(args: &[String], window: bool) -> Result<Args, String> {
    let mut a = Args {
        brain: DEFAULT_BRAIN_URL.into(),
        text: None,
        mode: Mode::DryRun,
        private: None,
        fake: false,
        seconds: 30,
        yes: false,
        show_password_managers: false,
    };
    let mut it = args.iter();
    while let Some(flag) = it.next() {
        let mut value = || it.next().cloned().ok_or(format!("{flag} needs a value"));
        match flag.as_str() {
            "--brain" => a.brain = value()?,
            "--text" => a.text = Some(value()?),
            "--mode" => a.mode = Mode::parse(&value()?).ok_or("mode is dry-run, background, guide or drive")?,
            "--private" => a.private = Some(value()?),
            "--seconds" => a.seconds = value()?.parse().map_err(|_| "seconds must be a number")?,
            "--fake" => a.fake = true,
            "--yes" => a.yes = true,
            "--show-password-managers" => a.show_password_managers = true,
            "--help" | "-h" => return Err(USAGE.into()),
            other => return Err(format!("unknown argument {other}\n{USAGE}")),
        }
    }
    // TODO(drive): drive stays refused until (1) a consent flow exists and
    // (2) the drive fixes from the #55 review have run on a real Windows
    // desktop: held keys left out of the modifier guard and released on Esc
    // twice, takeover, a cut-short SendInput and exit (plan::Held,
    // Input::release_all, Client's Drop); takeover firing while a batch runs
    // (Client::poll_user before every command); drive points and keys
    // refused outside the target in Private mode (keys::require_on_target).
    // All are built and tested with fakes; none has run on Windows yet.
    // A client with a window can ask for it (`parse_window_args`).
    if a.mode == Mode::Drive && !window {
        return Err("drive mode needs the app's consent flow, which this headless client does not have".into());
    }
    // Background acts only on a bound app, and only --private binds one: a full
    // screen session would answer every acting line with no_target_app (#1155).
    if a.mode == Mode::Background && a.private.is_none() {
        return Err("background mode acts on one app: add --private APP, for example --private notepad".into());
    }
    if a.text.as_ref().is_some_and(|text| text.trim().is_empty()) {
        return Err("--text needs a non-empty request".into());
    }
    Ok(a)
}

/// Platforms whose `--private` session starts on the display showing the
/// bound app (`private_display`) instead of display 1. On Windows and X11
/// the app can sit on any monitor; a Wayland window stream is one display,
/// which this picks too. macOS keeps display 1.
fn picks_private_display(platform: Option<&str>) -> bool {
    matches!(platform, Some("windows" | "linux"))
}

/// The display a `--private` session starts on when there are several: the
/// one showing most of the bound app's top window. On Linux a window may not
/// count as on screen yet at startup (X11 marks a window it starts tracking
/// as not painted until Damage reports it drawn), so with none found the
/// session starts on display 1, as before; capture still checks the bound
/// instance on every frame. Windows keeps refusing (None).
fn startup_private_display(
    platform: Option<&str>,
    binding: TargetBinding,
    displays: &[DisplayInfo],
    windows: &[WindowInfo],
) -> Option<u32> {
    private_display(binding, displays, windows).or_else(|| (platform == Some("linux")).then_some(1))
}

pub const USAGE: &str = "usage: [--fake] [--brain URL] [--text TEXT] [--mode dry-run|background|guide] [--private NAME] [--seconds N] [--yes] [--show-password-managers]
Without --text, check the brain connection and exit. The default mode is dry-run.
--fake uses a simulated desktop. It does not select an offline model.";

/// Handle help and argument errors before opening any desktop backend.
pub fn cli_args() -> Result<Args, i32> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    or_exit_code(parse_args(&args))
}

/// Print why the arguments do not run, and give the exit code: help is no error.
pub fn or_exit_code(parsed: Result<Args, String>) -> Result<Args, i32> {
    parsed.map_err(|message| {
        if message == USAGE {
            println!("{message}");
            0
        } else {
            eprintln!("{message}");
            2
        }
    })
}

/// The fake app instance `--private` binds to in fake runs.
pub const FAKE_TARGET: TargetBinding = TargetBinding {
    pid: 4242,
    start_time: 1,
};
/// Printed when the user stopped the run from the keyboard.
pub const STOPPED_BY_ESC: &str = "stopped: Esc pressed twice";
const TASK_TIMEOUT: &str = "timed out before the task ended";
/// Brain errors that refuse the request itself: the model has no key, a
/// scripted demo model was asked to act outside dry-run, or the model spec
/// can never work (a vendor with no model, public #2487).
const REFUSED_REQUEST: [&str; 3] = ["missing_key", "dry_run_only", "bad_config"];
/// What a run without `--text` prints: it captured nothing.
pub const NO_SCREEN_SENT: &str = "connected, no screen sent (no --text: connection check only)";
/// Printed for a brain this launch did not start: it holds no token we
/// gave it, so it cannot prove what it is.
pub const NOT_VERIFIED: &str = "brain not verified: this launch did not start the brain";

/// The binaries' exit code for a run: 0 when the task finished (or there was
/// no task, only a connection check), 3 when another Freefall's brain refused
/// the run, 1 with the reason on stderr otherwise.
/// Lines already went to stdout, so a failed task still shows its results.
pub fn exit_code(result: Result<(), String>) -> i32 {
    match result {
        Ok(()) => 0,
        Err(e) => {
            eprintln!("error: {e}");
            if e.starts_with(ANOTHER_FREEFALL) {
                ANOTHER_FREEFALL_EXIT
            } else {
                1
            }
        }
    }
}

/// The exit code when another Freefall's brain refused this run: the Start
/// menu entry tells the user to close that Freefall instead of starting a
/// second brain that cannot get the port.
pub const ANOTHER_FREEFALL_EXIT: i32 = 3;

pub fn main(client_name: &str, real: fn() -> Result<Backends, String>) -> i32 {
    let a = match cli_args() {
        Ok(a) => a,
        Err(code) => return code,
    };
    let backends = if a.fake {
        fakes::backends(a.private.as_ref().map(|_| FAKE_TARGET)).0
    } else {
        match real() {
            Ok(b) => b,
            Err(e) => {
                eprintln!("{e}");
                return 2;
            }
        }
    };
    let mut hooks = RunHooks::fake();
    if !a.fake {
        hooks.consent = Some(consent::Gate::terminal(a.yes));
    }
    exit_code(run_with_output(client_name, &a, backends, hooks, |line| {
        println!("{line}")
    }))
}

/// What an OS binary adds to [`run`]: the real Private-mode target and the
/// user-input monitor (low-level hooks on Windows).
pub struct RunHooks {
    /// The app instance `--private NAME` binds to.
    pub target: TargetBinding,
    /// User input from the OS monitor. The session owns it and polls it
    /// between brain messages and before every command (Esc twice stops
    /// everything, other input takes over).
    pub user_events: UserMonitor,
    /// The consent step before the first frame. None only for `--fake`
    /// runs, which send the fixture frame, never this computer's screen.
    pub consent: Option<consent::Gate>,
    /// The owner token of the brain this run started itself (Windows starts
    /// the bundled brain). None: the token a launcher put in the environment
    /// for this brain URL, if any (`owner::from_env`).
    pub owner_token: Option<String>,
}

impl RunHooks {
    /// The hooks of a `--fake` run: the fake target, no user input, no
    /// consent step.
    pub fn fake() -> Self {
        RunHooks {
            target: FAKE_TARGET,
            user_events: Box::new(Vec::new),
            consent: None,
            owner_token: None,
        }
    }
}

/// Connect, send one request, answer the brain until the task ends or time is up.
/// A timeout or a task the brain stopped is an error; its lines are dropped
/// (the binaries use [`run_with_output`], which prints them first).
pub fn run(client_name: &str, a: &Args, backends: Backends) -> Result<Vec<String>, String> {
    run_with(client_name, a, backends, RunHooks::fake())
}

/// [`run`] with a real target and a user-input monitor.
pub fn run_with(client_name: &str, a: &Args, backends: Backends, hooks: RunHooks) -> Result<Vec<String>, String> {
    let mut lines = Vec::new();
    run_with_output(client_name, a, backends, hooks, |line| lines.push(line))?;
    Ok(lines)
}

/// [`run_with`] that hands each line to `output` as it comes, so command
/// results and replies stay visible even when the task fails.
pub fn run_with_output(
    client_name: &str,
    a: &Args,
    backends: Backends,
    hooks: RunHooks,
    output: impl FnMut(String),
) -> Result<(), String> {
    run_with_ui(client_name, a, backends, hooks, output, None)
}

/// [`run_with_output`] with a window (`ui`): it answers the confirmations a
/// terminal run denies, and can stop the run.
pub fn run_with_ui(
    client_name: &str,
    a: &Args,
    backends: Backends,
    mut hooks: RunHooks,
    mut output: impl FnMut(String),
    ui: Option<&Ui>,
) -> Result<(), String> {
    if ui.is_some_and(Ui::stop_before_task) {
        return Ok(());
    }
    // Don't submit a task the client would abandon at once.
    if a.text.is_some() && a.seconds == 0 {
        return Err(TASK_TIMEOUT.into());
    }
    let mut cfg = ClientConfig::new(client_name);
    // A brain this launch started proves its token before anything is sent
    // (Session::start fails otherwise); any other brain is named unverified.
    cfg.owner_token = hooks.owner_token.clone().or_else(|| owner::from_env(&a.brain));
    let verified = cfg.owner_token.is_some();
    cfg.mode = a.mode;
    if ui.is_some() {
        cfg.confirm = ConfirmPolicy::Ask;
    }
    // Real input anywhere: asked before anything is sent, once on this
    // computer, and separate from the consent to share the screen. The task
    // itself is typed and started by the user in the window.
    if a.mode == Mode::Drive {
        if !ui.is_some_and(|ui| consent::drive(consent::drive_path(), || ui.drive_consent())) {
            return Err("nothing was sent: you did not allow the mouse and keyboard".into());
        }
        cfg.drive_consent = true;
        cfg.only_sensitive = true;
        cfg.earlier = ui.map(|ui| ui.earlier.clone()).unwrap_or_default();
        output("drive: accepted".into());
    }
    if ui.is_some_and(Ui::stop_before_task) {
        return Ok(());
    }
    cfg.hide_password_managers = !a.show_password_managers;
    if let Some(name) = &a.private {
        // Select once. Capture still checks the bound instance on every frame.
        let display = if picks_private_display(cfg.platform.as_deref()) {
            match backends.capture.displays().as_slice() {
                [] => return Err("no display".into()),
                [only] => only.id,
                displays => startup_private_display(
                    cfg.platform.as_deref(),
                    hooks.target,
                    displays,
                    &backends.capture.windows(),
                )
                .ok_or_else(|| format!("no visible window of {name:?} on any display"))?,
            }
        } else {
            1
        };
        cfg.scope = CaptureScope::Private {
            display,
            binding: hooks.target,
            name: name.clone(),
        };
    }
    let t = WsTransport::connect(&a.brain, Duration::from_secs(5))?;
    let windows_probe = a.fake && a.text.is_none() && cfg.platform.as_deref() == Some("windows");
    let mut c = Client::new(cfg, t, backends);
    c.set_user_monitor(hooks.user_events);
    let created = c.start(Duration::from_secs(5))?;
    // The Windows Start menu check shows its stdout: only the missing key
    // hint, nothing else, and like any bare launch it sends no frame.
    if windows_probe {
        if let Some(env) = created.missing_key_env.as_deref() {
            output(missing_key_fix(env, c.cfg.platform.as_deref()));
        }
        return Ok(());
    }
    output(format!("session {} with {}", created.session, created.brain));
    if verified {
        output("brain verified: it is the brain this launch started".into());
    } else {
        output(format!("{NOT_VERIFIED} at {}", a.brain));
    }
    output(disclosure::line(&created, &disclosure::env_base_url));
    // No request, no frame: a bare launch (the Linux menu entry, the Windows
    // Start menu check) only checks the connection and sends no frame. The
    // binaries give such a run the fake backends, so no screen backend (on
    // Wayland, the screen-share dialog) is even opened.
    let Some(text) = &a.text else {
        output(NO_SCREEN_SENT.into());
        return Ok(());
    };
    // Older brains inferred pending questions from punctuation. Never start a
    // task with history on such a brain; a strict older parser may refuse the
    // handshake itself. No frame or task has been sent at this point.
    if !c.cfg.earlier.is_empty() && created.task_outcome != Some(true) {
        return Err(
            "This brain cannot safely use bar history. Update the brain, or start over without history.".into(),
        );
    }
    // The brain has no key for its model: say how to fix it first, before the
    // consent question and the first capture (public #2555), instead of only
    // after both. The run goes on: instant commands ("scroll down", "type
    // hi") need no model, and the brain runs them without a key; any other
    // request ends with the brain's missing_key error, as before.
    if let Some(env) = created.missing_key_env.as_deref() {
        output(missing_key_fix(env, c.cfg.platform.as_deref()));
    }
    if ui.is_some_and(Ui::stop_before_task) {
        return Ok(());
    }
    // Real runs: the user accepts the recipients before the first frame.
    if let Some(gate) = &mut hooks.consent {
        // A brain on another machine receives the screen itself.
        let mut recipients = disclosure::recipients(&created, &disclosure::env_base_url);
        recipients.extend(disclosure::brain_recipient(&a.brain));
        // Keep reading the socket while the user reads the question: the
        // brain's keepalive closed a session left unread for about 40 s
        // (public #2555). Nothing read here is acted on before the yes.
        if disclosure::unverified_screen(&created, &disclosure::env_base_url) {
            gate.check_fresh(&recipients, &mut output, &mut || c.keep_alive(KEEP_ALIVE_READ))?;
        } else {
            gate.check(&recipients, &mut output, &mut || c.keep_alive(KEEP_ALIVE_READ))?;
        }
    }
    // Consent may be cached; in that case no question drained the bar's
    // input. Do not start a capture once the bar has asked to stop.
    if ui.is_some_and(Ui::stop_before_task) {
        return Ok(());
    }
    let sent = c.capture_once()?;
    for line in log_lines("capture", c.log.drain(..)) {
        output(line);
    }
    if !sent {
        // A refused first capture (Private-mode plan or guard) used to leave
        // no trace: the run exited 0 with nothing on screen (#793).
        output("first capture sent no frame".into());
    }
    // A capture may take a while. Do not submit the request if Stop arrived
    // before it finished (a frame already sent cannot be recalled).
    if ui.is_some_and(Ui::stop_before_task) {
        return Ok(());
    }
    c.send_text(text)?;
    let start = Instant::now();
    let outcome = wait_for_task(&mut c, Duration::from_secs(a.seconds), || start.elapsed(), ui);
    // Exit: let go of anything the agent still holds (the Drop does it too,
    // for error paths; this one reports what was released).
    let released = c.release_input();
    for r in &c.results {
        output(format!(
            "{} ok={} {}",
            r.cmd_id,
            r.ok,
            r.error.as_deref().unwrap_or_default()
        ));
    }
    for s in &c.said {
        output(format!("say: {s}"));
    }
    if c.stopped() {
        let by_window = ui.is_some_and(Ui::stopped);
        output(
            if by_window {
                "stopped: from the window"
            } else {
                STOPPED_BY_ESC
            }
            .into(),
        );
    }
    if !released.is_empty() {
        output(format!("released: {}", released.join(", ")));
    }
    // Windows Background input refusals, one hint per command (public #900).
    for hint in c.refusal_hints() {
        output(hint);
    }
    // The rest of the session log: capture refusals, brain errors,
    // confirmations and release failures (public #907, #806).
    for line in log_lines("log", c.log.drain(..)) {
        output(line);
    }
    outcome
}

/// How long one keepalive read waits while the consent question is open.
const KEEP_ALIVE_READ: Duration = Duration::from_millis(100);

/// How to set the model key the brain is missing. Only a plain variable name
/// is printed; anything else the brain reports becomes a generic name.
fn missing_key_fix(env: &str, platform: Option<&str>) -> String {
    let plain = !env.is_empty() && env.len() <= 128 && env.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_');
    let name = if plain { env } else { "the model API key" };
    if platform == Some("windows") || !plain {
        format!(
            "Missing model key. Set {name} in your user environment variables, then restart the brain and Freefall."
        )
    } else {
        format!(
            "Missing model key. Run export {name}=<your key>, then restart the brain and Freefall from that terminal."
        )
    }
}

/// Session log lines for the terminal, each with `prefix`. A run whose
/// target stays hidden logs the same refusal on every capture, so repeats
/// in a row print once with a count.
pub fn log_lines(prefix: &str, log: impl IntoIterator<Item = String>) -> Vec<String> {
    let mut runs: Vec<(String, usize)> = Vec::new();
    for line in log {
        match runs.last_mut() {
            Some((last, n)) if *last == line => *n += 1,
            _ => runs.push((line, 1)),
        }
    }
    runs.into_iter()
        .map(|(line, n)| match n {
            1 => format!("{prefix}: {line}"),
            n => format!("{prefix}: {line} (x{n})"),
        })
        .collect()
}

/// Answer the brain until the task ends. `Ok` when it is done or the user
/// pressed Esc twice (their own stop, reported as a line); an error when the
/// brain stopped it or `budget` ran out. Polls take the remaining budget, so a
/// huge `--seconds` never overflows an `Instant`. While a question is open the
/// task is paused: the time does not count, and no screen is captured or sent.
fn wait_for_task<T: Transport>(
    c: &mut Client<T>,
    budget: Duration,
    mut elapsed: impl FnMut() -> Duration,
    ui: Option<&Ui>,
) -> Result<(), String> {
    let mut last_frame = Duration::ZERO;
    let mut budget = budget;
    let mut ui_task = None;
    loop {
        let began = elapsed();
        let paused = c.question().is_some();
        let remaining = budget.saturating_sub(began);
        if remaining.is_zero() {
            break;
        }
        c.poll_user()?;
        if c.stopped() {
            return Ok(());
        }
        // A queued Stop must win against the next acting brain event,
        // including one arriving during the OS user-event poll above.
        if let Some(ui) = ui {
            ui.sync_replies(c)?;
            if c.stopped() {
                return Ok(());
            }
        }
        let event = c.pump(remaining.min(Duration::from_millis(100)))?;
        if let Some(ui) = ui {
            ui.sync(c, event.as_ref())?;
        }
        if c.stopped() {
            return Ok(()); // Esc twice while a batch ran
        }
        match event {
            Some(BrainEvent::TaskUpdated(t)) => {
                // A bar run is for one user task, not every task the model
                // adds. Keep the legacy origin-less event behavior until
                // a user task is identified. An unrelated terminal event
                // must never end the bar's current request.
                if ui.is_some() && t.state == "active" && t.origin.as_deref() == Some("user") {
                    ui_task.get_or_insert_with(|| t.task_id.clone());
                }
                if (ui.is_none() || t.origin.as_deref() != Some("model"))
                    && ui_task.as_ref().is_none_or(|id| id == &t.task_id)
                {
                    match t.state.as_str() {
                        "done" => return Ok(()),
                        "stopped" => return Err("task stopped".into()),
                        _ => {}
                    }
                }
            }
            // The brain refused the request before any task existed: no task
            // will ever end, so stop now with its words instead of waiting
            // out --seconds and saying "timed out".
            Some(BrainEvent::Error(e)) if REFUSED_REQUEST.contains(&e.code.as_str()) => return Err(e.message),
            _ => {}
        }
        // A read can cross both the refresh interval and the task timeout.
        let now = elapsed();
        if paused {
            budget = budget.saturating_add(now.saturating_sub(began));
        }
        if now >= budget {
            break;
        }
        if c.question().is_some() {
            continue;
        }
        if now.saturating_sub(last_frame) >= Duration::from_secs(1) {
            c.capture_once()?;
            last_frame = elapsed();
        }
    }
    Err(TASK_TIMEOUT.into())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn log_lines_prefix_each_line_and_count_repeats() {
        // public #907: a hidden Private-mode target logs one refusal per
        // capture; the exit print says it once with a count.
        let log = [
            "no frame: NoTargetWindow",
            "no frame: NoTargetWindow",
            "brain error x: y",
            "no frame: NoTargetWindow",
        ];
        assert_eq!(
            log_lines("log", log.map(String::from)),
            [
                "log: no frame: NoTargetWindow (x2)",
                "log: brain error x: y",
                "log: no frame: NoTargetWindow",
            ]
        );
        assert!(log_lines("capture", Vec::new()).is_empty());
    }

    #[test]
    fn a_session_with_an_owner_token_needs_the_brains_matching_proof() {
        use crate::protocol::{encode, ev};
        use crate::transport::{Incoming, mem_pair};
        use serde_json::{Value, json};

        let token = "k".repeat(64);
        // `answer`: what the brain puts in owner_proof for the nonce it got.
        let start = |answer: fn(&str, &str) -> Option<String>| {
            let (transport, mut brain) = mem_pair();
            let brain_token = token.clone();
            let brain_side = std::thread::spawn(move || {
                let Ok(Some(Incoming::Text(create))) = brain.recv(Duration::from_secs(5)) else {
                    panic!("no session.create");
                };
                let create: Value = serde_json::from_str(&create).unwrap();
                let data = &create["data"];
                let nonce = data["owner_nonce"].as_str().unwrap().to_string();
                assert_eq!(nonce.len(), 64);
                assert_eq!(
                    data["owner_proof"].as_str().unwrap(),
                    owner::proof(&brain_token, owner::Role::App, &nonce),
                    "the client proves the token, never sends it"
                );
                assert!(!create.to_string().contains(&brain_token));
                let mut created = json!({"session": "s_1", "brain": "test"});
                if let Some(p) = answer(&brain_token, &nonce) {
                    created["owner_proof"] = p.into();
                }
                brain
                    .send_text(encode(ev::SESSION_CREATED, Some("s_1"), 0.0, 1, &created))
                    .unwrap();
            });
            let mut cfg = ClientConfig::new("test");
            cfg.owner_token = Some(token.clone());
            let mut c = Client::new(cfg, transport, fakes::backends(None).0);
            let result = c.start(Duration::from_secs(5)).map(|_| ());
            brain_side.join().unwrap();
            result
        };
        assert_eq!(start(|t, n| Some(owner::proof(t, owner::Role::Brain, n))), Ok(()));
        let not_ours = Err(crate::session::NOT_OURS.to_string());
        assert_eq!(start(|_, _| None), not_ours, "a brain without the token");
        // The app's proof sent back (a replay) is not the brain's.
        assert_eq!(start(|t, n| Some(owner::proof(t, owner::Role::App, n))), not_ours);
    }

    #[test]
    fn nothing_the_brain_sends_before_its_proof_is_acted_on() {
        use crate::protocol::{encode, ev};
        use crate::transport::{Incoming, mem_pair};
        use serde_json::{Value, json};

        let token = "k".repeat(64);
        let (transport, mut brain) = mem_pair();
        let brain_token = token.clone();
        let brain_side = std::thread::spawn(move || {
            let Ok(Some(Incoming::Text(create))) = brain.recv(Duration::from_secs(5)) else {
                panic!("no session.create");
            };
            let create: Value = serde_json::from_str(&create).unwrap();
            let nonce = create["data"]["owner_nonce"].as_str().unwrap().to_string();
            // Before session.created: a click, an element query and a
            // confirmation. A brain that is not ours must not get any of them run.
            let click = json!({"cmds": [{"cmd_id": "c_1", "line": "click 10 10", "mode": "background"}]});
            brain
                .send_text(encode(ev::COMMANDS, Some("s_1"), 0.0, 1, &click))
                .unwrap();
            let query = json!({"query_id": "q_1"});
            brain
                .send_text(encode(ev::AX_QUERY, Some("s_1"), 0.0, 2, &query))
                .unwrap();
            let confirm = json!({"confirm_id": "k_1", "summary": "send it", "countdown_s": 5.0});
            brain
                .send_text(encode(ev::CONFIRM_REQUEST, Some("s_1"), 0.0, 3, &confirm))
                .unwrap();
            let proof = owner::proof(&brain_token, owner::Role::Brain, &nonce);
            let created = json!({"session": "s_1", "brain": "test", "owner_proof": proof});
            brain
                .send_text(encode(ev::SESSION_CREATED, Some("s_1"), 0.0, 4, &created))
                .unwrap();
            // Everything the client sent after its session.create.
            let mut sent = Vec::new();
            while let Ok(Some(Incoming::Text(t))) = brain.recv(Duration::from_millis(300)) {
                sent.push(t);
            }
            sent
        });
        let (backends, h) = fakes::backends(Some(FAKE_TARGET));
        let mut cfg = ClientConfig::new("test");
        cfg.owner_token = Some(token);
        cfg.mode = Mode::Background;
        cfg.confirm = crate::safety::ConfirmPolicy::Approve;
        let mut c = Client::new(cfg, transport, backends);
        let created = c.start(Duration::from_secs(5)).unwrap();
        assert_eq!(created.session, "s_1");
        drop(c);
        let sent = brain_side.join().unwrap();
        assert!(sent.is_empty(), "nothing went back to the brain: {sent:?}");
        assert!(h.posted.borrow().is_empty(), "no input was posted");
        assert!(h.ax_reads.borrow().is_empty(), "no element table was read");
    }

    #[test]
    fn a_brain_that_serves_another_freefall_is_named_plainly() {
        use crate::session::ANOTHER_FREEFALL;
        assert_eq!(exit_code(Err(ANOTHER_FREEFALL.into())), ANOTHER_FREEFALL_EXIT);
        assert_eq!(exit_code(Err("cannot reach the brain: refused".into())), 1);
    }

    fn s(v: &[&str]) -> Vec<String> {
        v.iter().map(|x| x.to_string()).collect()
    }

    /// What a stub brain received: frames, and the kinds of text messages.
    struct Received {
        frames: usize,
        kinds: Vec<String>,
    }

    /// A WebSocket brain on a free loopback port that answers
    /// `session.created` with `created` and ends any task at once.
    fn stub_brain(created: serde_json::Value) -> (String, std::thread::JoinHandle<Received>) {
        stub_brain_with_early(created, Vec::new())
    }

    fn stub_brain_with_early(
        created: serde_json::Value,
        early: Vec<(&'static str, serde_json::Value)>,
    ) -> (String, std::thread::JoinHandle<Received>) {
        use crate::protocol::{encode, ev};
        use tungstenite::Message;

        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("ws://{}/v1/session", listener.local_addr().unwrap());
        let handle = std::thread::spawn(move || {
            let (stream, _) = listener.accept().unwrap();
            stream.set_read_timeout(Some(Duration::from_secs(10))).unwrap();
            let mut ws = tungstenite::accept(stream).unwrap();
            let mut got = Received {
                frames: 0,
                kinds: Vec::new(),
            };
            while let Ok(msg) = ws.read() {
                match msg {
                    Message::Binary(_) => got.frames += 1,
                    Message::Text(text) => {
                        let v: serde_json::Value = serde_json::from_str(&text).unwrap();
                        let kind = v["type"].as_str().unwrap_or_default().to_string();
                        let reply = match kind.as_str() {
                            ev::SESSION_CREATE => {
                                for (i, (kind, data)) in early.iter().enumerate() {
                                    ws.send(Message::text(encode(kind, Some("s_1"), 0.0, i as u64 + 1, data)))
                                        .unwrap();
                                }
                                Some(encode(
                                    ev::SESSION_CREATED,
                                    Some("s_1"),
                                    0.0,
                                    early.len() as u64 + 1,
                                    &created,
                                ))
                            }
                            ev::INPUT_TEXT_APPEND => {
                                let task = serde_json::json!({"task_id": 1, "state": "done", "title": "t"});
                                Some(encode(ev::TASK_UPDATED, Some("s_1"), 1.0, 2, &task))
                            }
                            _ => None,
                        };
                        got.kinds.push(kind);
                        if let Some(reply) = reply {
                            ws.send(Message::text(reply)).unwrap();
                        }
                    }
                    Message::Close(_) => break,
                    _ => {}
                }
            }
            got
        });
        (url, handle)
    }

    fn anthropic_brain() -> serde_json::Value {
        serde_json::json!({
            "session": "s_1", "brain": "freefall/0.2",
            "provider": "anthropic:claude-sonnet-5", "decider": "local", "stt": "off", "voice_local": false
        })
    }

    /// The hooks of a real run, with a consent gate that answers `answers`
    /// in order and records each question.
    fn real_hooks(
        path: &std::path::Path,
        answers: &[Option<&str>],
    ) -> (RunHooks, std::rc::Rc<std::cell::RefCell<Vec<String>>>) {
        let asked = std::rc::Rc::new(std::cell::RefCell::new(Vec::new()));
        let log = asked.clone();
        let mut answers: Vec<Option<String>> = answers.iter().rev().map(|a| a.map(String::from)).collect();
        let gate = consent::Gate::new(
            Some(path.to_path_buf()),
            false,
            Box::new(move |q: &str, _idle: &mut dyn FnMut()| {
                log.borrow_mut().push(q.to_string());
                answers.pop().flatten()
            }),
        );
        let hooks = RunHooks {
            consent: Some(gate),
            ..RunHooks::fake()
        };
        (hooks, asked)
    }

    fn consent_file(name: &str) -> std::path::PathBuf {
        let dir = std::env::temp_dir().join(format!("freefall-runner-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        dir.join(consent::FILE)
    }

    #[test]
    fn a_bare_launch_connects_and_sends_no_frame() {
        // The Linux menu entry runs `freefall` with no arguments: it used to
        // send one full-screen frame before looking at --text.
        let (url, brain) = stub_brain(anthropic_brain());
        let a = parse_args(&s(&["--brain", &url])).unwrap();
        let path = consent_file("bare");
        let (hooks, asked) = real_hooks(&path, &[]);
        let mut out = Vec::new();
        run_with_output("test", &a, fakes::backends(None).0, hooks, |l| out.push(l)).unwrap();
        let got = brain.join().unwrap();
        assert_eq!(got.frames, 0, "{out:?}");
        assert_eq!(got.kinds, [crate::protocol::ev::SESSION_CREATE]);
        assert!(
            out.iter().any(|l| l.starts_with("connected, no screen sent")),
            "{out:?}"
        );
        assert!(asked.borrow().is_empty(), "nothing to consent to");
    }

    #[test]
    fn denying_screen_consent_cannot_be_preceded_by_unverified_brain_input() {
        use crate::protocol::ev;
        use serde_json::json;
        let (url, brain) = stub_brain_with_early(
            anthropic_brain(),
            vec![
                (
                    ev::COMMANDS,
                    json!({"cmds":[{"cmd_id":"early", "line":"press f1", "mode":"background"}]}),
                ),
                (ev::AX_QUERY, json!({"query_id":"early-query"})),
                (
                    ev::CONFIRM_REQUEST,
                    json!({"confirm_id":"early-ask", "summary":"fixture", "countdown_s":10}),
                ),
            ],
        );
        let a = parse_args(&s(&[
            "--brain",
            &url,
            "--mode",
            "background",
            "--private",
            "Fixture",
            "--text",
            "fixture",
        ]))
        .unwrap();
        let path = consent_file("early-unverified");
        let (hooks, asked) = real_hooks(&path, &[Some("n")]);
        let (backends, h) = fakes::backends(Some(FAKE_TARGET));
        let err = run_with_output("freefall-windows/0.3", &a, backends, hooks, |_| {}).unwrap_err();
        let got = brain.join().unwrap();
        assert_eq!(err, "no screen sent: you did not accept");
        assert_eq!(got.frames, 0);
        assert!(
            h.posted.borrow().is_empty(),
            "the early keyless command must never post input"
        );
        assert!(h.ax_reads.borrow().is_empty());
        assert_eq!(got.kinds, [ev::SESSION_CREATE], "no pre-session replies or task text");
        assert_eq!(asked.borrow().len(), 1);
        assert!(!path.exists());
    }

    #[test]
    fn a_real_run_names_the_recipients_and_waits_for_a_yes_before_the_first_frame() {
        let path = consent_file("ask");
        let args = |url: &str| parse_args(&s(&["--brain", url, "--text", "hi", "--seconds", "5"])).unwrap();

        // No one answers (no terminal): no frame, no request.
        let (url, brain) = stub_brain(anthropic_brain());
        let (hooks, asked) = real_hooks(&path, &[None]);
        let err = run_with_output("test", &args(&url), fakes::backends(None).0, hooks, |_| {}).unwrap_err();
        let got = brain.join().unwrap();
        assert!(err.starts_with("no screen sent"), "{err}");
        assert_eq!(got.frames, 0);
        assert_eq!(got.kinds, [crate::protocol::ev::SESSION_CREATE]);
        assert!(asked.borrow()[0].contains("to Anthropic"), "{:?}", asked.borrow());
        assert!(!path.exists());

        // Enter: the frame and the request go out, and the yes is kept.
        let (url, brain) = stub_brain(anthropic_brain());
        let (hooks, _) = real_hooks(&path, &[Some("\n")]);
        let mut out = Vec::new();
        run_with_output("test", &args(&url), fakes::backends(None).0, hooks, |l| out.push(l)).unwrap();
        let got = brain.join().unwrap();
        assert!(got.frames >= 1, "{out:?}");
        assert!(out.contains(&"consent: accepted for Anthropic".to_string()), "{out:?}");

        // The same named (hosted) recipients on the next run: no question,
        // even when the new brain explicitly reports that screen is nonlocal.
        let mut same = anthropic_brain();
        same["screen_local"] = false.into();
        let (url, brain) = stub_brain(same);
        let (hooks, asked) = real_hooks(&path, &[]);
        run_with_output("test", &args(&url), fakes::backends(None).0, hooks, |_| {}).unwrap();
        assert!(brain.join().unwrap().frames >= 1);
        assert!(asked.borrow().is_empty());

        // A hosted safety check adds OpenAI: ask again before any frame.
        let mut more = anthropic_brain();
        more["decider"] = "openai:gpt-6-luna".into();
        let (url, brain) = stub_brain(more);
        let (hooks, asked) = real_hooks(&path, &[Some("n\n")]);
        let err = run_with_output("test", &args(&url), fakes::backends(None).0, hooks, |_| {}).unwrap_err();
        assert_eq!(err, "no screen sent: you did not accept");
        assert_eq!(brain.join().unwrap().frames, 0);
        assert!(asked.borrow()[0].contains("OpenAI is new"), "{:?}", asked.borrow());
        let _ = std::fs::remove_dir_all(path.parent().unwrap());
    }

    #[test]
    fn bar_stop_before_first_capture_never_submits_a_task() {
        use crate::protocol::ev;
        use crate::ui::Reply;
        use std::sync::mpsc::channel;

        let args = |url: &str| parse_args(&s(&["--brain", url, "--text", "fixture", "--seconds", "5"])).unwrap();
        let path = consent_file("stop-before-capture");

        // A previous run accepted these recipients. The new bar run must
        // still respect Stop, even when no consent prompt will be shown.
        let (url, brain) = stub_brain(anthropic_brain());
        let (hooks, _) = real_hooks(&path, &[Some("y")]);
        run_with_output(
            "freefall-windows/0.3",
            &args(&url),
            fakes::backends(None).0,
            hooks,
            |_| {},
        )
        .unwrap();
        assert!(brain.join().unwrap().frames > 0);

        for (at, disconnect) in [
            ("session ", false),
            ("session ", true),
            ("consent: accepted on an earlier run", false),
            ("consent: accepted on an earlier run", true),
        ] {
            let (url, brain) = stub_brain(anthropic_brain());
            let (hooks, asked) = real_hooks(&path, &[]);
            let (tx, rx) = channel();
            let mut tx = Some(tx);
            let ui = Ui::new(Box::new(std::io::sink()), rx);
            let (backends, h) = fakes::backends(None);
            let mut stopped = false;
            run_with_ui(
                "freefall-windows/0.3",
                &args(&url),
                backends,
                hooks,
                |line| {
                    if line.starts_with(at) && !stopped {
                        if disconnect {
                            drop(tx.take());
                        } else {
                            tx.as_ref().unwrap().send(Reply::Stop).unwrap();
                        }
                        stopped = true;
                    }
                },
                Some(&ui),
            )
            .unwrap();

            assert!(stopped && ui.stopped(), "bar's Stop is observed");
            let got = brain.join().unwrap();
            assert_eq!(
                got.frames, 0,
                "Stop/EOF before first capture must send no frame: {at}, disconnect={disconnect}"
            );
            assert_eq!(got.kinds, [ev::SESSION_CREATE], "no task was submitted");
            assert_eq!(*h.grabs.borrow(), 0);
            assert!(h.posted.borrow().is_empty());
            assert!(asked.borrow().is_empty(), "cached consent needs no new question");
        }
        let _ = std::fs::remove_dir_all(path.parent().unwrap());
    }

    #[test]
    fn brain_reported_nonlocal_screen_needs_fresh_consent_before_capture() {
        check_screen_consent("ollama:fixture", "screen-local-contradiction");
    }

    #[test]
    fn unnamed_compatible_server_needs_fresh_consent_before_capture() {
        check_screen_consent("openai-compatible:fixture", "unnamed-compatible");
    }

    fn check_screen_consent(provider: &str, test_name: &str) {
        let path = consent_file(test_name);
        let args = |url: &str| parse_args(&s(&["--brain", url, "--text", "hi", "--seconds", "5"])).unwrap();
        let mut local = anthropic_brain();
        local["provider"] = provider.into();
        local["screen_local"] = true.into();
        let (url, brain) = stub_brain(local.clone());
        let (hooks, _) = real_hooks(&path, &[Some("y")]);
        run_with_output("test", &args(&url), fakes::backends(None).0, hooks, |_| {}).unwrap();
        assert!(brain.join().unwrap().frames >= 1);
        let remembered = std::fs::read(&path).unwrap();

        // Same model names, but this brain explicitly cannot promise a local
        // screen. The already accepted empty recipient set is not sufficient.
        local["screen_local"] = false.into();
        let (url, brain) = stub_brain(local.clone());
        let (hooks, asked) = real_hooks(&path, &[Some("n")]);
        let mut out = Vec::new();
        let refused = run_with_output("test", &args(&url), fakes::backends(None).0, hooks, |l| out.push(l));
        let got = brain.join().unwrap();
        assert_eq!(got.frames, 0, "nonlocal screen sent without fresh consent: {out:?}");
        assert_eq!(refused.unwrap_err(), "no screen sent: you did not accept");
        assert_eq!(got.kinds, [crate::protocol::ev::SESSION_CREATE]);
        assert!(asked.borrow()[0].contains("screen recipient not verified"));
        assert!(out.iter().all(|l| !l.starts_with("hosted services: none")));
        assert_eq!(std::fs::read(&path).unwrap(), remembered);

        // Even a yes in this unresolved run must not authorize a later run
        // whose unnamed destination could have changed.
        let (url, brain) = stub_brain(local.clone());
        let (hooks, _) = real_hooks(&path, &[Some("y")]);
        run_with_output("test", &args(&url), fakes::backends(None).0, hooks, |_| {}).unwrap();
        assert!(brain.join().unwrap().frames >= 1);
        assert_eq!(std::fs::read(&path).unwrap(), remembered);

        let (url, brain) = stub_brain(local);
        let (hooks, asked) = real_hooks(&path, &[Some("n")]);
        assert!(run_with_output("test", &args(&url), fakes::backends(None).0, hooks, |_| {}).is_err());
        assert_eq!(brain.join().unwrap().frames, 0);
        assert_eq!(asked.borrow().len(), 1);
        let _ = std::fs::remove_dir_all(path.parent().unwrap());
    }

    /// What [`ping_brain`] saw.
    struct Pinged {
        frames: usize,
        pings: usize,
        pongs: usize,
        /// A ping went unanswered past the brain's timeout, and it closed.
        timed_out: bool,
    }

    /// How often [`ping_brain`] pings, and how long it waits for each pong.
    const PING_EVERY: Duration = Duration::from_millis(200);
    const PONG_WITHIN: Duration = Duration::from_secs(1);

    /// A brain that, like the Python brain's websockets keepalive (a ping
    /// every 20 s, closed when no pong comes within 20 s), pings every
    /// PING_EVERY once the session exists and closes the session with 1011
    /// when a pong takes longer than PONG_WITHIN. It answers like
    /// [`stub_brain`].
    fn ping_brain(created: serde_json::Value) -> (String, std::thread::JoinHandle<Pinged>) {
        use crate::protocol::{encode, ev};
        use tungstenite::Message;
        use tungstenite::protocol::CloseFrame;
        use tungstenite::protocol::frame::coding::CloseCode;

        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("ws://{}/v1/session", listener.local_addr().unwrap());
        let handle = std::thread::spawn(move || {
            let (stream, _) = listener.accept().unwrap();
            let mut ws = tungstenite::accept(stream).unwrap();
            // Non-blocking, never a read timeout (see transport.rs on Windows).
            ws.get_mut().set_nonblocking(true).unwrap();
            let mut got = Pinged {
                frames: 0,
                pings: 0,
                pongs: 0,
                timed_out: false,
            };
            let mut live = false;
            let mut outstanding: Option<Instant> = None;
            let mut last_ping: Option<Instant> = None;
            let end = Instant::now() + Duration::from_secs(20);
            while Instant::now() < end {
                match ws.read() {
                    Ok(Message::Binary(_)) => got.frames += 1,
                    Ok(Message::Pong(_)) => {
                        got.pongs += 1;
                        outstanding = None;
                    }
                    Ok(Message::Text(text)) => {
                        let v: serde_json::Value = serde_json::from_str(&text).unwrap();
                        let reply = match v["type"].as_str().unwrap_or_default() {
                            ev::SESSION_CREATE => {
                                live = true;
                                Some(encode(ev::SESSION_CREATED, Some("s_1"), 0.0, 1, &created))
                            }
                            ev::INPUT_TEXT_APPEND => {
                                let task = serde_json::json!({"task_id": 1, "state": "done", "title": "t"});
                                Some(encode(ev::TASK_UPDATED, Some("s_1"), 1.0, 2, &task))
                            }
                            _ => None,
                        };
                        if let Some(reply) = reply {
                            let _ = ws.send(Message::text(reply));
                        }
                    }
                    Ok(Message::Close(_)) => break,
                    Ok(_) => {}
                    Err(tungstenite::Error::Io(e)) if e.kind() == std::io::ErrorKind::WouldBlock => {
                        // Nothing left to read right now: only here can a
                        // ping count as unanswered (a pong already waiting
                        // on the socket is read first, however slow this
                        // thread was scheduled).
                        if live && outstanding.is_some_and(|sent| sent.elapsed() > PONG_WITHIN) {
                            got.timed_out = true;
                            let _ = ws.close(Some(CloseFrame {
                                code: CloseCode::Error,
                                reason: "keepalive ping timeout".into(),
                            }));
                            let _ = ws.flush();
                            break;
                        }
                        std::thread::sleep(Duration::from_millis(5));
                    }
                    Err(_) => break,
                }
                if !live {
                    continue;
                }
                if outstanding.is_none() && last_ping.is_none_or(|t| t.elapsed() >= PING_EVERY) {
                    let _ = ws.send(Message::Ping(Vec::new().into()));
                    got.pings += 1;
                    outstanding = Some(Instant::now());
                    last_ping = outstanding;
                }
            }
            got
        });
        (url, handle)
    }

    #[test]
    fn pings_during_a_long_consent_question_keep_the_session_open() {
        // public #2555: on Windows and Linux the session dropped with a
        // keepalive timeout while the consent question waited on stdin
        // (about 40 s, the brain's 20 s ping plus 20 s timeout). Here the
        // user takes 4 s, four times the stub brain's 1 s timeout.
        let path = consent_file("keepalive");
        let (url, brain) = ping_brain(anthropic_brain());
        let a = parse_args(&s(&["--brain", &url, "--text", "hi", "--seconds", "5"])).unwrap();
        let gate = consent::Gate::new(
            Some(path.clone()),
            false,
            Box::new(|_q: &str, idle: &mut dyn FnMut()| {
                let until = Instant::now() + 4 * PONG_WITHIN;
                while Instant::now() < until {
                    idle();
                    std::thread::sleep(Duration::from_millis(5));
                }
                Some("\n".into())
            }),
        );
        let hooks = RunHooks {
            consent: Some(gate),
            ..RunHooks::fake()
        };
        let mut out = Vec::new();
        let result = run_with_output("freefall-windows/0.2", &a, fakes::backends(None).0, hooks, |l| {
            out.push(l)
        });
        let got = brain.join().unwrap();
        let _ = std::fs::remove_dir_all(path.parent().unwrap());
        assert_eq!(result, Ok(()), "{out:?}");
        assert!(!got.timed_out, "a ping went unanswered during the question: {out:?}");
        assert!(got.pings >= 5, "the brain pinged {} times", got.pings);
        assert!(
            got.pongs + 1 >= got.pings,
            "{} pongs for {} pings",
            got.pongs,
            got.pings
        );
        assert!(got.frames >= 1, "the run went on after the yes: {out:?}");
        assert!(out.contains(&"consent: accepted for Anthropic".to_string()), "{out:?}");
    }

    #[test]
    fn nothing_read_during_the_consent_question_is_acted_on_before_the_yes() {
        // The keepalive reads only hold what arrives: a command sent while
        // the question is open must not run (nor any element table go out)
        // when the user says no.
        use crate::protocol::{encode, ev};
        use crate::transport::{Incoming, mem_pair};
        use serde_json::json;

        let (transport, mut brain) = mem_pair();
        let (backends, h) = fakes::backends(Some(FAKE_TARGET));
        let mut cfg = ClientConfig::new("freefall-windows/0.2");
        cfg.mode = Mode::Background;
        cfg.scope = CaptureScope::Private {
            display: 1,
            binding: FAKE_TARGET,
            name: "Fixture".into(),
        };
        let mut c = Client::new(cfg, transport, backends);
        let created = json!({"session": "s_1", "brain": "test"});
        brain
            .send_text(encode(ev::SESSION_CREATED, Some("s_1"), 0.0, 1, &created))
            .unwrap();
        c.start(Duration::from_secs(1)).unwrap();
        let click = json!({"cmds": [{"cmd_id": "c_1", "line": "click 10 10", "mode": "background"}]});
        brain
            .send_text(encode(ev::COMMANDS, Some("s_1"), 0.0, 2, &click))
            .unwrap();
        brain
            .send_text(encode(ev::AX_QUERY, Some("s_1"), 0.0, 3, &json!({"query_id": "q_1"})))
            .unwrap();
        let path = consent_file("held");
        let mut gate = consent::Gate::new(
            Some(path.clone()),
            false,
            Box::new(|_q: &str, idle: &mut dyn FnMut()| {
                for _ in 0..5 {
                    idle();
                }
                Some("n\n".into())
            }),
        );
        let err = gate
            .check(&[], &mut |_| {}, &mut || c.keep_alive(Duration::from_millis(20)))
            .unwrap_err();
        assert_eq!(err, "no screen sent: you did not accept");
        assert!(h.posted.borrow().is_empty(), "no input was posted");
        assert!(h.ax_reads.borrow().is_empty(), "no element table was read");
        assert_eq!(*h.grabs.borrow(), 0);
        let sent: Vec<_> = std::iter::from_fn(|| brain.recv(Duration::from_millis(20)).ok().flatten())
            .filter(|m| !matches!(m, Incoming::Closed))
            .take(10)
            .collect();
        assert_eq!(sent.len(), 1, "only session.create went out: {sent:?}");
        // What was held is handed to the session loop in order, after a yes.
        assert!(matches!(c.pump(Duration::ZERO), Ok(Some(BrainEvent::Commands(_)))));
        assert!(matches!(c.pump(Duration::ZERO), Ok(Some(BrainEvent::AxQuery(_)))));
        let _ = std::fs::remove_dir_all(path.parent().unwrap());
    }

    #[test]
    fn a_missing_model_key_is_named_before_the_consent_question_and_the_run_goes_on() {
        // public #2555: with no key set, a run asked for consent and captured
        // the screen, and only then said the key was missing. The fix line
        // now comes first; the run goes on, since instant commands need no
        // key (found in review: an early exit broke them).
        for (client, fix) in [
            (
                "freefall-windows/0.2",
                "Missing model key. Set OPENROUTER_API_KEY in your user environment variables",
            ),
            (
                "freefall-linux/0.2",
                "Missing model key. Run export OPENROUTER_API_KEY=<your key>",
            ),
        ] {
            let mut created = anthropic_brain();
            created["missing_key_env"] = "OPENROUTER_API_KEY".into();
            let (url, brain) = stub_brain(created);
            let a = parse_args(&s(&["--brain", &url, "--text", "hi", "--seconds", "5"])).unwrap();
            let path = consent_file("missing-key");
            // One log for what is printed and when the question is asked.
            let seen = std::rc::Rc::new(std::cell::RefCell::new(Vec::<String>::new()));
            let asked = seen.clone();
            let gate = consent::Gate::new(
                Some(path.clone()),
                false,
                Box::new(move |_q: &str, _idle: &mut dyn FnMut()| {
                    asked.borrow_mut().push("QUESTION".into());
                    Some("\n".into())
                }),
            );
            let hooks = RunHooks {
                consent: Some(gate),
                ..RunHooks::fake()
            };
            let (backends, h) = fakes::backends(None);
            let printed = seen.clone();
            run_with_output(client, &a, backends, hooks, |l| printed.borrow_mut().push(l)).unwrap();
            let got = brain.join().unwrap();
            let seen = seen.borrow();
            let at = |want: &str| seen.iter().position(|l| l.starts_with(want));
            let fixed = at(fix).unwrap_or_else(|| panic!("{client}: no key fix in {seen:?}"));
            assert!(
                fixed < at("QUESTION").unwrap(),
                "{client}: before the question: {seen:?}"
            );
            assert_eq!(seen.iter().filter(|l| l.starts_with("Missing model key")).count(), 1);
            // The run went on: the frame and the request reached the brain.
            assert!(*h.grabs.borrow() >= 1 && got.frames >= 1, "{client}");
            assert!(got.kinds.iter().any(|k| k == crate::protocol::ev::INPUT_TEXT_APPEND));
            let _ = std::fs::remove_dir_all(path.parent().unwrap());
        }
        // A reported name that is not a plain variable name is never printed.
        assert!(!missing_key_fix("A B; rm", Some("linux")).contains("rm"));
        assert!(missing_key_fix("", Some("windows")).contains("the model API key"));
    }

    #[test]
    fn yes_is_a_flag() {
        assert!(parse_args(&s(&["--yes"])).unwrap().yes);
        assert!(!parse_args(&s(&[])).unwrap().yes);
    }

    #[test]
    fn a_refused_request_ends_at_once_with_the_brains_words() {
        use crate::protocol::{encode, ev};
        use crate::transport::mem_pair;
        use serde_json::json;

        let cases = [
            (
                "freefall-windows/0.2",
                "missing_key",
                "No key for OpenRouter. Run setx OPENROUTER_API_KEY <your key> in a terminal, then start Freefall again.",
            ),
            (
                "freefall-linux/0.2",
                "missing_key",
                "No key for OpenRouter. Run export OPENROUTER_API_KEY=<your key>, then start Freefall from that terminal.",
            ),
            (
                "freefall-linux/0.2",
                "dry_run_only",
                "The demo model only runs in dry run.",
            ),
            (
                "freefall-windows/0.2",
                "bad_config",
                "provider spec 'gemini' needs a model, e.g. gemini:<model>",
            ),
        ];
        for (client, code, message) in cases {
            let (transport, mut brain) = mem_pair();
            let mut c = Client::new(ClientConfig::new(client), transport, fakes::backends(None).0);
            let created = json!({"session": "s_1", "brain": "test"});
            brain
                .send_text(encode(ev::SESSION_CREATED, Some("s_1"), 0.0, 1, &created))
                .unwrap();
            c.start(Duration::from_secs(1)).unwrap();
            let error = json!({"code": code, "message": message});
            brain.send_text(encode(ev::ERROR, Some("s_1"), 1.0, 2, &error)).unwrap();
            // The clock stands still for a few reads: without the fix the
            // loop waits out the whole budget and says "timed out".
            let budget = Duration::from_secs(30);
            let mut clock = [0, 0, 0, 0].into_iter().map(Duration::from_secs);
            let outcome = wait_for_task(&mut c, budget, || clock.next().unwrap_or(budget), None);
            assert_eq!(outcome, Err(message.to_string()), "{client} {code}");
        }
    }

    #[test]
    fn refresh_only_while_the_task_is_pending() {
        use crate::protocol::{encode, ev};
        use crate::transport::mem_pair;
        use serde_json::json;

        let check = |states: &[&str], seconds, expected, frames| {
            let (transport, mut brain) = mem_pair();
            let (backends, h) = fakes::backends(Some(FAKE_TARGET));
            let mut cfg = ClientConfig::new("test");
            cfg.scope = CaptureScope::Private {
                display: 1,
                binding: FAKE_TARGET,
                name: "Fixture".into(),
            };
            let mut c = Client::new(cfg, transport, backends);
            let created = json!({"session": "s_1", "brain": "test"});
            brain
                .send_text(encode(ev::SESSION_CREATED, Some("s_1"), 0.0, 1, &created))
                .unwrap();
            c.start(Duration::from_secs(1)).unwrap();
            c.capture_once().unwrap();
            for (i, state) in states.iter().enumerate() {
                let task = json!({"task_id": 1, "state": state, "title": "test"});
                brain
                    .send_text(encode(ev::TASK_UPDATED, Some("s_1"), 1.0, i as u64 + 2, &task))
                    .unwrap();
            }
            // The first read reaches the one-second refresh boundary.
            let budget = Duration::from_secs(seconds);
            let mut clock = [0, 1, 1, 1].into_iter().map(Duration::from_secs);
            let outcome = wait_for_task(&mut c, budget, || clock.next().unwrap_or(budget), None);
            assert_eq!(outcome, expected);
            assert_eq!(*h.grabs.borrow(), frames);
            assert_eq!(h.ax_reads.borrow().len(), frames as usize);
        };
        check(&["done"], u64::MAX, Ok(()), 1);
        check(&["stopped"], 2, Err("task stopped".into()), 1);
        check(&["active"], 1, Err(TASK_TIMEOUT.into()), 1);
        check(&["active", "done"], 2, Ok(()), 2);
    }

    #[test]
    fn bar_stop_already_queued_wins_against_the_next_acting_batch() {
        use crate::protocol::{encode, ev};
        use crate::transport::mem_pair;
        use crate::ui::Reply;
        use serde_json::json;

        for during_poll in [false, true] {
            let (transport, mut brain) = mem_pair();
            let (backends, h) = fakes::backends(Some(FAKE_TARGET));
            let mut cfg = ClientConfig::new("freefall-windows/0.3");
            cfg.mode = Mode::Background;
            cfg.scope = CaptureScope::Private {
                display: 1,
                binding: FAKE_TARGET,
                name: "Fixture".into(),
            };
            let mut c = Client::new(cfg, transport, backends);
            brain
                .send_text(encode(
                    ev::SESSION_CREATED,
                    Some("s_1"),
                    0.0,
                    1,
                    &json!({"session":"s_1", "brain":"test"}),
                ))
                .unwrap();
            c.start(Duration::from_secs(1)).unwrap();
            c.capture_once().unwrap();
            c.send_text("fixture").unwrap();
            brain
                .send_text(encode(
                    ev::COMMANDS,
                    Some("s_1"),
                    1.0,
                    2,
                    &json!({"cmds":[{"cmd_id":"c_1","line":"click 10 10","mode":"background","frame_seq":1}]}),
                ))
                .unwrap();
            let (tx, rx) = std::sync::mpsc::channel();
            let ui = Ui::new(Box::new(std::io::sink()), rx);
            let _keep_sender = tx.clone();
            // Also cover Stop arriving during the OS user-event poll, before the
            // next brain event is read.
            if during_poll {
                let mut send = Some(tx);
                c.set_user_monitor(Box::new(move || {
                    if let Some(tx) = send.take() {
                        tx.send(Reply::Stop).unwrap();
                    }
                    Vec::new()
                }));
            } else {
                tx.send(Reply::Stop).unwrap();
            }
            let start = Instant::now();
            assert_eq!(
                wait_for_task(&mut c, Duration::from_secs(1), || start.elapsed(), Some(&ui)),
                Ok(())
            );
            assert!(ui.stopped() && c.stopped());
            assert!(
                h.posted.borrow().is_empty(),
                "Stop was queued before the acting batch was pumped (during_poll={during_poll})"
            );
        }
    }

    #[test]
    fn ui_waits_for_the_current_user_task_not_another_terminal_event() {
        use crate::protocol::{encode, ev};
        use crate::transport::mem_pair;
        use serde_json::json;

        for (other, current, expected) in [
            ("done", "stopped", Err("task stopped".to_string())),
            ("stopped", "done", Ok(())),
        ] {
            let (transport, mut brain) = mem_pair();
            let mut c = Client::new(ClientConfig::new("test"), transport, fakes::backends(None).0);
            let created = json!({"session": "s_1", "brain": "test", "task_outcome": true});
            brain
                .send_text(encode(ev::SESSION_CREATED, Some("s_1"), 0.0, 1, &created))
                .unwrap();
            c.start(Duration::from_secs(1)).unwrap();
            let (_send, receive) = std::sync::mpsc::channel();
            let ui = Ui::new(Box::new(Vec::<u8>::new()), receive);
            for (i, task) in [
                json!({"task_id": 1, "state": "active", "title": "current", "origin": "user"}),
                json!({"task_id": 2, "state": other, "title": "other", "origin": "model"}),
                json!({"task_id": 1, "state": current, "title": "current", "origin": "user"}),
            ]
            .iter()
            .enumerate()
            {
                brain
                    .send_text(encode(ev::TASK_UPDATED, Some("s_1"), 1.0, i as u64 + 2, task))
                    .unwrap();
            }
            let start = Instant::now();
            assert_eq!(
                wait_for_task(&mut c, Duration::from_secs(1), || start.elapsed(), Some(&ui)),
                expected
            );
        }
    }

    #[test]
    fn a_question_pauses_the_task_and_the_screen() {
        use crate::protocol::{encode, ev};
        use crate::transport::mem_pair;
        use serde_json::json;

        let (transport, mut brain) = mem_pair();
        let (backends, h) = fakes::backends(Some(FAKE_TARGET));
        let mut cfg = ClientConfig::new("test");
        cfg.confirm = ConfirmPolicy::Ask;
        let mut c = Client::new(cfg, transport, backends);
        let mut say = |kind, seq, data: serde_json::Value| {
            brain.send_text(encode(kind, Some("s_1"), 0.0, seq, &data)).unwrap();
        };
        say(ev::SESSION_CREATED, 1, json!({"session": "s_1", "brain": "test"}));
        c.start(Duration::from_secs(1)).unwrap();
        let ask = json!({"confirm_id": "k", "cmd_id": "c", "summary": "x", "countdown_s": 1805.0});
        say(ev::CONFIRM_REQUEST, 2, ask);
        c.pump(Duration::from_secs(1)).unwrap();
        assert!(c.question().is_some());
        // Ten minutes go by with a budget of five seconds: still waiting, no screen sent.
        say(ev::SAY, 3, json!({"text": "one"}));
        say(ev::SAY, 4, json!({"text": "two"}));
        say(
            ev::TASK_UPDATED,
            5,
            json!({"task_id": 1, "state": "done", "title": "t"}),
        );
        let mut clock = [0, 300, 300, 600, 600].into_iter().map(Duration::from_secs);
        let budget = Duration::from_secs(5);
        assert_eq!(wait_for_task(&mut c, budget, || clock.next().unwrap(), None), Ok(()));
        assert_eq!(*h.grabs.borrow(), 0);
    }

    #[test]
    fn linux_and_windows_start_private_mode_on_the_apps_display() {
        let platform = |name: &str| ClientConfig::new(name).platform;
        assert!(picks_private_display(platform("freefall-linux/0.2.0").as_deref()));
        assert!(picks_private_display(platform("freefall-windows/0.2.0").as_deref()));
        assert!(!picks_private_display(platform("freefall-macos/0.2.0").as_deref()));
        assert!(!picks_private_display(None));
    }

    #[test]
    fn linux_private_mode_starts_on_display_one_while_no_window_is_painted() {
        let app = TargetBinding {
            pid: 4242,
            start_time: 7,
        };
        let display = |id, x| DisplayInfo {
            id,
            width_pt: 1280.0,
            height_pt: 800.0,
            scale: 1.0,
            origin: [x, 0.0],
        };
        let displays = [display(1, 0.0), display(2, 1280.0)];
        let on_second = [1400.0, 50.0, 400.0, 300.0];
        // X11 at startup: the window is tracked but not painted yet.
        let unpainted = [WindowInfo {
            owner: app,
            rect: on_second,
            on_screen: false,
        }];
        assert_eq!(
            startup_private_display(Some("linux"), app, &displays, &unpainted),
            Some(1)
        );
        assert_eq!(startup_private_display(Some("linux"), app, &displays, &[]), Some(1));
        // Windows still refuses a target with no visible window.
        assert_eq!(
            startup_private_display(Some("windows"), app, &displays, &unpainted),
            None
        );
        // A window that is on screen picks its display, as before.
        let painted = [WindowInfo {
            owner: app,
            rect: on_second,
            on_screen: true,
        }];
        assert_eq!(
            startup_private_display(Some("linux"), app, &displays, &painted),
            Some(2)
        );
        assert_eq!(
            startup_private_display(Some("windows"), app, &displays, &painted),
            Some(2)
        );
    }

    #[test]
    fn dry_run_is_the_default_and_drive_is_refused() {
        let a = parse_args(&s(&["--fake", "--text", "hi"])).unwrap();
        assert_eq!(
            (a.mode, a.fake, a.brain.as_str()),
            (Mode::DryRun, true, DEFAULT_BRAIN_URL)
        );
        assert!(parse_args(&s(&["--text", "  "])).is_err());
        assert!(parse_args(&s(&["--mode", "drive"])).is_err());
        assert_eq!(parse_window_args(&s(&["--mode", "drive"])).unwrap().mode, Mode::Drive);
        assert!(
            parse_args(&s(&["--mode", "background"]))
                .unwrap_err()
                .contains("--private"),
            "full screen binds no app, so background could never act"
        );
        for mode in ["dry-run", "guide"] {
            assert!(parse_args(&s(&["--mode", mode])).is_ok(), "{mode} needs no --private");
        }
        assert!(parse_args(&s(&["--mode"])).is_err());
        assert!(parse_args(&s(&["--bogus"])).is_err());
        assert_eq!(
            parse_args(&s(&["--mode", "background", "--private", "FixtureApp"]))
                .unwrap()
                .private
                .as_deref(),
            Some("FixtureApp")
        );
    }
}
