//! One client session with the brain: send frames and element tables, run the
//! brain's commands through the mode gate, answer confirmations and queries.
//!
//! Defaults are the safe ones: dry-run mode (plan, post nothing), full-screen
//! capture unless the user picks Private mode, confirmations denied by a
//! client without UI, Esc twice stops everything.

use std::collections::VecDeque;
use std::time::{Duration, Instant};

use serde::Serialize;
use serde_json::{Value, json};

use crate::backend::{AxAction, Backends, OpenTarget};
use crate::lines::{self, Line};
use crate::media::{self, MediaKind};
use crate::owner;
use crate::plan::{self, Mapping};
use crate::privacy::{self, CaptureScope, FrameGuard, TargetBinding};
use crate::protocol::*;
use crate::safety::{self, ConfirmPolicy, Decision, InputArbiter, UserEvent};
use crate::transport::{Incoming, Transport};
use crate::typed::without_typed_text;

#[derive(Debug, Clone)]
pub struct ClientConfig {
    /// `client` in session.create, e.g. "freefall-windows/0.2".
    pub client_name: String,
    pub mode: Mode,
    pub scope: CaptureScope,
    pub drive_consent: bool,
    /// Whole-screen Drive asks only before sensitive steps. Never set where no
    /// one can answer.
    pub only_sensitive: bool,
    /// Earlier tasks of the window, for a reply to a question.
    pub earlier: Vec<crate::protocol::EarlierTask>,
    pub confirm: ConfirmPolicy,
    /// `platform` in session.create (macos, windows, linux): the brain plans
    /// ctrl shortcuts on Windows and Linux. From the client name by default.
    pub platform: Option<String>,
    /// The token the launcher started the brain with. Set: `start` sends
    /// the owner proof and fails unless the brain proves the same token, so
    /// nothing is captured for a program that only holds the port.
    pub owner_token: Option<String>,
    /// Black out password manager windows in every frame (on by default;
    /// `--show-password-managers` turns it off).
    pub hide_password_managers: bool,
}

impl ClientConfig {
    pub fn new(client_name: &str) -> Self {
        ClientConfig {
            client_name: client_name.to_string(),
            mode: Mode::DryRun,
            scope: CaptureScope::FullScreen { display: 1 },
            drive_consent: false,
            only_sensitive: false,
            earlier: Vec::new(),
            confirm: ConfirmPolicy::Deny,
            platform: platform_of(client_name).map(str::to_string),
            owner_token: None,
            hide_password_managers: true,
        }
    }
}

/// `start` with an owner token, when the brain did not prove it holds it.
pub const NOT_OURS: &str = "brain not verified: the program at the brain's address did not prove it is the brain \
     this launch started, so nothing was sent. Another program may hold the port; close Freefall and start it again";

/// The brain's close reason when it serves only the app that started it
/// (in the brain's server/__init__.py).
const OWNER_ONLY_REASON: &str = "serves only the app that started it";

/// Said instead of a bare close when another Freefall's brain holds the port.
pub const ANOTHER_FREEFALL: &str = "another Freefall is running, and its brain serves only the Freefall that started it, \
     so this run sent nothing. Close that Freefall first (on Windows, the \"Freefall brain\" window on the taskbar), \
     then start Freefall again";

fn closed(reason: Option<String>) -> String {
    match reason {
        Some(r) => format!("brain closed the session: {r}"),
        None => "brain closed the session".into(),
    }
}

/// A session refused because another Freefall started the brain gets the
/// plain words; any other error stays as it is.
fn another_freefall(error: String) -> String {
    if error.contains(OWNER_ONLY_REASON) {
        ANOTHER_FREEFALL.into()
    } else {
        error
    }
}

/// Drains the user's input since the last call (the OS monitor).
pub type UserMonitor = Box<dyn FnMut() -> Vec<UserEvent>>;

/// A key name as the planner reads it: Return or Space, under any alias.
fn submit_key(key: &str) -> Option<&'static str> {
    match key {
        "return" | "enter" | "ret" | "↩" => Some("return"),
        "space" | "spacebar" => Some("space"),
        _ => None,
    }
}

/// Lines whose keys go into the focused field: typing, Return with any
/// modifiers (Ctrl+Return can submit a form), Space with Shift at most
/// (Ctrl+Space and Win+Space are shortcuts), pressed or held.
fn into_focused_field(line: &Line) -> bool {
    match line {
        Line::Type { .. } => true,
        Line::Press { keys } => {
            keys.iter().any(|k| submit_key(k) == Some("return"))
                || (keys.iter().any(|k| submit_key(k) == Some("space"))
                    && keys.iter().all(|k| submit_key(k) == Some("space") || k == "shift"))
        }
        Line::Hold { key } => submit_key(key).is_some(),
        _ => false,
    }
}

/// Typed text that leaves the field (Tab, backtab, Escape or another control
/// character but a line break) and then types or presses more.
fn leaves_field_then_types(line: &Line) -> bool {
    let Line::Type { text } = line else {
        return false;
    };
    let breaks = ['\n', '\r'];
    match text
        .char_indices()
        .find(|(_, ch)| ch.is_control() && !breaks.contains(ch))
    {
        Some((i, ch)) => text[i + ch.len_utf8()..]
            .chars()
            .any(|c| breaks.contains(&c) || !c.is_control()),
        None => false,
    }
}

/// Frames a command may still name: where each was, not its picture. A plan can
/// take 25 s, and a page that moves by itself sends a frame at every change: with
/// 16 a scroll planned on such a page was refused and the task stopped.
const KEEP_FRAMES: usize = 512;
/// The document in front has text the user did not say to add to. Nothing was typed.
const FILLED_DOCUMENT: &str = "filled_document";
/// How long Drive waits after an answer in the window before it acts.
const SETTLE: Duration = Duration::from_millis(700);
/// And until the mouse has been still this long, but no longer than `HAND`.
const STILL: Duration = Duration::from_millis(500);
const HAND: Duration = Duration::from_secs(5);
const KEEP_TABLES: usize = 8;

