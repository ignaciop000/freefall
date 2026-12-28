//! A window in front of a client: one JSON object per line, both ways.
//!
//! `freefall-windows --ui` is started by the Windows bar. The bar only shows
//! things and sends answers; every rule stays in the session and the brain.
//!
//! To the window (stdout): `log`, `status`, `step`, `say`, `ask`, `unask` and
//! one last `end`. From the window (stdin): first `{"task": "..."}`, then
//! `{"answer": ID, "yes": BOOL}` and `{"stop": true}`. The end of the input is
//! a stop: a task never goes on without its Stop button. Only `"yes": true`
//! is a yes.
//!
//! A `step` that lands on a point of the screen has it as `x` and `y`, for the
//! drop the window draws there.
//!
//! Typed text is written as its length in `step` lines. An `ask` line carries
//! the whole text, because the user has to see what they say yes to.
//!
//! With `"at"` (the local time) in the task line the run is also written to a
//! file, see `record`. `"earlier"` in it lists what the user asked before and how
//! it ended (`request`, `result`), so that the task can be a reply.

use std::cell::{Cell, RefCell};
use std::io::{BufRead, Write};
use std::rc::Rc;
use std::sync::mpsc::{Receiver, RecvTimeoutError, TryRecvError, channel};
use std::time::Duration;

use serde_json::{Value, json};

use crate::consent;
use crate::protocol::{BrainEvent, ConfirmRequest, EarlierTask, TaskOutcome};
use crate::record::{self, Record};
use crate::session::Client;
use crate::transport::Transport;
use crate::typed::without_typed_text;

/// The id of the consent question, which the client asks, not the brain.
pub const CONSENT_ID: &str = "consent";
/// The id of the question before a task that uses the real mouse and keyboard.
pub const DRIVE_ID: &str = "drive";
const DRIVE_QUESTION: &str = "Freefall moves your mouse and types with your keyboard, in any window. You are asked this \
     once; after that only before sensitive steps. The names of the apps in your Start menu go to the model with each task. Press Esc twice to stop a task. Moving the mouse while it acts stops it too.";

#[derive(Debug, Clone, PartialEq)]
pub enum Reply {
    Answer { id: String, yes: bool },
    Stop,
}

/// One line from the window. None: not a message of ours, ignored.
pub fn parse_reply(line: &str) -> Option<Reply> {
    let v: Value = serde_json::from_str(line).ok()?;
    if v["stop"] == true {
        return Some(Reply::Stop);
    }
    Some(Reply::Answer {
        id: v["answer"].as_str()?.to_string(),
        yes: v["yes"] == true,
    })
}

/// The first line from the window: what to do.
pub fn parse_task(line: &str) -> Result<String, String> {
    let v: Value = serde_json::from_str(line).map_err(|e| format!("--ui needs a task line first: {e}"))?;
    match v["task"].as_str().map(str::trim) {
        Some(task) if !task.is_empty() => Ok(task.to_string()),
        _ => Err("--ui needs a task line first: {\"task\": \"...\"}".into()),
    }
}

/// The newest earlier tasks in the task line, cut to what the protocol takes.
fn earlier_tasks(line: &str) -> Vec<EarlierTask> {
    let v: Value = serde_json::from_str(line).unwrap_or_default();
    let cut = |v: &Value| v.as_str().unwrap_or_default().chars().take(600).collect::<String>();
    let mut tasks: Vec<EarlierTask> = Vec::new();
    for t in v["earlier"].as_array().into_iter().flatten() {
        let request = cut(&t["request"]);
        if request.trim().is_empty() || !t["result"].is_string() {
            if let Some(previous) = tasks.last_mut() {
                previous.outcome = None; // a malformed newer row cannot revive an older question
            }
            continue;
        }
        tasks.push(EarlierTask {
            request,
            result: cut(&t["result"]),
            outcome: serde_json::from_value::<TaskOutcome>(t["outcome"].clone()).ok(),
        });
    }
    tasks.drain(..tasks.len().saturating_sub(6));
    tasks
}

/// The local time in the task line: the bar wants a record of this task.
fn task_time(line: &str) -> Option<String> {
    let v: Value = serde_json::from_str(line).ok()?;
    v["at"].as_str().map(String::from)
}

