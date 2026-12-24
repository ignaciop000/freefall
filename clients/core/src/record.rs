//! What the bar was asked and what was done, one file per task, so that a task
//! that went wrong can be looked at afterwards. `~/.freefall/bar-tasks/` on
//! this computer only: nothing here is sent anywhere, and no screenshot is
//! kept. Typed text is written as its length, except in the user's own words.

use std::cell::RefCell;
use std::fs::File;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::time::Instant;

use serde_json::{Value, json};

use crate::consent;
use crate::typed::without_typed_text;

/// The newest tasks that are kept.
const KEEP: usize = 200;

pub struct Record {
    file: RefCell<File>,
    began: Instant,
    window: RefCell<String>,
}

/// `~/.freefall/bar-tasks`
pub fn default_dir() -> Option<PathBuf> {
    consent::default_path().map(|p| p.with_file_name("bar-tasks"))
}

/// "2026-12-23 23:10:44" as a file name; None for anything else.
fn file_name(at: &str) -> Option<String> {
    let shape: String = at.chars().map(|c| if c.is_ascii_digit() { '0' } else { c }).collect();
    (shape == "0000-00-00 00:00:00").then(|| format!("{}.jsonl", at.replace(' ', "_").replace(':', "-")))
}

/// A file this module wrote: the only ones it ever deletes.
fn is_ours(name: &str) -> bool {
    name.strip_suffix(".jsonl")
        .and_then(|n| n.split_once('_'))
        .is_some_and(|(day, time)| file_name(&format!("{day} {}", time.replace('-', ":"))).is_some())
}

fn prune(dir: &Path) {
    let Ok(entries) = std::fs::read_dir(dir) else { return };
    let mut names: Vec<String> = entries
        .flatten()
        .filter_map(|e| e.file_name().into_string().ok())
        .filter(|n| is_ours(n))
        .collect();
    names.sort();
    for old in &names[..names.len().saturating_sub(KEEP)] {
        let _ = std::fs::remove_file(dir.join(old));
    }
}

impl Record {
    /// `at` is the local time the bar gives. None when there is nowhere to
    /// write: a task runs without its record.
    pub fn start(dir: &Path, at: &str, task: &str) -> Option<Self> {
        let name = file_name(at)?;
        consent::create_private_dir(dir).ok()?;
        let mut options = std::fs::OpenOptions::new();
        options.create(true).append(true);
        #[cfg(unix)]
        std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
        let file = options.open(dir.join(name)).ok()?;
        prune(dir);
        let record = Record {
            file: RefCell::new(file),
            began: Instant::now(),
            window: RefCell::new(String::new()),
        };
        record.line(json!({"ev": "task", "at": at, "text": task, "version": env!("CARGO_PKG_VERSION")}));
        Some(record)
    }

    fn line(&self, mut event: Value) {
        event["t"] = json!((self.began.elapsed().as_secs_f64() * 10.0).round() / 10.0);
        let mut file = self.file.borrow_mut();
        let _ = writeln!(file, "{event}");
        let _ = file.flush();
    }

    pub fn write(&self, mut event: Value) {
        if let Some(text) = event["text"].as_str().map(without_typed_text) {
            event["text"] = json!(text);
        }
        self.line(event);
    }

    /// The title of the window in front, when it is another one.
    pub fn window(&self, title: &str) {
        if *self.window.borrow() != title {
            *self.window.borrow_mut() = title.to_string();
            self.line(json!({"ev": "window", "title": title}));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn dir(name: &str) -> PathBuf {
        let d = std::env::temp_dir().join(format!("freefall-record-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&d);
        d
    }

    #[test]
    fn a_task_is_a_file_with_the_request_and_no_typed_text() {
        let d = dir("task");
        let r = Record::start(&d, "2026-12-23 23:10:44", "corregí los warnings").unwrap();
        r.write(json!({"ev": "ask", "text": "type \"hunter2\""}));
        r.window("a");
        r.window("a");
        r.window("b");
        let text = std::fs::read_to_string(d.join("2026-12-23_23-10-44.jsonl")).unwrap();
        assert!(
            text.contains("corregí los warnings") && text.contains("[typed 7 chars]"),
            "{text}"
        );
        assert!(!text.contains("hunter2"));
        assert_eq!(text.lines().count(), 4, "a window once: {text}");
        std::fs::remove_dir_all(d).unwrap();
    }

    #[test]
    fn the_time_is_only_ever_a_time() {
        for bad in [
            "",
            "../../x",
            "2026-12-23",
            "2026-12-23 23:10:44/..",
            "2026/12/23 23:10:44",
        ] {
            assert_eq!(file_name(bad), None, "{bad}");
        }
    }

    #[test]
    fn only_old_tasks_are_deleted() {
        let d = dir("prune");
        std::fs::create_dir_all(&d).unwrap();
        std::fs::write(d.join("0000 mine.txt"), "x").unwrap();
        for i in 0..KEEP + 5 {
            let name = file_name(&format!("2026-12-01 00:{:02}:{:02}", i / 60, i % 60)).unwrap();
            std::fs::write(d.join(name), "x").unwrap();
        }
        prune(&d);
        assert!(d.join("0000 mine.txt").is_file());
        assert!(!d.join("2026-12-01_00-00-04.jsonl").exists() && d.join("2026-12-01_00-00-05.jsonl").exists());
        assert_eq!(std::fs::read_dir(&d).unwrap().count(), KEEP + 1);
        std::fs::remove_dir_all(d).unwrap();
    }
}