/// A browser tab in the pixels of the frame; None when it is not in it.
fn tab((title, r, shown): &(String, [f64; 4], bool), m: Mapping) -> Option<AxElement> {
    let (sx, sy) = (m.frame[0] as f64 / m.region[2], m.frame[1] as f64 / m.region[3]);
    let (x, y) = ((r[0] - m.region[0]) * sx, (r[1] - m.region[1]) * sy);
    let (w, h) = (r[2] * sx, r[3] * sy);
    let (cx, cy) = (x + w / 2.0, y + h / 2.0);
    let inside = cx >= 0.0 && cy >= 0.0 && cx < m.frame[0] as f64 && cy < m.frame[1] as f64;
    (inside && w >= 1.0 && h >= 1.0 && !title.trim().is_empty()).then(|| AxElement {
        role: "tab".into(),
        title: Some(title.trim().chars().take(100).collect()),
        value: shown.then(|| "selected".into()),
        x: x.round() as i64,
        y: y.round() as i64,
        w: w.round() as i64,
        h: h.round() as i64,
        ..Default::default()
    })
}
const NO_LAUNCHER: &str = "bad_command: this client cannot open apps or folders yet";

const POINTER_REFUSAL_HINT: &str =
    "Background pointer input refused. Check that the requested point is inside the target window and unobstructed.";
const KEYBOARD_REFUSAL_HINT: &str = "Background keyboard/text input refused. Check that the target window is still open and the intended field is selected.";

struct InputRefusal {
    cmd_id: String,
    hint: &'static str,
}

/// Only attribute refusals when the plan identifies exactly one input family.
fn refusal_hint(events: &[plan::PlannedEvent]) -> Option<&'static str> {
    let (mut pointer, mut keys) = (false, false);
    for e in events {
        match e {
            plan::PlannedEvent::MouseMove { .. }
            | plan::PlannedEvent::MouseDown { .. }
            | plan::PlannedEvent::MouseUp { .. }
            | plan::PlannedEvent::Scroll { .. } => pointer = true,
            plan::PlannedEvent::KeyDown { .. }
            | plan::PlannedEvent::KeyUp { .. }
            | plan::PlannedEvent::Unicode { .. } => keys = true,
            plan::PlannedEvent::Sleep { .. } => {}
        }
    }
    match (pointer, keys) {
        (true, false) => Some(POINTER_REFUSAL_HINT),
        (false, true) => Some(KEYBOARD_REFUSAL_HINT),
        _ => None,
    }
}

pub struct Client<T: Transport> {
    pub cfg: ClientConfig,
    t: T,
    b: Backends,
    started: Instant,
    ids: u64,
    pub session: Option<String>,
    seq: u32,
    frames: VecDeque<(u32, Mapping)>,
    guard: FrameGuard,
    tables: VecDeque<(String, Vec<AxElement>)>,
    last_table: Option<(Vec<AxElement>, [u32; 2])>,
    table_serial: u32,
    arbiter: InputArbiter,
    /// Commands not finished yet, the running one first.
    queue: VecDeque<WireCommand>,
    /// When the `wait` at the front of the queue is over.
    wake: Option<Instant>,
    /// Drive runs no command before this (`settling`).
    settle: Option<Instant>,
    /// The hand that answered may move until then (`HAND`), or until a command runs.
    hand: Option<Instant>,
    /// Results not sent yet.
    finished: Vec<CommandResult>,
    stopped: bool,
    /// Confirmations waiting for the user (`ConfirmPolicy::Ask`), oldest
    /// first, each with the time after which it is a no.
    questions: VecDeque<(ConfirmRequest, Instant)>,
    /// The OS user-input monitor (low-level hooks on Windows), polled between
    /// brain messages and before every command, so takeover and Esc twice
    /// fire while a batch runs.
    monitor: Option<UserMonitor>,
    /// The last pixel click this client posted, with the frame it was in:
    /// a password field under it has focus for the `type` after it.
    clicked: Option<((i64, i64), Mapping)>,
    /// The last element line acted on a password field (`focus #N`,
    /// `press #N`, a confirmed `type #N`).
    secure_focus: bool,
    /// Documents this session began, or may write in (`Input::document`).
    own_documents: Vec<isize>,
    /// Local-only notes (never sent to the brain or a model).
    pub log: Vec<String>,
    pub said: Vec<String>,
    pub labels: Vec<String>,
    /// What the user did each time they took over, for the task's record.
    pub interrupted_by: Vec<&'static str>,
    pub results: Vec<CommandResult>,
    /// Local Windows diagnostics, kept separate from the session log and wire results.
    refusals: Vec<InputRefusal>,
    /// What [`Client::keep_alive`] read and did not act on, oldest first;
    /// `pump` hands it over before reading the socket again.
    unread: VecDeque<Result<Incoming, String>>,
}

/// Messages `keep_alive` holds at most; past that it stops reading (TCP holds
/// the brain back) until `pump` catches up.
const KEEP_UNREAD: usize = 256;

impl<T: Transport> Client<T> {
    pub fn new(cfg: ClientConfig, t: T, b: Backends) -> Self {
        let guard = FrameGuard::new(&cfg.scope);
        Client {
            cfg,
            t,
            b,
            started: Instant::now(),
            ids: 0,
            session: None,
            seq: 0,
            frames: VecDeque::new(),
            guard,
            tables: VecDeque::new(),
            last_table: None,
            table_serial: 0,
            arbiter: InputArbiter::new(),
            queue: VecDeque::new(),
            wake: None,
            settle: None,
            hand: None,
            interrupted_by: Vec::new(),
            finished: Vec::new(),
            stopped: false,
            questions: VecDeque::new(),
            monitor: None,
            clicked: None,
            secure_focus: false,
            own_documents: Vec::new(),
            log: Vec::new(),
            said: Vec::new(),
            labels: Vec::new(),
            results: Vec::new(),
            refusals: Vec::new(),
            unread: VecDeque::new(),
        }
    }

    /// Read the brain socket for up to `timeout` without acting on anything:
    /// reading is what answers the brain's keepalive pings (the WebSocket
    /// library sends the pong on its next read). What arrives is held for
    /// `pump`, so a wait outside the session loop (the consent question) keeps
    /// the session open and acts on nothing before the user said yes. Stops
    /// reading once the brain closed or the socket failed.
    pub fn keep_alive(&mut self, timeout: Duration) {
        if self.unread.len() >= KEEP_UNREAD || matches!(self.unread.back(), Some(Ok(Incoming::Closed)) | Some(Err(_))) {
            return;
        }
        match self.t.recv(timeout) {
            Ok(None) => {}
            Ok(Some(m)) => self.unread.push_back(Ok(m)),
            Err(e) => self.unread.push_back(Err(e)),
        }
    }