/// How the task ended, in the model's words: the text of a `done` line.
fn done_text(line: &str) -> Option<&str> {
    let text = line.trim().strip_prefix("done ")?.trim();
    let text = text.strip_prefix('"').unwrap_or(text);
    let text = text.strip_suffix('"').unwrap_or(text);
    (!text.is_empty()).then_some(text)
}

pub struct Ui {
    out: RefCell<Box<dyn Write>>,
    replies: Receiver<Reply>,
    stopped: Cell<bool>,
    /// The question on screen now.
    shown: RefCell<Option<String>>,
    labels: Cell<usize>,
    interrupted: Cell<usize>,
    said: Cell<usize>,
    results: Cell<usize>,
    /// The lines of the latest batch by command id, typed text as its length.
    lines: RefCell<Vec<(String, String)>>,
    /// The latest step that was refused or failed, and why.
    problem: RefCell<Option<String>>,
    /// The brain's latest error message.
    error: RefCell<Option<String>>,
    record: Option<Record>,
    /// What the user asked before, oldest first.
    pub earlier: Vec<EarlierTask>,
    terminal_outcome: Cell<Option<TaskOutcome>>,
    active_user_task: RefCell<Option<Value>>,
    /// The title of the window in front, for the record.
    front: fn() -> Option<String>,
}

impl Ui {
    pub fn new(out: Box<dyn Write>, replies: Receiver<Reply>) -> Rc<Self> {
        Self::recorded(out, replies, None, Vec::new(), || None)
    }

    fn recorded(
        out: Box<dyn Write>,
        replies: Receiver<Reply>,
        record: Option<Record>,
        earlier: Vec<EarlierTask>,
        front: fn() -> Option<String>,
    ) -> Rc<Self> {
        Rc::new(Ui {
            record,
            earlier,
            terminal_outcome: Cell::new(None),
            active_user_task: RefCell::new(None),
            front,
            out: RefCell::new(out),
            replies,
            stopped: Cell::new(false),
            shown: RefCell::new(None),
            labels: Cell::new(0),
            interrupted: Cell::new(0),
            said: Cell::new(0),
            results: Cell::new(0),
            lines: RefCell::new(Vec::new()),
            problem: RefCell::new(None),
            error: RefCell::new(None),
        })
    }

    /// Reads the task from stdin, then answers on a thread of its own.
    pub fn stdio(front: fn() -> Option<String>) -> Result<(Rc<Self>, String), String> {
        let mut first = String::new();
        std::io::stdin()
            .lock()
            .read_line(&mut first)
            .map_err(|e| e.to_string())?;
        let task = parse_task(&first)?;
        let record = task_time(&first).and_then(|at| Record::start(&record::default_dir()?, &at, &task));
        let earlier = earlier_tasks(&first);
        if let (Some(record), false) = (&record, earlier.is_empty()) {
            record.write(json!({"ev": "earlier", "tasks": earlier}));
        }
        let (send, replies) = channel();
        std::thread::spawn(move || {
            for line in std::io::stdin().lock().lines() {
                let Ok(line) = line else { break };
                if let Some(reply) = parse_reply(&line) {
                    if send.send(reply).is_err() {
                        return;
                    }
                }
            }
            let _ = send.send(Reply::Stop); // the window is gone
        });
        Ok((
            Ui::recorded(Box::new(std::io::stdout()), replies, record, earlier, front),
            task,
        ))
    }

    /// Whether the window asked to stop (or is gone).
    pub fn stopped(&self) -> bool {
        self.stopped.get()
    }

    /// Before a task is submitted there is no outstanding step question.
    /// Drain replies here so Stop (or the bar closing) wins even when screen
    /// and Drive consent were already granted. Unsolicited answers cannot
    /// authorize a question that has not been shown.
    pub fn stop_before_task(&self) -> bool {
        if self.stopped() {
            return true;
        }
        loop {
            match self.replies.try_recv() {
                Ok(Reply::Answer { .. }) => {}
                Ok(Reply::Stop) | Err(TryRecvError::Disconnected) => {
                    self.stopped.set(true);
                    self.note(json!({"ev": "stop", "text": "the user pressed Stop, or the bar is gone"}));
                    return true;
                }
                Err(TryRecvError::Empty) => return false,
            }
        }
    }

