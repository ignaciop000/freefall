//! The client against the real Python brain with the scripted fake model
//! (`fake:demo`), over a loopback WebSocket. Fake OS backends: nothing on
//! this machine is captured or touched.
//!
//! Runs when FREEFALL_PYTHON points at a Python with the brain installed
//! (`make test-clients` sets it); skipped otherwise.

use std::io::{BufRead, BufReader};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

use freefall_client_core::fakes;
use freefall_client_core::privacy::{AxNode, CaptureScope, TargetBinding};
use freefall_client_core::protocol::{BrainEvent, Mode};
use freefall_client_core::safety::ConfirmPolicy;
use freefall_client_core::transport::WsTransport;
use freefall_client_core::{Client, ClientConfig};

const APP: TargetBinding = TargetBinding {
    pid: 4242,
    start_time: 1,
};

struct FakeBrain {
    child: Child,
    url: String,
}

impl Drop for FakeBrain {
    fn drop(&mut self) {
        drop(self.child.stdin.take()); // the script exits when stdin closes
        let deadline = Instant::now() + Duration::from_secs(3);
        while Instant::now() < deadline {
            if let Ok(Some(_)) = self.child.try_wait() {
                return;
            }
            std::thread::sleep(Duration::from_millis(20));
        }
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn repo() -> PathBuf {
    // No canonicalize: on Windows it yields a \\?\ path some tools reject.
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("..").join("..")
}

fn brain() -> Option<FakeBrain> {
    brain_with_token(None)
}

/// The fake brain, started with `token` as its owner token (as a launcher does).
fn brain_with_token(token: Option<&str>) -> Option<FakeBrain> {
    brain_with_fixture(token, None)
}

fn brain_with_fixture(token: Option<&str>, clipboard: Option<&str>) -> Option<FakeBrain> {
    let Ok(python) = std::env::var("FREEFALL_PYTHON") else {
        eprintln!("skipped: set FREEFALL_PYTHON to a Python with the brain installed");
        return None;
    };
    let root = repo();
    let data = root.join(".scratch/fake-brain");
    std::fs::create_dir_all(&data).unwrap();
    let mut command = Command::new(python);
    if let Some(scenario) = clipboard {
        command
            .arg(root.join("clients/core/tests/fixtures/clipboard_brain.py"))
            .arg(scenario);
    } else {
        command
            .arg(root.join("clients/scripts/fake_brain.py"))
            .arg("--data-dir")
            .arg(&data);
    }
    let mut child = command
        .current_dir(&root)
        .env_remove("OPENAI_API_KEY")
        .env_remove("ANTHROPIC_API_KEY")
        .env_remove("GEMINI_API_KEY")
        .env_remove("OPENROUTER_API_KEY")
        // Only the token given here: never one from the test's environment.
        .env_remove("FREEFALL_OWNER_TOKEN")
        .envs(token.map(|t| ("FREEFALL_OWNER_TOKEN", t)))
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::inherit())
        .spawn()
        .expect("start the fake brain");
    let mut line = String::new();
    BufReader::new(child.stdout.take().unwrap())
        .read_line(&mut line)
        .unwrap();
    let port = line
        .trim()
        .strip_prefix("PORT ")
        .unwrap_or_else(|| panic!("fake brain said {line:?}"));
    Some(FakeBrain {
        child,
        url: format!("ws://127.0.0.1:{port}/v1/session"),
    })
}

fn run_demo(c: &mut Client<WsTransport>) {
    c.capture_once().unwrap();
    c.send_text("show me a dry run").unwrap();
    let deadline = Instant::now() + Duration::from_secs(20);
    let mut last = Instant::now();
    while Instant::now() < deadline {
        if let Some(BrainEvent::TaskUpdated(t)) = c.pump(Duration::from_millis(100)).unwrap()
            && t.state == "done"
        {
            return;
        }
        if last.elapsed() > Duration::from_millis(500) {
            c.capture_once().unwrap();
            last = Instant::now();
        }
    }
    panic!("task did not finish: results {:?} log {:?}", c.results, c.log);
}

#[test]
fn dry_run_demo_with_the_real_brain_posts_nothing() {
    let Some(b) = brain() else { return };
    let (backends, h) = fakes::backends(None);
    let t = WsTransport::connect(&b.url, Duration::from_secs(5)).unwrap();
    let mut c = Client::new(ClientConfig::new("freefall-test/0.1"), t, backends);
    let created = c.start(Duration::from_secs(5)).unwrap();
    assert_eq!(created.brain, "freefall/0.2");
    run_demo(&mut c);
    let lines: Vec<&str> = c.results.iter().map(|r| r.cmd_id.as_str()).collect();
    assert!(c.results.len() >= 4, "{lines:?}");
    assert!(c.results.iter().all(|r| r.ok), "{:?}", c.results);
    let click = c.results.iter().find(|r| {
        r.observed
            .as_ref()
            .is_some_and(|o| o["planned"].to_string().contains("mouse_down"))
    });
    assert!(click.is_some(), "the demo click was planned: {:?}", c.results);
    assert!(c.said.iter().any(|s| s.contains("dry run")), "{:?}", c.said);
    assert!(h.posted.borrow().is_empty(), "dry-run posts nothing");
}

#[test]
fn runner_distinguishes_a_connection_check_from_an_unfinished_request() {
    use freefall_client_core::runner::{Args, parse_args, run};

    let Some(b) = brain() else { return };
    let mut args = parse_args(&["--fake".into(), "--brain".into(), b.url.clone()]).unwrap();
    let request = |args: &Args| run("freefall-test/0.1", args, fakes::backends(None).0);
    args.seconds = 0;
    assert!(request(&args).is_ok());
    args.text = Some("show me a dry run".into());
    assert_eq!(request(&args).unwrap_err(), "timed out before the task ended");

    // A typed click has no pointer. The brain stops this instant task before it can act.
    args.text = Some("click".into());
    args.seconds = 5;
    assert_eq!(request(&args).unwrap_err(), "task stopped");
}

#[test]
fn a_bare_run_says_it_was_a_connection_check() {
    // No --text used to print only the session line and exit 0 (#793).
    let Some(b) = brain() else { return };
    let args: Vec<String> = ["--fake", "--brain", &b.url].iter().map(|s| s.to_string()).collect();
    let a = freefall_client_core::runner::parse_args(&args).unwrap();
    let out = freefall_client_core::runner::run("freefall-test/0.1", &a, fakes::backends(None).0).unwrap();
    assert!(
        out.iter().any(|l| l == freefall_client_core::runner::NO_SCREEN_SENT),
        "{out:?}"
    );
    // No request, no frame: nothing was captured.
    assert!(
        !out.iter().any(|l| l.starts_with("capture") || l.contains("frame")),
        "{out:?}"
    );
}

#[test]
fn a_refused_first_capture_leaves_a_line() {
    // Private mode with no window of the bound app: the run used to exit 0
    // and say nothing (#793).
    let Some(b) = brain() else { return };
    let args: Vec<String> = [
        "--fake",
        "--brain",
        &b.url,
        "--private",
        "FakeApp",
        "--text",
        "hi",
        "--seconds",
        "2",
    ]
    .iter()
    .map(|s| s.to_string())
    .collect();
    let a = freefall_client_core::runner::parse_args(&args).unwrap();
    // backends(None): the bound app has no window, so the plan refuses.
    // The task itself may time out; its lines are printed either way.
    let mut out = Vec::new();
    let _ = freefall_client_core::runner::run_with_output(
        "freefall-test/0.1",
        &a,
        fakes::backends(None).0,
        freefall_client_core::runner::RunHooks::fake(),
        |l| out.push(l),
    );
    assert!(out.iter().any(|l| l == "first capture sent no frame"), "{out:?}");
    assert!(out.iter().any(|l| l == "capture: no frame: NoTargetWindow"), "{out:?}");
}

#[test]
fn runner_takes_the_largest_seconds_without_overflowing() {
    // --seconds is a budget, not a deadline added to Instant::now().
    let Some(b) = brain() else { return };
    let args: Vec<String> = ["--fake", "--brain", &b.url, "--text", "show me a dry run"]
        .iter()
        .map(|s| s.to_string())
        .collect();
    let mut a = freefall_client_core::runner::parse_args(&args).unwrap();
    a.seconds = u64::MAX;
    let out = freefall_client_core::runner::run("freefall-test/0.1", &a, fakes::backends(None).0).unwrap();
    assert!(out.iter().any(|l| l.starts_with("say: ")), "{out:?}");
}

#[test]
fn the_binaries_runner_finishes_the_demo() {
    let Some(b) = brain() else { return };
    let args: Vec<String> = [
        "--fake",
        "--brain",
        &b.url,
        "--text",
        "show me a dry run",
        "--seconds",
        "20",
    ]
    .iter()
    .map(|s| s.to_string())
    .collect();
    let a = freefall_client_core::runner::parse_args(&args).unwrap();
    let out = freefall_client_core::runner::run("freefall-test/0.1", &a, fakes::backends(None).0).unwrap();
    assert!(out[0].starts_with("session s_"), "{out:?}");
    assert!(out.iter().any(|l| l.starts_with("say: ")), "{out:?}");
    assert!(
        !out.iter().any(|l| l.contains("ok=false") || l.contains("timed out")),
        "{out:?}"
    );
}

#[test]
fn the_runner_stops_on_escape_twice_from_the_monitor() {
    let Some(b) = brain() else { return };
    let args: Vec<String> = [
        "--fake",
        "--brain",
        &b.url,
        "--text",
        "show me a dry run",
        "--seconds",
        "20",
    ]
    .iter()
    .map(|s| s.to_string())
    .collect();
    let a = freefall_client_core::runner::parse_args(&args).unwrap();
    // The user presses Esc twice on the monitor's second poll.
    let mut polls = 0;
    let esc = |t| freefall_client_core::safety::UserEvent {
        kind: freefall_client_core::safety::UserEventKind::KeyDown { escape: true },
        tag: 0,
        t,
        at: None,
    };
    let hooks = freefall_client_core::runner::RunHooks {
        target: freefall_client_core::runner::FAKE_TARGET,
        consent: None,
        owner_token: None,
        user_events: Box::new(move || {
            polls += 1;
            if polls == 2 { vec![esc(1.0), esc(1.3)] } else { vec![] }
        }),
    };
    let out = freefall_client_core::runner::run_with("freefall-test/0.1", &a, fakes::backends(None).0, hooks).unwrap();
    assert!(out.iter().any(|l| l == "stopped: Esc pressed twice"), "{out:?}");
    assert!(!out.iter().any(|l| l.contains("timed out")), "{out:?}");
}

#[test]
fn private_background_demo_with_the_real_brain_stays_on_the_target() {
    let Some(b) = brain() else { return };
    let (backends, h) = fakes::backends(Some(APP));
    h.tree.borrow_mut().push(AxNode {
        role: "button".into(),
        title: Some("Search".into()),
        enabled: true,
        owner: Some(APP),
        rect: [600, 300, 80, 30],
        ..Default::default()
    });
    // The text field the demo clicks before it types.
    h.tree.borrow_mut().push(AxNode {
        role: "field".into(),
        title: Some("Message".into()),
        enabled: true,
        owner: Some(APP),
        rect: [540, 340, 200, 40],
        ..Default::default()
    });
    let mut cfg = ClientConfig::new("freefall-test/0.1");
    cfg.mode = Mode::Background;
    cfg.scope = CaptureScope::Private {
        display: 1,
        binding: APP,
        name: "FixtureApp".into(),
    };
    // This client reports no keyboard focus and cannot approve (Deny). The
    // demo clicks the text field under (640, 360) and types a phrase with
    // spaces: the click names the focus (a "field"), so nothing asks.
    assert_eq!(cfg.confirm, ConfirmPolicy::Deny);
    let t = WsTransport::connect(&b.url, Duration::from_secs(5)).unwrap();
    let mut c = Client::new(cfg, t, backends);
    c.start(Duration::from_secs(5)).unwrap();
    run_demo(&mut c);
    assert!(!c.log.iter().any(|l| l.starts_with("confirm ")), "{:?}", c.log);
    assert!(c.results.iter().all(|r| r.ok), "{:?}", c.results);
    let posted = h.posted.borrow();
    assert!(!posted.is_empty(), "background input went to the fake target");
    assert!(posted.iter().all(|(m, _)| *m == Mode::Background));
    assert!(h.ax_reads.borrow().iter().all(|r| *r == APP));
    assert!(!c.log.iter().any(|l| l.starts_with("brain error")), "{:?}", c.log);
}

#[test]
fn the_brain_this_launch_started_proves_its_owner_token_before_any_frame() {
    use freefall_client_core::owner::{self, Listener};
    use freefall_client_core::runner::{RunHooks, parse_args, run_with_output};

    let token = owner::random_hex().unwrap();
    let Some(b) = brain_with_token(Some(&token)) else {
        return;
    };
    let addr = freefall_client_core::transport::loopback_addr(&b.url).unwrap();
    assert_eq!(owner::listener(addr, Duration::from_secs(1)), Listener::Freefall);

    let a = parse_args(&[
        "--fake".into(),
        "--brain".into(),
        b.url.clone(),
        "--text".into(),
        "show me a dry run".into(),
    ])
    .unwrap();
    let hooks = |token: Option<String>| RunHooks {
        owner_token: token,
        ..RunHooks::fake()
    };
    let mut out = Vec::new();
    run_with_output(
        "freefall-test/0.1",
        &a,
        fakes::backends(None).0,
        hooks(Some(token)),
        |l| out.push(l),
    )
    .unwrap();
    assert!(out.iter().any(|l| l.starts_with("brain verified")), "{out:?}");

    // The wrong token: the brain cannot prove it, so the run stops before any frame.
    let (backends, h) = fakes::backends(None);
    let err = run_with_output(
        "freefall-test/0.1",
        &a,
        backends,
        hooks(Some(owner::random_hex().unwrap())),
        |_| {},
    )
    .unwrap_err();
    // The brain closes a session that does not prove its token, with a reason
    // the client turns into plain words: another Freefall owns that brain.
    assert_eq!(err, freefall_client_core::session::ANOTHER_FREEFALL);
    assert_eq!(*h.grabs.borrow(), 0, "nothing captured");

    // A second launch without a token (a second Start menu entry or AppImage
    // while the first brain runs): the same plain words and exit code 3, not a
    // minute of waiting for a brain that cannot get the port.
    let (backends, h) = fakes::backends(None);
    let err = run_with_output("freefall-test/0.1", &a, backends, hooks(None), |_| {}).unwrap_err();
    assert_eq!(err, freefall_client_core::session::ANOTHER_FREEFALL);
    assert_eq!(freefall_client_core::runner::exit_code(Err(err)), 3);
    assert_eq!(*h.grabs.borrow(), 0, "nothing captured");
}

#[test]
fn a_brain_this_launch_did_not_start_is_named_unverified() {
    let Some(b) = brain() else { return };
    let a = freefall_client_core::runner::parse_args(&["--fake".into(), "--brain".into(), b.url.clone()]).unwrap();
    let out = freefall_client_core::runner::run("freefall-test/0.1", &a, fakes::backends(None).0).unwrap();
    assert!(
        out.iter()
            .any(|l| l == &format!("{} at {}", freefall_client_core::runner::NOT_VERIFIED, b.url)),
        "{out:?}"
    );
}

/// Real brain and Rust client; the only clipboard operations are planned
/// keyboard events in fake memory. A target refusal must stop the rest of
/// the scripted turn, including its duplicate paste and completion claim.
/// A model stream truncated after copy must not replay the copy or paste.
#[test]
fn clipboard_refusal_or_model_disconnect_never_posts_paste_or_reports_done() {
    use freefall_client_core::backend::Input;
    use freefall_client_core::plan::PlannedEvent;
    use std::cell::RefCell;
    use std::rc::Rc;

    struct RefusingClipboard {
        inner: Box<dyn Input>,
        refuse: &'static str,
        attempts: Rc<RefCell<Vec<String>>>,
    }
    impl Input for RefusingClipboard {
        fn name(&self) -> &'static str {
            self.inner.name()
        }
        fn post(
            &mut self,
            events: &[PlannedEvent],
            mode: Mode,
            target: Option<TargetBinding>,
        ) -> Result<&'static str, String> {
            assert_eq!(mode, Mode::Drive);
            assert_eq!(target, Some(APP));
            for event in events {
                if let PlannedEvent::KeyDown { key } = event
                    && matches!(key.as_str(), "c" | "v")
                {
                    self.attempts.borrow_mut().push(key.clone());
                    if key == self.refuse {
                        return Err("off_target_window: the target app is not in front".into());
                    }
                }
            }
            self.inner.post(events, mode, target)
        }
        fn held(&self) -> Vec<String> {
            self.inner.held()
        }
        fn release_all(&mut self) -> Result<Vec<String>, String> {
            self.inner.release_all()
        }
    }

    for refuse in ["c", "v", "disconnect"] {
        let token = freefall_client_core::owner::random_hex().unwrap();
        let Some(mut b) = brain_with_fixture(Some(&token), Some(refuse)) else {
            return;
        };
        let (mut backends, h) = fakes::backends(Some(APP));
        h.tree.borrow_mut().push(AxNode {
            role: "field".into(),
            title: Some("Synthetic source and destination".into()),
            focused: true,
            enabled: true,
            owner: Some(APP),
            rect: [540, 340, 200, 40],
            ..Default::default()
        });
        let attempts = Rc::new(RefCell::new(Vec::new()));
        backends.input = Box::new(RefusingClipboard {
            inner: backends.input,
            refuse,
            attempts: attempts.clone(),
        });
        let mut cfg = ClientConfig::new("freefall-windows/0.1");
        cfg.mode = Mode::Drive;
        cfg.drive_consent = true;
        cfg.owner_token = Some(token);
        *h.front.borrow_mut() = Some(APP);
        cfg.scope = CaptureScope::Private {
            display: 1,
            binding: APP,
            name: "FixtureApp".into(),
        };
        let t = WsTransport::connect(&b.url, Duration::from_secs(5)).unwrap();
        let mut c = Client::new(cfg, t, backends);
        let created = c.start(Duration::from_secs(5)).unwrap();
        assert_eq!(created.provider.as_deref(), Some("openai-compatible:fixture-vision"));
        assert_eq!(created.decider.as_deref(), Some("local"));
        assert_eq!(created.screen_local, Some(true));
        assert!(c.capture_once().unwrap());
        c.send_text("Copy the synthetic text and paste it into the fixture")
            .unwrap();
        let deadline = Instant::now() + Duration::from_secs(20);
        let mut last = Instant::now();
        let terminal = loop {
            assert!(Instant::now() < deadline, "no terminal: {:?} {:?}", c.results, c.log);
            if let Some(BrainEvent::TaskUpdated(t)) = c.pump(Duration::from_millis(100)).unwrap()
                && matches!(t.state.as_str(), "done" | "stopped" | "error")
            {
                break t;
            }
            if last.elapsed() > Duration::from_millis(500) {
                c.capture_once().unwrap();
                last = Instant::now();
            }
        };
        assert_eq!(terminal.state, "stopped", "{terminal:?}");
        assert_eq!(terminal.origin.as_deref(), Some("user"));
        // Private Drive does not advertise task.outcome yet; the
        // existing state is authoritative, and no completion is invented.
        assert!(terminal.outcome.is_none());
        let quiet_until = Instant::now() + Duration::from_millis(200);
        while Instant::now() < quiet_until {
            c.pump(Duration::from_millis(50)).unwrap();
        }
        let expected = if refuse == "v" { vec!["c", "v"] } else { vec!["c"] };
        assert_eq!(*attempts.borrow(), expected);
        let posted: Vec<_> = h
            .posted
            .borrow()
            .iter()
            .filter_map(|(_, e)| match e {
                PlannedEvent::KeyDown { key } if matches!(key.as_str(), "c" | "v") => Some(key.clone()),
                _ => None,
            })
            .collect();
        assert_eq!(posted, if refuse == "c" { vec![] } else { vec!["c"] });
        if refuse == "disconnect" {
            assert!(c.results.iter().all(|r| r.ok), "{:?}", c.results);
            assert!(c.log.iter().any(|line| line.starts_with("brain error")), "{:?}", c.log);
        } else {
            assert!(
                c.results
                    .iter()
                    .any(|r| !r.ok && r.error.as_deref() == Some("off_target_window: the target app is not in front")),
                "{:?}",
                c.results
            );
        }
        assert!(!c.said.iter().any(|s| s.contains("copied and pasted")), "{:?}", c.said);
        assert!(h.held.borrow().names().is_empty());
        // Graceful fixture shutdown must assert its one HTTP model request;
        // do not let Drop silently ignore a child failure.
        drop(c);
        drop(b.child.stdin.take());
        let deadline = Instant::now() + Duration::from_secs(5);
        loop {
            if let Some(status) = b.child.try_wait().unwrap() {
                assert!(status.success(), "clipboard brain: {status}");
                break;
            }
            assert!(Instant::now() < deadline, "clipboard brain did not exit");
            std::thread::sleep(Duration::from_millis(20));
        }
    }
}