    pub fn now(&self) -> f64 {
        self.started.elapsed().as_secs_f64()
    }

    pub fn stopped(&self) -> bool {
        self.stopped
    }

    fn send(&mut self, kind: &str, data: &impl Serialize) -> Result<(), String> {
        self.ids += 1;
        let text = encode(kind, self.session.as_deref(), self.now(), self.ids, data);
        self.t.send_text(text)
    }

    fn binding(&self) -> Option<TargetBinding> {
        self.cfg.scope.binding()
    }

    /// Send `session.create` and wait for `session.created`.
    pub fn start(&mut self, timeout: Duration) -> Result<SessionCreated, String> {
        let mut modes = vec![Mode::DryRun];
        if self.cfg.mode != Mode::DryRun {
            modes.push(self.cfg.mode);
        }
        let target_app = match &self.cfg.scope {
            CaptureScope::Private { name, .. } => Some(name.clone()),
            CaptureScope::FullScreen { .. } => None,
        };
        let mut capabilities = vec![CAPABILITIES[0].to_string()];
        if self.names_landings() {
            capabilities.push("task.outcome".to_string());
        }
        if target_app.is_some() {
            capabilities.push(CAPABILITIES[1].to_string()); // element tables need a bound target
        }
        // The brain uses the first display until the frame metadata arrives.
        let mut displays = self.b.capture.displays();
        if self.cfg.platform.as_deref() == Some("windows") {
            if let CaptureScope::Private { display, .. } = self.cfg.scope {
                if let Some(index) = displays.iter().position(|d| d.id == display) {
                    displays[..=index].rotate_right(1);
                }
            }
        }
        let mut create = SessionCreate {
            client: self.cfg.client_name.clone(),
            displays,
            modes,
            mode: self.cfg.mode,
            input_backend: if self.cfg.mode.posts_nothing() {
                "dry-run".into()
            } else {
                self.b.input.name().into()
            },
            target_app,
            capabilities,
            drive_consent: (self.cfg.mode == Mode::Drive).then_some(self.cfg.drive_consent),
            only_sensitive: self.names_landings().then_some(true),
            earlier: if self.names_landings() {
                self.cfg.earlier.clone()
            } else {
                Vec::new()
            },
            apps: match &self.b.launcher {
                Some(launcher) if self.names_landings() => launcher.apps(),
                _ => Vec::new(),
            },
            platform: self.cfg.platform.clone(),
            owner_nonce: None,
            owner_proof: None,
        };
        let mut expected = None;
        if let Some(token) = &self.cfg.owner_token {
            let nonce = owner::random_hex()?;
            create.owner_proof = Some(owner::proof(token, owner::Role::App, &nonce));
            expected = Some(owner::proof(token, owner::Role::Brain, &nonce));
            create.owner_nonce = Some(nonce);
        }
        self.send(ev::SESSION_CREATE, &create)?;
        let deadline = Instant::now() + timeout;
        let Some(expected) = expected else {
            while Instant::now() < deadline {
                let event = self.pump(deadline - Instant::now()).map_err(another_freefall)?;
                if let Some(BrainEvent::SessionCreated(c)) = event {
                    return Ok(c);
                }
            }
            return Err("no session.created from the brain".into());
        };
        // Until the brain proves the token, nothing it sends is acted on:
        // only session.created is read and every other event is dropped (no
        // command runs, no element table or confirmation reply goes out), as
        // in the Mac app. A brain started with a token closes a session that
        // does not prove it; one that does not answer is no more ours.
        while Instant::now() < deadline {
            let text = match self.t.recv(deadline - Instant::now()) {
                Ok(None) | Ok(Some(Incoming::Binary(_))) => continue,
                Ok(Some(Incoming::Text(t))) => t,
                Ok(Some(Incoming::Closed)) => {
                    let why = closed(self.t.close_reason());
                    return Err(another_freefall(format!("{NOT_OURS} ({why})")));
                }
                Err(e) => return Err(format!("{NOT_OURS} ({e})")),
            };
            let Ok(BrainEvent::SessionCreated(c)) = BrainEvent::parse(&text) else {
                continue;
            };
            if !c.owner_proof.as_deref().is_some_and(|p| owner::matches(p, &expected)) {
                return Err(NOT_OURS.into());
            }
            self.handle(&BrainEvent::SessionCreated(c.clone()))?;
            return Ok(c);
        }
        Err(format!("{NOT_OURS} (no session.created from the brain)"))
    }

    pub fn send_text(&mut self, text: &str) -> Result<(), String> {
        self.send(ev::INPUT_TEXT_APPEND, &json!({ "text": text }))
    }

    /// Capture and send one frame if the scope allows it, then the target's
    /// element table (Private mode). Returns whether a frame was sent.
    pub fn capture_once(&mut self) -> Result<bool, String> {
        if self.stopped || self.guard.tripped().is_some() {
            return Ok(false);
        }
        // Live layout first (#748): bounds, windows and input must agree
        // with the OS right now, not with startup coordinates.
        self.b.capture.refresh();
        let display = self.cfg.scope.display();
        let bounds = self.b.capture.display_bounds(display).ok_or("unknown display")?;
        let windows = self.b.capture.windows();
        let mut plan = match privacy::plan_capture(&self.cfg.scope, bounds, &windows) {
            Ok(p) => p,
            Err(why) => {
                self.log.push(format!("no frame: {why:?}"));
                return Ok(false);
            }
        };
        if self.cfg.hide_password_managers {
            // Read before the grab; the backend reads again after it (CapturePlan::hidden_after_grab).
            plan.hide = privacy::hidden_rects(
                &self.b.capture.password_manager_windows_for(plan.target_pid),
                plan.region,
            );
            plan.hide_password_managers = true;
        }
        // Commands run in this same loop, so every input acknowledged so far
        // was posted before this instant and none during the grab.
        let captured = self.now();
        let frame = self.b.capture.grab(display, &plan)?;
        if !self.guard.allow(frame.owner, self.b.probe.as_ref()) {
            self.log
                .push(format!("capture stopped: {}", self.guard.tripped().unwrap_or("guard")));
            return Ok(false);
        }
        self.seq += 1;
        let seq = self.seq;
        let size = [frame.width, frame.height];
        self.t
            .send_binary(media::encode(MediaKind::ScreenFrame, self.now(), seq, &frame.jpeg))?;
        let private = plan.keep.is_some();
        let meta = FrameMeta {
            seq,
            width: frame.width,
            height: frame.height,
            display,
            scale: frame.width as f64 / plan.region[2],
            changed_rect: None,
            region: private.then_some(plan.region),
            windows: plan.windows,
            captured: Some(captured),
            front_title: if self.names_landings() {
                self.b.ax.front_title().map(|t| t.chars().take(200).collect())
            } else {
                None
            },
        };
        self.send(ev::FRAME_META, &meta)?;
        self.frames.push_back((
            seq,
            Mapping {
                region: plan.region,
                frame: size,
            },
        ));
        while self.frames.len() > KEEP_FRAMES {
            self.frames.pop_front();
        }
        if let Some(target) = self.binding() {
            self.send_table(target, seq, plan.region, size)?;
        }
        Ok(true)
    }