    /// The folder for the screenshots of a task that leaves a record.
    pub fn images(&self) -> Option<&std::path::Path> {
        self.record.as_ref().map(Record::images)
    }

    fn note(&self, event: Value) {
        if let Some(record) = &self.record {
            record.write(event);
        }
    }

    fn emit(&self, message: Value) {
        self.note(message.clone());
        // A window that is gone shows up as the end of the input, a stop.
        let mut out = self.out.borrow_mut();
        let _ = writeln!(out, "{message}");
        let _ = out.flush();
    }

    pub fn log(&self, text: &str) {
        self.emit(json!({"ev": "log", "text": text}));
    }

    /// Why a run failed: its error, and what the brain and the last step that
    /// went wrong said about it.
    pub fn why(&self, error: &str) -> String {
        let brain = self.error.borrow().clone();
        // "Task stopped: ..." says all that "task stopped" does.
        let mut parts = vec![brain.filter(|b| b != error).unwrap_or_else(|| error.to_string())];
        if parts[0] != error && !error.eq_ignore_ascii_case("task stopped") {
            parts.push(error.to_string());
        }
        parts.extend(self.problem.borrow().clone());
        parts.join("\n")
    }

    fn observe_task(&self, task: &crate::protocol::TaskUpdated) {
        if task.state == "active" && task.origin.as_deref() == Some("user") && self.active_user_task.borrow().is_none()
        {
            *self.active_user_task.borrow_mut() = Some(task.task_id.clone());
        }
        if self.active_user_task.borrow().as_ref() == Some(&task.task_id) {
            match (task.state.as_str(), task.outcome) {
                ("done", Some(TaskOutcome::NeedsInput)) => self.terminal_outcome.set(Some(TaskOutcome::NeedsInput)),
                ("done", Some(TaskOutcome::Completed)) => self.terminal_outcome.set(Some(TaskOutcome::Completed)),
                ("stopped", _) => self.terminal_outcome.set(Some(TaskOutcome::Stopped)),
                ("done", _) => self.terminal_outcome.set(None),
                _ => {}
            }
        }
    }

    pub fn end(&self, ok: bool, text: &str) {
        let outcome = if ok {
            self.terminal_outcome.get()
        } else {
            self.terminal_outcome.get().filter(|o| *o == TaskOutcome::Stopped)
        };
        self.emit(json!({"ev": "end", "ok": ok, "text": text, "outcome": outcome}));
    }

    pub fn end_stopped(&self) {
        self.terminal_outcome.set(Some(TaskOutcome::Stopped));
        self.end(false, "Stopped.");
    }

    fn ask(&self, id: &str, kind: &str, text: &str, seconds: Option<f64>) {
        self.emit(json!({"ev": "ask", "id": id, "kind": kind, "text": text, "seconds": seconds}));
    }

    /// The consent question before the first frame. Waits for its answer: a
    /// stop, or a window that is gone, is never a yes.
    pub fn consent(self: &Rc<Self>) -> consent::Ask {
        let ui = self.clone();
        Box::new(move |question: &str, idle: &mut dyn FnMut()| {
            // Without the part about the keys of a terminal.
            let text = question.split(" Press Enter").next().unwrap_or(question);
            let answer = ui.wait_for_yes(CONSENT_ID, "consent", text, idle);
            Some(if answer { "yes" } else { "no" }.to_string())
        })
    }

    /// The question before the first Drive task (`consent::drive`).
    pub fn drive_consent(&self) -> bool {
        self.wait_for_yes(DRIVE_ID, "drive", DRIVE_QUESTION, &mut || {})
    }

    /// Ask, and wait for the answer to this question; `idle` runs meanwhile
    /// (it keeps the connection to the brain open).
    fn wait_for_yes(&self, wanted: &str, kind: &str, text: &str, idle: &mut dyn FnMut()) -> bool {
        self.ask(wanted, kind, text, None);
        let answer = loop {
            match self.replies.recv_timeout(Duration::from_millis(50)) {
                Err(RecvTimeoutError::Timeout) => idle(),
                Ok(Reply::Answer { id, yes }) if id == wanted => {
                    self.note(json!({"ev": "answer", "id": id, "yes": yes}));
                    break yes;
                }
                Ok(Reply::Answer { .. }) => {}
                Ok(Reply::Stop) | Err(RecvTimeoutError::Disconnected) => {
                    self.stopped.set(true);
                    break false;
                }
            }
        };
        self.emit(json!({"ev": "unask"}));
        answer
    }