    fn send_table(&mut self, target: TargetBinding, seq: u32, region: [f64; 4], size: [u32; 2]) -> Result<(), String> {
        let tree = self.b.ax.tree(target, region, size)?;
        let (elements, truncated) = privacy::element_table(&tree, target, size);
        if self.last_table.as_ref() == Some(&(elements.clone(), size)) {
            if let Some((table, _)) = self.tables.back() {
                let table = table.clone();
                return self.send(
                    ev::AX_ELEMENTS,
                    &AxElements {
                        table,
                        frame_seq: seq,
                        frame: size,
                        elements: None,
                        truncated: None,
                        unchanged: Some(true),
                    },
                );
            }
        }
        self.table_serial += 1;
        let table = format!("t{}", self.table_serial);
        self.tables.push_back((table.clone(), elements.clone()));
        while self.tables.len() > KEEP_TABLES {
            self.tables.pop_front();
        }
        self.last_table = Some((elements.clone(), size));
        self.send(
            ev::AX_ELEMENTS,
            &AxElements {
                table,
                frame_seq: seq,
                frame: size,
                elements: Some(elements),
                truncated: truncated.then_some(true),
                unchanged: None,
            },
        )
    }

    /// Receive and handle at most one message, and carry on after a `wait`
    /// that is over. Returns early when a `wait` ends before `timeout`.
    pub fn pump(&mut self, timeout: Duration) -> Result<Option<BrainEvent>, String> {
        let result = self.pump_one(timeout);
        if result.is_err() {
            // The caller may retain this client after a fatal socket or
            // protocol error. End local action immediately, not on Drop;
            // no acknowledgement to a broken connection is required.
            self.stopped = true;
            self.queue.clear();
            self.unread.clear();
            self.wake = None;
            self.questions.clear();
            self.release_input();
        }
        result
    }

    fn pump_one(&mut self, timeout: Duration) -> Result<Option<BrainEvent>, String> {
        let left = |t: Instant| t.saturating_duration_since(Instant::now());
        let timeout = self.wake.map_or(timeout, |t| timeout.min(left(t)));
        let incoming = match self.unread.pop_front() {
            Some(unread) => Some(unread?),
            None => self.t.recv(timeout)?,
        };
        let text = match incoming {
            // Only when nothing has arrived: a stop already sent comes first.
            None => return self.run_queue().map(|_| None),
            Some(Incoming::Binary(_)) => return Ok(None), // agent voice: not in this skeleton
            Some(Incoming::Closed) => return Err(closed(self.t.close_reason())),
            Some(Incoming::Text(t)) => t,
        };
        let event = BrainEvent::parse(&text)?;
        // start() pumps this path for a brain without an owner token. The
        // handshake must finish before any command, query or confirmation
        // can act, just as in the owner-proof path. Drop, do not queue, such
        // messages (the caller may still refuse screen consent). Preserve
        // the existing non-acting startup diagnostics and parse/close errors.
        if self.session.is_none() && !matches!(&event, BrainEvent::SessionCreated(_) | BrainEvent::Error(_)) {
            return Ok(None);
        }
        self.handle(&event)?;
        Ok(Some(event))
    }

    fn handle(&mut self, event: &BrainEvent) -> Result<(), String> {
        match event {
            BrainEvent::SessionCreated(c) => self.session = Some(c.session.clone()),
            BrainEvent::Label(l) => {
                if matches!(l.label.as_str(), "Paused" | "Listening") {
                    // The task ended. As on macOS, what is left never runs and
                    // nothing stays held; the brain forgets its holds here too.
                    self.queue.clear();
                    self.wake = None;
                    self.questions.clear(); // nobody waits for these answers now
                    self.release_input();
                }
                self.labels.push(l.label.clone());
            }
            BrainEvent::Say(s) => self.said.push(s.text.clone()),
            BrainEvent::Error(e) => self
                .log
                .push(without_typed_text(&format!("brain error {}: {}", e.code, e.message))),
            BrainEvent::Commands(c) => {
                self.queue.extend(c.cmds.iter().cloned());
                self.run_queue()?;
            }
            BrainEvent::ConfirmRequest(r) if self.cfg.confirm == ConfirmPolicy::Ask && !self.stopped => {
                // Any number the brain sends: never more than an hour (it waits half of one).
                let wait = Duration::try_from_secs_f64(r.countdown_s).unwrap_or_default();
                let until = Instant::now() + wait.min(Duration::from_secs(3600));
                self.questions.push_back((r.clone(), until));
            }
            BrainEvent::ConfirmRequest(r) => {
                let approved = self.cfg.confirm == ConfirmPolicy::Approve && !self.stopped;
                self.reply(r, approved)?;
            }
            BrainEvent::AxQuery(q) if q.tabs => {
                let last = self.frames.back().map(|(_, m)| *m);
                let elements = match last {
                    Some(m) if self.names_landings() => self.b.ax.tabs().iter().filter_map(|t| tab(t, m)).collect(),
                    _ => Vec::new(),
                };
                self.send(
                    ev::AX_RESULT,
                    &AxResult {
                        query_id: q.query_id.clone(),
                        app: None,
                        elements,
                        frame: last.map(|m| m.frame),
                    },
                )?;
            }
            BrainEvent::AxQuery(q) if (q.focus || q.at.is_some()) && self.names_landings() => {
                let last = self.frames.back().map(|(_, m)| *m);
                let at = q.at.and_then(|[x, y]| last?.to_global(x, y).ok());
                let (app, elements) = if q.focus || at.is_some() {
                    self.b.ax.landing(at)
                } else {
                    (None, Vec::new())
                };
                let query_id = q.query_id.clone();
                let frame = last.map(|m| m.frame);
                self.send(
                    ev::AX_RESULT,
                    &AxResult {
                        query_id,
                        app,
                        elements,
                        frame,
                    },
                )?;
            }
            BrainEvent::AxQuery(q) => {
                // Only the bound target's elements; without one, nothing (no other app is read).
                let (elements, frame) = match (self.binding(), self.frames.back().map(|(_, m)| *m)) {
                    (Some(target), Some(m)) => {
                        let tree = self.b.ax.tree(target, m.region, m.frame)?;
                        (privacy::element_table(&tree, target, m.frame).0, Some(m.frame))
                    }
                    _ => (Vec::new(), None),
                };
                let app = match &self.cfg.scope {
                    CaptureScope::Private { name, .. } => Some(name.clone()),
                    CaptureScope::FullScreen { .. } => None,
                };
                self.send(
                    ev::AX_RESULT,
                    &AxResult {
                        query_id: q.query_id.clone(),
                        app,
                        elements,
                        frame,
                    },
                )?;
            }
            BrainEvent::TaskUpdated(_) | BrainEvent::Safety(_) | BrainEvent::Other(_) => {}
        }
        Ok(())
    }

    fn reply(&mut self, r: &ConfirmRequest, approved: bool) -> Result<(), String> {
        // The summary is the line asked about: a typed value prints as its length.
        self.log
            .push(without_typed_text(&format!("confirm {:?}: {}", approved, r.summary)));
        self.send(
            ev::CONFIRM_REPLY,
            &ConfirmReply {
                confirm_id: r.confirm_id.clone(),
                approved,
            },
        )
    }

    /// The confirmation the user should see now.
    pub fn question(&self) -> Option<&ConfirmRequest> {
        self.questions.front().map(|(r, _)| r)
    }

    /// The user's answer to one confirmation. An answer to a question that
    /// is not open (over, answered, never asked) does nothing; a yes after
    /// its time is a no.
    pub fn answer(&mut self, confirm_id: &str, yes: bool) -> Result<(), String> {
        let Some(i) = self.questions.iter().position(|(r, _)| r.confirm_id == confirm_id) else {
            return Ok(());
        };
        let (r, until) = self.questions.remove(i).expect("found above");
        let now = Instant::now();
        if self.cfg.mode == Mode::Drive {
            self.settle = Some(now + SETTLE);
            self.hand = Some(now + HAND);
        }
        self.reply(&r, yes && !self.stopped && now < until)
    }

    /// No answer in time is a no.
    pub fn expire_questions(&mut self) -> Result<(), String> {
        let now = Instant::now();
        while let Some(i) = self.questions.iter().position(|(_, until)| now >= *until) {
            let (r, _) = self.questions.remove(i).expect("found above");
            self.reply(&r, false)?;
        }
        Ok(())
    }

    /// Run queued commands up to a `wait` that is not over, and send their
    /// results. It never sleeps: frames, queries and stop go on meanwhile.
    fn run_queue(&mut self) -> Result<(), String> {
        while let Some(c) = self.queue.front().cloned() {
            // The user moves first: a takeover or Esc twice since the last
            // command NACKs the rest, which then never run.
            if self.poll_user()? != Decision::Ignore {
                break;
            }
            if self.settling() {
                break;
            }
            if !self.stopped {
                if let Ok(Line::Wait { ms }) = lines::parse(&c.line) {
                    let now = Instant::now();
                    if now < *self.wake.get_or_insert(now + Duration::from_millis(ms)) {
                        break;
                    }
                    self.wake = None;
                }
            }
            (self.settle, self.hand) = (None, None);
            let result = self.execute(&c);
            self.finished.push(result);
            self.queue.pop_front();
        }
        self.send_results()
    }

    /// The user answered a moment ago: no command runs until their hand is
    /// off the mouse, which Drive is about to move.
    fn settling(&self) -> bool {
        self.settle.is_some_and(|t| Instant::now() < t)
    }

    fn send_results(&mut self) -> Result<(), String> {
        if self.finished.is_empty() {
            return Ok(());
        }
        let results = std::mem::take(&mut self.finished);
        self.results.extend(results.iter().cloned());
        self.send(ev::COMMAND_RESULTS, &CommandResults { results })
    }

    /// Where on the screen a command lands, for a window that shows it. Only a
    /// picture of the step: `run` works its own points out and checks them.
    pub fn lands_at(&self, c: &WireCommand) -> Option<(f64, f64)> {
        let (seq, x, y) = match lines::parse(&c.line).ok()? {
            Line::Move { x, y } | Line::Click { x, y, .. } | Line::Double { x, y } | Line::Scroll { x, y, .. } => {
                (c.frame_seq.or(c.seq)?, x, y)
            }
            Line::Drag { x2, y2, .. } => (c.frame_seq.or(c.seq)?, x2, y2),
            Line::PressElement { n } | Line::TypeElement { n, .. } | Line::FocusElement { n } => {
                let table = &c.element.as_ref()?.table;
                let (_, rows) = self.tables.iter().find(|(t, _)| t == table)?;
                let e = rows.iter().find(|e| e.n == Some(n))?;
                (self.frames.back()?.0, e.x + e.w / 2, e.y + e.h / 2)
            }
            _ => return None,
        };
        let (_, mapping) = self.frames.iter().find(|(s, _)| *s == seq)?;
        mapping.to_global(x, y).ok()
    }

    fn execute(&mut self, c: &WireCommand) -> CommandResult {
        let outcome = self.run(c);
        let at = self.now();
        match outcome {
            Ok(observed) => CommandResult {
                cmd_id: c.cmd_id.clone(),
                ok: true,
                at,
                error: None,
                observed: Some(observed),
            },
            Err(error) => CommandResult {
                cmd_id: c.cmd_id.clone(),
                ok: false,
                at,
                error: Some(error),
                observed: None,
            },
        }
    }