    /// Hand pending window replies to the session before reading a brain
    /// event that could act. Also used when displaying what the brain sent.
    pub fn sync_replies<T: Transport>(&self, c: &mut Client<T>) -> Result<(), String> {
        loop {
            match self.replies.try_recv() {
                Ok(Reply::Answer { id, yes }) => {
                    self.note(json!({"ev": "answer", "id": id, "yes": yes}));
                    c.answer(&id, yes)?
                }
                Ok(Reply::Stop) | Err(TryRecvError::Disconnected) => {
                    if !self.stopped.replace(true) {
                        self.note(json!({"ev": "stop", "text": "the user pressed Stop, or the bar is gone"}));
                        c.stop()?;
                    }
                    break;
                }
                Err(TryRecvError::Empty) => break,
            }
        }
        Ok(())
    }

    /// Between two brain messages: hand the window's answers to the session
    /// and show what is new.
    pub fn sync<T: Transport>(&self, c: &mut Client<T>, event: Option<&BrainEvent>) -> Result<(), String> {
        // A tuple pattern evaluates both expressions, including the OS
        // title query, even when no record is enabled. Only read for a record.
        if let Some(record) = &self.record {
            if let Some(title) = (self.front)() {
                record.window(&title);
            }
        }
        self.sync_replies(c)?;
        c.expire_questions()?;
        for label in &c.labels[self.labels.replace(c.labels.len())..] {
            self.emit(json!({"ev": "status", "text": label}));
        }
        for by in &c.interrupted_by[self.interrupted.replace(c.interrupted_by.len())..] {
            self.note(json!({"ev": "interrupted", "by": by}));
        }
        match event {
            Some(BrainEvent::TaskUpdated(t)) => self.observe_task(t),
            Some(BrainEvent::Commands(batch)) => {
                let redacted = |cmd: &crate::protocol::WireCommand| (cmd.cmd_id.clone(), without_typed_text(&cmd.line));
                let lines: Vec<(String, String)> = batch.cmds.iter().map(redacted).collect();
                // All of them, also those the window does not show (inspect, wait, note).
                for ((_, line), cmd) in lines.iter().zip(&batch.cmds) {
                    let frame = cmd.frame_seq.or(cmd.seq).or(batch.frame_seq);
                    self.note(json!({"ev": "command", "text": line, "frame": frame}));
                }
                *self.lines.borrow_mut() = lines;
            }
            Some(BrainEvent::Safety(s)) if s.outcome.as_deref() == Some("block") => {
                let reason = without_typed_text(s.reason.as_deref().unwrap_or("no reason given"));
                self.note(json!({"ev": "refused", "text": reason}));
                *self.problem.borrow_mut() = Some(format!("Freefall refused a step: {reason}"));
            }
            Some(BrainEvent::Error(e)) => {
                self.note(json!({"ev": "error", "text": e.message}));
                *self.error.borrow_mut() = Some(without_typed_text(&e.message));
            }
            _ => {}
        }
        for r in &c.results[self.results.replace(c.results.len())..] {
            let lines = self.lines.borrow();
            let line = lines
                .iter()
                .find(|(id, _)| *id == r.cmd_id)
                .map_or("a step", |(_, l)| l);
            self.note(json!({"ev": "result", "text": line, "ok": r.ok, "error": r.error}));
            let Some(error) = &r.error else { continue };
            *self.problem.borrow_mut() = Some(format!("{line} did not work: {error}"));
        }
        if let Some(BrainEvent::Commands(batch)) = event {
            for cmd in &batch.cmds {
                if let Some(text) = done_text(&cmd.line) {
                    self.emit(json!({"ev": "say", "text": text}));
                } else if crate::lines::parse(&cmd.line).is_ok_and(|line| line.posts_input()) {
                    let mut step = json!({"ev": "step", "text": without_typed_text(&cmd.line)});
                    if let Some((x, y)) = c.lands_at(cmd) {
                        step["x"] = json!(x.round());
                        step["y"] = json!(y.round());
                    }
                    self.emit(step);
                }
            }
        }
        for text in &c.said[self.said.replace(c.said.len())..] {
            self.emit(json!({"ev": "say", "text": text}));
        }
        self.show(c.question());
        Ok(())
    }