    fn run(&mut self, c: &WireCommand) -> Result<Value, String> {
        if self.stopped {
            return Err("bad_command: stopped by the user".into());
        }
        let line = lines::parse(&c.line).map_err(|e| format!("bad_command: {e}"))?;
        if !line.posts_input() {
            return Ok(json!({ "via": "noop" }));
        }
        let target = self.binding();
        safety::check_mode(self.cfg.mode, c.mode, self.cfg.drive_consent, target.is_some())?;
        if line.is_element() {
            return self.run_element(c, &line);
        }
        if matches!(&line, Line::Release { key } if key == "all") {
            if self.cfg.mode == Mode::DryRun {
                return Ok(json!({ "via": "dry-run", "planned": ["release all"] }));
            }
            // The brain's own `release all` ends a drag where the pointer is.
            let released = self.release(false);
            return Ok(json!({ "via": "hid-events", "released": released }));
        }
        if let Line::Open { target } = &line {
            return self.open(target);
        }
        let mapping = if plan::needs_mapping(&line) {
            let seq = c.frame_seq.or(c.seq).ok_or("no_frame_mapping")?;
            let mapping = self
                .frames
                .iter()
                .find(|(s, _)| *s == seq)
                .map(|(_, m)| *m)
                .ok_or("no_frame_mapping")?;
            Some(mapping)
        } else {
            None
        };
        let events = match mapping {
            Some(mapping) => plan::plan(&line, &mapping)?,
            None => plan::plan_unmapped(&line)?,
        };
        if self.cfg.mode == Mode::DryRun {
            let planned: Vec<String> = events.iter().map(ToString::to_string).collect();
            return Ok(json!({ "via": "dry-run", "planned": planned }));
        }
        // Fail closed: typing into a password field needs the user's yes on
        // this very line, whatever the brain could name. Nothing is typed;
        // the brain asks and sends the line again with `confirmed`.
        // Return submits the field and Space presses what has focus, so they
        // need the yes too; text that leaves the field with Tab and goes on
        // lands in a field this read never saw, so it needs one whatever the
        // focus (found in review).
        // On a frame this client no longer holds (or none named), those
        // lines stay refused even with the yes, as before keys and text ran
        // without their frame: credentials are only typed against the frame
        // the user saw. Keys and text into any other field still run.
        let frame_retained = c
            .frame_seq
            .or(c.seq)
            .is_some_and(|seq| self.frames.iter().any(|(s, _)| *s == seq));
        if mapping.is_none()
            && !frame_retained
            && (leaves_field_then_types(&line) || (into_focused_field(&line) && self.types_into_secure()))
        {
            return Err("no_frame_mapping".into());
        }
        if c.confirmed != Some(true)
            && ((leaves_field_then_types(&line) && (!self.names_landings() || self.front_has_secure()))
                || (into_focused_field(&line) && self.types_into_secure()))
        {
            return Err(privacy::SECURE_FIELD.into());
        }
        // Notepad opens with the user's last file: a task wrote its list over
        // one and saved it. Text the user has there is theirs to give.
        if self.names_landings() && into_focused_field(&line) {
            if let Some((document, filled)) = self
                .b
                .input
                .document()
                .filter(|(document, _)| !self.own_documents.contains(document))
            {
                if filled && c.confirmed != Some(true) {
                    return Err(FILLED_DOCUMENT.into());
                }
                self.own_documents.push(document);
            }
        }
        let via = self.post(&c.cmd_id, &events, target)?;
        match line {
            Line::Click { x, y, .. } | Line::Double { x, y } => {
                self.clicked = Some(((x, y), mapping.expect("click requires a frame mapping")));
                self.secure_focus = false;
            }
            _ => {}
        }
        Ok(json!({ "via": via }))
    }