    fn show(&self, question: Option<&ConfirmRequest>) {
        let id = question.map(|q| q.confirm_id.clone());
        if *self.shown.borrow() == id {
            return;
        }
        match question {
            Some(q) => self.ask(&q.confirm_id, "step", &q.summary, Some(q.countdown_s)),
            None => self.emit(json!({"ev": "unask"})),
        }
        *self.shown.borrow_mut() = id;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_a_plain_true_is_a_yes() {
        let answer = |yes| Some(Reply::Answer { id: "k".into(), yes });
        assert_eq!(parse_reply(r#"{"answer":"k","yes":true}"#), answer(true));
        for no in [r#""true""#, "1", "null", "false"] {
            assert_eq!(parse_reply(&format!(r#"{{"answer":"k","yes":{no}}}"#)), answer(false));
        }
        assert_eq!(parse_reply(r#"{"answer":"k"}"#), answer(false));
        assert_eq!(parse_reply(r#"{"stop":true}"#), Some(Reply::Stop));
        for junk in ["", "{", "[]", r#"{"yes":true}"#, r#"{"answer":7,"yes":true}"#] {
            assert_eq!(parse_reply(junk), None, "{junk}");
        }
    }

    #[test]
    fn a_done_line_is_what_freefall_says_last() {
        assert_eq!(done_text("done \"the list is saved\""), Some("the list is saved"));
        for none in ["done", "done \"\"", "press return", "say \"done it\""] {
            assert_eq!(done_text(none), None, "{none}");
        }
    }

    #[test]
    fn unrecorded_ui_does_not_read_the_foreground_window() {
        let (_send, receive) = channel();
        let ui = Ui::recorded(Box::new(std::io::sink()), receive, None, Vec::new(), || {
            panic!("an unrecorded task must not read the foreground window")
        });
        let (transport, _brain) = crate::transport::mem_pair();
        let mut client = Client::new(
            crate::session::ClientConfig::new("test"),
            transport,
            crate::fakes::backends(None).0,
        );
        ui.sync(&mut client, None).unwrap();
    }

    #[test]
    fn recorded_ui_keeps_the_supplied_synthetic_title() {
        let dir = std::env::temp_dir().join(format!("freefall-ui-title-{}", std::process::id()));
        std::fs::create_dir(&dir).unwrap();
        let at = "2026-12-28 12:00:00";
        let record = Record::start(&dir, at, "fixture task").unwrap();
        let (_send, receive) = channel();
        let ui = Ui::recorded(Box::new(std::io::sink()), receive, Some(record), Vec::new(), || {
            Some("fixture window".into())
        });
        let (transport, _brain) = crate::transport::mem_pair();
        let mut client = Client::new(
            crate::session::ClientConfig::new("test"),
            transport,
            crate::fakes::backends(None).0,
        );
        ui.sync(&mut client, None).unwrap();
        drop(ui);
        let lines = std::fs::read_to_string(dir.join("2026-12-28_12-00-00.jsonl")).unwrap();
        let events: Vec<Value> = lines.lines().map(|line| serde_json::from_str(line).unwrap()).collect();
        assert!(
            events
                .iter()
                .any(|e| e["ev"] == "window" && e["title"] == "fixture window")
        );
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn a_failed_run_says_why() {
        let ui = Ui::new(Box::new(std::io::sink()), channel().1);
        assert_eq!(ui.why("task stopped"), "task stopped", "nothing else is known");
        *ui.error.borrow_mut() = Some("Your credit balance is too low".into());
        assert_eq!(ui.why("task stopped"), "Your credit balance is too low");
        *ui.problem.borrow_mut() = Some("press #2 did not work: element_disabled".into());
        assert_eq!(
            ui.why("timed out"),
            "Your credit balance is too low\ntimed out\npress #2 did not work: element_disabled"
        );
    }

    #[test]
    fn the_first_line_is_the_task() {
        assert_eq!(
            parse_task(r#"{"task":" escribí \"hola\" "}"#).unwrap(),
            "escribí \"hola\""
        );
        for bad in ["", "hola", "{}", r#"{"task":"  "}"#, r#"{"task":3}"#] {
            assert!(parse_task(bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn only_terminal_user_task_outcome_counts() {
        let (_send, receive) = std::sync::mpsc::channel();
        let ui = Ui::new(Box::new(Vec::<u8>::new()), receive);
        let event = |id: i32, state: &str, origin: &str, outcome: Option<TaskOutcome>| crate::protocol::TaskUpdated {
            task_id: json!(id),
            state: state.into(),
            origin: Some(origin.into()),
            title: "test".into(),
            outcome,
        };
        ui.observe_task(&event(2, "active", "model", None));
        ui.observe_task(&event(2, "done", "model", Some(TaskOutcome::NeedsInput)));
        assert_eq!(ui.terminal_outcome.get(), None);
        ui.observe_task(&event(1, "active", "user", None));
        ui.observe_task(&event(2, "done", "model", Some(TaskOutcome::NeedsInput)));
        assert_eq!(ui.terminal_outcome.get(), None);
        ui.observe_task(&event(1, "done", "user", Some(TaskOutcome::NeedsInput)));
        assert_eq!(ui.terminal_outcome.get(), Some(TaskOutcome::NeedsInput));
        ui.observe_task(&event(1, "stopped", "user", Some(TaskOutcome::NeedsInput)));
        assert_eq!(ui.terminal_outcome.get(), Some(TaskOutcome::Stopped));
    }

    #[test]
    fn explicit_outcome_in_history_is_validated_without_reading_result() {
        let got = earlier_tasks(
            r#"{"earlier":[
            {"request":"a","result":"?","outcome":"completed"},
            {"request":"b","result":"no punctuation","outcome":"needs_input"},
            {"request":"c","result":"?","outcome":true},
            {"request":"d","result":"?"},
            {"request":"e","result":"?","outcome":"stopped"}]}"#,
        );
        assert_eq!(
            got.iter().map(|t| t.outcome).collect::<Vec<_>>(),
            vec![
                Some(TaskOutcome::Completed),
                Some(TaskOutcome::NeedsInput),
                None,
                None,
                Some(TaskOutcome::Stopped)
            ]
        );
    }

    #[test]
    fn the_task_line_brings_what_was_asked_before() {
        let row = |i: usize| json!({"request": format!("r{i}"), "result": "é".repeat(700)});
        let line = json!({"task": "sí", "earlier": (0..8).map(row).collect::<Vec<_>>()}).to_string();
        let got = earlier_tasks(&line);
        assert_eq!(got.len(), 6);
        assert_eq!((got[0].request.as_str(), got[5].request.as_str()), ("r2", "r7"));
        assert_eq!(got[0].result.chars().count(), 600);
        for none in [
            r#"{"task":"x"}"#,
            r#"{"task":"x","earlier":7}"#,
            r#"{"task":"x","earlier":[{"result":"y"}]}"#,
        ] {
            assert!(earlier_tasks(none).is_empty(), "{none}");
        }
    }

    #[test]
    fn a_consent_question_needs_its_own_yes() {
        let ask = |replies: Vec<Reply>| {
            let (send, recv) = channel();
            for r in replies {
                send.send(r).unwrap();
            }
            drop(send);
            let ui = Ui::new(Box::new(std::io::sink()), recv);
            let answer = ui.consent()("Freefall sends your screen. Press Enter to accept: ", &mut || {});
            (answer.unwrap(), ui.stopped())
        };
        let answer = |id: &str, yes| Reply::Answer { id: id.into(), yes };
        assert_eq!(ask(vec![answer(CONSENT_ID, true)]), ("yes".into(), false));
        assert_eq!(ask(vec![answer(CONSENT_ID, false)]), ("no".into(), false));
        assert_eq!(ask(vec![answer("other", true), Reply::Stop]), ("no".into(), true));
        assert_eq!(ask(vec![]), ("no".into(), true), "the window is gone");
        // The yes to sharing the screen is no yes to the mouse and keyboard.
        for (replies, want) in [
            (vec![answer(DRIVE_ID, true)], true),
            (vec![answer(CONSENT_ID, true), answer(DRIVE_ID, false)], false),
            (vec![answer(CONSENT_ID, true)], false),
        ] {
            let (send, recv) = channel();
            replies.into_iter().for_each(|r| send.send(r).unwrap());
            drop(send);
            assert_eq!(Ui::new(Box::new(std::io::sink()), recv).drive_consent(), want);
        }
    }
}