    fn post(
        &mut self,
        cmd_id: &str,
        events: &[plan::PlannedEvent],
        target: Option<TargetBinding>,
    ) -> Result<&'static str, String> {
        self.b.input.post(events, self.cfg.mode, target).inspect_err(|e| {
            // Part of the events may have gone out: let go of anything
            // the agent still holds before reporting the failure.
            let released = self.release_input();
            if !released.is_empty() {
                self.log.push(format!("released after a failed post: {released:?}"));
            }
            if self.cfg.platform.as_deref() == Some("windows")
                && self.cfg.mode == Mode::Background
                && e == "off_target_window"
            {
                if let Some(hint) = refusal_hint(events) {
                    self.refusals.push(InputRefusal {
                        cmd_id: cmd_id.to_string(),
                        hint,
                    });
                }
            }
        })
    }

    /// Whether keys would land in a password field of the bound target: the
    /// last element line focused one, it has keyboard focus, or the last
    /// click landed in one. Reads roles, frames and focus only (no value).
    /// Fails closed: a read that fails (a timeout, a dead bus) or no frame
    /// to read it for counts as a password field. Without a target only
    /// whole-screen Drive reads anything, the app in front; one that does not
    /// say where its focus is counts as a password field too.
    fn types_into_secure(&mut self) -> bool {
        if self.secure_focus {
            return true;
        }
        let bound = self.binding();
        // "Only sensitive steps ask": then not knowing is no reason to.
        let unknown = !self.names_landings();
        let front = || (self.cfg.mode == Mode::Drive).then(|| self.b.ax.front()).flatten();
        let Some(target) = bound.or_else(front) else {
            return unknown;
        };
        let (clicked, m) = match self.clicked {
            Some((p, m)) => (Some(p), m),
            None => match self.frames.back() {
                Some((_, m)) => (None, *m),
                None => return unknown,
            },
        };
        match self.b.ax.tree(target, m.region, m.frame) {
            Ok(tree) => {
                privacy::types_into_secure(&tree, target, clicked)
                    || (bound.is_none() && unknown && !privacy::focus_known(&tree, target))
            }
            Err(e) => {
                self.log.push(format!("focus read failed: {e}"));
                unknown
            }
        }
    }

    /// Whole-screen Drive that asks only before sensitive steps: this client
    /// tells the gate what each step lands on.
    fn names_landings(&self) -> bool {
        self.cfg.only_sensitive && self.cfg.mode == Mode::Drive && self.binding().is_none()
    }

    /// A password field is in the app in front. A failed read counts as one.
    fn front_has_secure(&mut self) -> bool {
        fn secure(n: &privacy::AxNode) -> bool {
            n.secure || n.children.iter().any(secure)
        }
        let (Some(front), Some((_, m))) = (self.b.ax.front(), self.frames.back()) else {
            return true;
        };
        self.b
            .ax
            .tree(front, m.region, m.frame)
            .map_or(true, |t| t.iter().any(secure))
    }

    /// Let go of every key and button the agent holds (drive mode), as a stop
    /// does: a held mouse button goes back to where it went down first.
    /// Returns the names released; a failure is logged, never fatal.
    pub fn release_input(&mut self) -> Vec<String> {
        self.release(true)
    }

    fn release(&mut self, back: bool) -> Vec<String> {
        if self.cfg.mode.posts_nothing() {
            return Vec::new();
        }
        let res = if back {
            self.b.input.let_go()
        } else {
            self.b.input.release_all()
        };
        match res {
            Ok(names) => names,
            Err(e) => {
                self.log.push(format!("release failed: {e}"));
                Vec::new()
            }
        }
    }

    /// The OS user-input monitor, polled between brain messages and before
    /// every command.
    pub fn set_user_monitor(&mut self, monitor: UserMonitor) {
        self.monitor = Some(monitor);
    }

    /// Feed everything the user did since the last poll to the session.
    /// Returns the strongest decision (KillAll over Interrupt over Ignore).
    pub fn poll_user(&mut self) -> Result<Decision, String> {
        let events = match self.monitor.as_mut() {
            Some(m) => m(),
            None => return Ok(Decision::Ignore),
        };
        let mut strongest = Decision::Ignore;
        for e in events {
            match self.on_user_event(e)? {
                Decision::KillAll => strongest = Decision::KillAll,
                Decision::Interrupt if strongest == Decision::Ignore => strongest = Decision::Interrupt,
                _ => {}
            }
        }
        Ok(strongest)
    }

    /// `open "name"`: no input events. Dry-run looks the name up and opens
    /// nothing. A Private session is bound to one running process: `open` can
    /// only bring that one forward, and never says what else is installed.
    fn open(&mut self, name: &str) -> Result<Value, String> {
        let dry_run = self.cfg.mode == Mode::DryRun;
        if let CaptureScope::Private {
            binding, name: target, ..
        } = &self.cfg.scope
        {
            let app = |s: &str| s.trim().to_lowercase().trim_end_matches(".exe").to_string();
            if app(name) != app(target) && !self.b.launcher.as_ref().is_some_and(|l| l.is_named(*binding, name)) {
                return Err("off_target_app".into());
            }
            return match (self.cfg.mode, &mut self.b.launcher) {
                (Mode::DryRun, _) => Ok(json!({ "via": "dry-run", "open": "app" })),
                (Mode::Background, _) if self.b.probe.start_time(binding.pid) != Some(binding.start_time) => {
                    Err("no_target_app".into())
                }
                (Mode::Background, _) => Ok(json!({ "via": "noop", "open": "app" })), // it runs; the user keeps the focus
                (Mode::Drive, Some(l)) => l
                    .bring_forward(*binding)
                    .map(|_| json!({ "via": "workspace", "open": "app" })),
                (Mode::Drive, None) => Err(NO_LAUNCHER.into()),
                (Mode::Guide, _) => Err("bad_command: guide mode never acts".into()), // refused before this already
            };
        }
        let Some(launcher) = &self.b.launcher else {
            return if dry_run {
                Ok(json!({ "via": "dry-run", "planned": ["open"] }))
            } else {
                Err(NO_LAUNCHER.into())
            };
        };
        let target = launcher.resolve(name)?;
        let kind = match target {
            OpenTarget::App { .. } => "app",
            OpenTarget::Folder { .. } => "folder",
            OpenTarget::Link { .. } => "url",
        };
        if dry_run {
            return Ok(json!({ "via": "dry-run", "open": kind }));
        }
        // Looking a name up can take a while: the user may have said stop.
        if self.poll_user()? != Decision::Ignore {
            return Err("bad_command: interrupted by the user".into());
        }
        // Another window may be in front from here on, even after an error: what
        // an earlier click told about the focus no longer holds.
        self.clicked = None;
        self.secure_focus = false;
        self.b.launcher.as_mut().ok_or(NO_LAUNCHER)?.open(&target)?;
        Ok(json!({ "via": "workspace", "open": kind }))
    }

    fn run_element(&mut self, c: &WireCommand, line: &Line) -> Result<Value, String> {
        let target = self.binding().ok_or("no_target_app")?;
        let r = c.element.as_ref().ok_or("bad_command: element line without a table")?;
        let n = match line {
            Line::PressElement { n } | Line::TypeElement { n, .. } | Line::FocusElement { n } => *n,
            _ => unreachable!(),
        };
        if n != r.n {
            return Err("bad_command: element id differs from the table reference".into());
        }
        let (_, table) = self.tables.iter().find(|(t, _)| *t == r.table).ok_or("stale_target")?;
        let el = table.iter().find(|e| e.n == Some(n)).cloned().ok_or("stale_target")?;
        // Re-read: the element must still be there with the same role, name and frame.
        let m = self.frames.back().map(|(_, m)| *m).ok_or("no_frame_mapping")?;
        let tree = self.b.ax.tree(target, m.region, m.frame)?;
        let (now, _) = privacy::element_table(&tree, target, m.frame);
        let same = |e: &AxElement| {
            e.role == el.role
                && (
                    e.title.as_ref(),
                    e.label.as_ref(),
                    e.placeholder.as_ref(),
                    e.id.as_ref(),
                ) == (
                    el.title.as_ref(),
                    el.label.as_ref(),
                    el.placeholder.as_ref(),
                    el.id.as_ref(),
                )
                && (e.x - el.x).abs() <= 1
                && (e.y - el.y).abs() <= 1
                && (e.w - el.w).abs() <= 1
                && (e.h - el.h).abs() <= 1
        };
        let current = now.into_iter().find(same).ok_or("stale_target")?;
        let action = match line {
            Line::PressElement { .. } => AxAction::Press,
            Line::FocusElement { .. } => AxAction::Focus,
            Line::TypeElement { text, .. } => AxAction::Insert(text.clone()),
            _ => unreachable!(),
        };
        if current.enabled == Some(false) && action != AxAction::Focus {
            return Err("element_disabled".into());
        }
        // Background mode must not steal foreground focus (#747): a Focus
        // action (or Press on a text field, which focuses) is refused
        // recoverably so the planner can use coordinates or ask for Drive.
        // Dry-run above already planned it without posting anything.
        // A password row: every element line on it would focus it (`type #N`
        // focuses it before the keys), so in Background it is refused here,
        // before the `secure_field` check, whether or not the line carries the
        // yes: the user is never asked for a line that cannot run.
        let secure_row = current.role == privacy::SECURE_ROLE;
        if self.cfg.mode == Mode::Background && secure_row {
            return Err(privacy::SECURE_BACKGROUND_FOCUS.into());
        }
        if self.cfg.mode == Mode::Background
            && (matches!(action, AxAction::Focus)
                || (matches!(action, AxAction::Press)
                    && matches!(current.role.as_str(), "field" | "combobox" | "document")))
        {
            return Err(
                "background_focus: focusing would steal the foreground in Background mode; use coordinates or Drive mode"
                    .into(),
            );
        }
        let read_back = json!({ "role": current.role, "title": current.title, "label": current.label });
        if self.cfg.mode == Mode::DryRun {
            let verb = match action {
                AxAction::Press => "press",
                AxAction::Focus => "focus",
                AxAction::Insert(_) => "insert",
            };
            return Ok(json!({ "via": "dry-run", "planned": [format!("ax {verb} #{n}")], "element": read_back }));
        }
        // Focus moves to this element (or stays where it was if acting fails).
        self.clicked = None;
        let secure = current.role == privacy::SECURE_ROLE;
        if secure {
            if let AxAction::Insert(text) = &action {
                // Never typed into without the user's yes on this line. With it:
                // AX focus, then the keys (a password field's value is never read
                // or set through accessibility).
                if c.confirmed != Some(true) {
                    return Err(privacy::SECURE_FIELD.into());
                }
                self.b.ax.act(target, &current, &AxAction::Focus)?;
                self.secure_focus = true;
                let events = plan::plan(&Line::Type { text: text.clone() }, &m)?;
                let via = self.post(&c.cmd_id, &events, Some(target))?;
                return Ok(json!({ "via": via, "element": read_back }));
            }
        }
        let via = self.b.ax.act(target, &current, &action)?;
        self.secure_focus = secure;
        Ok(json!({ "via": via, "element": read_back }))
    }

    /// Feed one user input event from the OS monitor. Esc twice stops the
    /// session for good; other user input NACKs what is in flight.
    ///
    /// Takeover follows the macOS client: it applies while commands are in
    /// flight or the agent holds a key or button, and not in background or
    /// guide mode (the user keeps working elsewhere there). Esc twice applies
    /// in every mode. Both let go of whatever the agent holds.
    pub fn on_user_event(&mut self, e: UserEvent) -> Result<Decision, String> {
        if e.kind == safety::UserEventKind::MouseMove && e.tag != safety::EVENT_TAG {
            if let Some(hand) = self.hand.filter(|hand| Instant::now() < *hand) {
                // The hand that just clicked Yes; nothing runs until it is still.
                let still = (Instant::now() + STILL).min(hand);
                self.settle = self.settle.max(Some(still));
                return Ok(Decision::Ignore);
            }
        }
        let interrupts = !matches!(self.cfg.mode, Mode::Background | Mode::Guide);
        let busy = interrupts && (!self.queue.is_empty() || !self.b.input.held().is_empty());
        let d = self.arbiter.observe(e, busy);
        if d != Decision::Ignore {
            self.interrupted_by.push(match e.kind {
                _ if d == Decision::KillAll => "Esc twice",
                safety::UserEventKind::MouseMove => "mouse moved",
                safety::UserEventKind::MouseDown => "mouse button",
                safety::UserEventKind::Scroll => "mouse wheel",
                _ => "key",
            });
        }
        let scope = match d {
            Decision::Ignore => return Ok(d),
            Decision::Interrupt => NackScope::UserInput,
            Decision::KillAll => {
                self.stop()?;
                return Ok(d);
            }
        };
        self.nack(scope)?;
        Ok(d)
    }

    /// Stop the session for good: Esc twice, or the Stop button of a window.
    pub fn stop(&mut self) -> Result<(), String> {
        self.stopped = true;
        self.nack(NackScope::Escape)?;
        for (r, _) in std::mem::take(&mut self.questions) {
            self.reply(&r, false)?;
        }
        Ok(())
    }

    /// Drop what is in flight, let go of what is held, and tell the brain.
    fn nack(&mut self, scope: NackScope) -> Result<(), String> {
        let released = self.release_input();
        self.wake = None;
        let cmd_ids: Vec<String> = self.queue.drain(..).map(|c| c.cmd_id).collect();
        let at = self.now();
        self.finished.extend(cmd_ids.iter().map(|id| CommandResult {
            cmd_id: id.clone(),
            ok: false,
            at,
            error: Some("bad_command: interrupted by the user".into()),
            observed: None,
        }));
        let nack = InputNack {
            scope,
            cmd_ids,
            released,
        };
        self.send(ev::INPUT_NACK, &nack)?;
        self.send_results()
    }

    /// `client.state` with the pointer and held keys. `frontmost` is the
    /// frontmost app instance; only the target's name is ever sent.
    pub fn send_state(
        &mut self,
        held: Vec<String>,
        pointer: Point,
        frontmost: Option<TargetBinding>,
    ) -> Result<(), String> {
        let state = ClientState {
            held,
            frontmost_app: privacy::frontmost_for_wire(frontmost, &self.cfg.scope),
            pointer,
            drive_consent: (self.cfg.mode == Mode::Drive).then_some(self.cfg.drive_consent),
        };
        self.send(ev::CLIENT_STATE, &state)
    }

    /// The CLI prints these once at exit, after releasing input.
    pub fn refusal_hints(&self) -> impl Iterator<Item = String> + '_ {
        self.refusals.iter().map(|r| format!("{}: {}", r.cmd_id, r.hint))
    }
}

/// Exit, an error or a panic: never leave a key or button down.
impl<T: Transport> Drop for Client<T> {
    fn drop(&mut self) {
        let _ = self.release_input();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_refusal_hint_needs_one_unambiguous_input_family() {
        use crate::lines::parse;
        use crate::plan::plan;
        let m = Mapping {
            region: [0.0, 0.0, 10.0, 10.0],
            frame: [10, 10],
        };
        let planned = |l: &str| plan(&parse(l).unwrap(), &m).unwrap();
        assert_eq!(refusal_hint(&planned("click 1 1")), Some(POINTER_REFUSAL_HINT));
        assert_eq!(refusal_hint(&planned(r#"type "x""#)), Some(KEYBOARD_REFUSAL_HINT));
        assert_eq!(refusal_hint(&planned("press a")), Some(KEYBOARD_REFUSAL_HINT));
        assert_eq!(refusal_hint(&planned("wait 10")), None, "sleeps only");
        assert_eq!(refusal_hint(&[]), None, "nothing to post");
        let mixed = [planned("click 1 1"), planned("press a")].concat();
        assert_eq!(refusal_hint(&mixed), None, "both families: no guess");
    }
}
