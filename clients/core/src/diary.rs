//! `bitacora.md`: the bar's tasks as one text to read, a section per task,
//! made from its record (`record.rs`) and the console lines the brain keeps
//! (`brain/sent_images.py`). In Spanish, like the name its user gave it.

use std::io::Write;
use std::path::Path;

use serde_json::Value;

pub const FILE: &str = "bitacora.md";
/// A file this large is set aside under the name of its last task, and a new one begun.
const FULL: usize = 1_000_000;
const TITLE: &str = "# Bitácora de Freefall\n\nUna sección por tarea, la más nueva al final. Los comandos son los que se escribieron en una consola.\n";

/// One line, short enough to read.
fn plain(text: &str, most: usize) -> String {
    let text = text.split_whitespace().collect::<Vec<_>>().join(" ");
    let mut cut: String = text.chars().take(most).collect();
    if cut.len() < text.len() {
        cut.push('…');
    }
    // What a page or a model wrote is not markup here.
    cut.replace('<', "&lt;")
}

fn code(text: &str) -> String {
    let text = text.split_whitespace().collect::<Vec<_>>().join(" ");
    if text.contains('`') {
        format!("`` {text} ``")
    } else {
        format!("`{text}`")
    }
}

fn seconds(clock: &str) -> Option<i64> {
    let mut parts = clock.split(':').map(|p| p.parse::<i64>().ok());
    let (h, m, s) = (parts.next()??, parts.next()??, parts.next()??);
    parts.next().is_none().then_some(h * 3600 + m * 60 + s)
}

fn clock(s: i64) -> String {
    let s = s.rem_euclid(86400);
    format!("{:02}:{:02}:{:02}", s / 3600, s / 60 % 60, s % 60)
}

/// What to say of one event; None for what only fills the record.
fn event(e: &Value, asked_at: &mut f64) -> Option<String> {
    let text = e["text"].as_str().unwrap_or_default();
    let t = e["t"].as_f64().unwrap_or_default();
    Some(match e["ev"].as_str()? {
        "window" => format!("Ventana: {}", plain(e["title"].as_str()?, 120)),
        "say" => format!("**Dijo:** {}", plain(text, 1500)),
        "command" => {
            let (verb, rest) = text.split_once(' ').unwrap_or((text, ""));
            match verb {
                "note" => format!("Anotó: {}", plain(rest.trim_matches('"'), 800)),
                "click" | "double" | "drag" | "scroll" | "open" | "press" | "hold" if text != "press return" => {
                    format!("Hizo: {}", code(text))
                }
                _ => return None,
            }
        }
        "ask" => {
            *asked_at = t;
            if text.contains("(in a console") {
                return None; // the console line has the whole command
            }
            format!("**Pidió permiso:** {}", plain(text, 400))
        }
        "answer" => {
            let what = if e["yes"] == true { "Aprobaste" } else { "Rechazaste" };
            format!("**{what}** a los {:.0} s", t - *asked_at)
        }
        "refused" => format!("No se hizo, por seguridad: {}", plain(text, 200)),
        "interrupted" => format!("Interrumpido por vos: {}", plain(e["by"].as_str()?, 60)),
        "stop" => "Frenado desde la barra".into(),
        "error" => format!("Error: {}", plain(text, 300)),
        "result" if e["ok"] == false => format!(
            "Falló: {} ({})",
            code(text),
            plain(e["error"].as_str().unwrap_or_default(), 200)
        ),
        _ => return None,
    })
}

fn console(line: &str) -> String {
    for (label, words) in [
        ("asked: ", "**Pidió permiso para:** "),
        ("refused: ", "No se ejecutó, por seguridad: "),
        ("checked first: ", "Lo revisó antes de ejecutarlo: "),
        ("repeated: ", "No lo repitió: "),
    ] {
        if let Some(rest) = line.strip_prefix(label) {
            return format!("{words}{}", code(rest));
        }
    }
    match line.strip_prefix("told: ") {
        Some(rest) => format!("Aviso a Freefall: {}", plain(rest, 300)),
        None => format!("Ejecutó: {}", code(line)),
    }
}

/// The section of one task; None when the record is not one.
pub fn section(name: &str, record: &str, ran: &str) -> Option<String> {
    let events: Vec<Value> = record.lines().filter_map(|l| serde_json::from_str(l).ok()).collect();
    let task = events.iter().find(|e| e["ev"] == "task")?;
    let at = task["at"].as_str()?;
    let began = seconds(at.split_once(' ')?.1)?;
    let mut rows: Vec<(i64, String)> = Vec::new();
    let mut asked_at = 0.0;
    for e in &events {
        if let Some(row) = event(e, &mut asked_at) {
            rows.push((began + e["t"].as_f64().unwrap_or_default() as i64, row));
        }
    }
    let mut left = Vec::new();
    for line in ran.lines() {
        let Some((when, line)) = line.split_once(' ') else {
            continue;
        };
        let Some(mut when) = seconds(when) else { continue };
        if when < began - 60 {
            when += 86400; // past midnight
        }
        match line.strip_prefix("in place: ") {
            Some(what) => left.push(format!("- {}\n", code(what))),
            None => rows.push((when, console(line))),
        }
    }
    rows.sort_by_key(|(when, _)| *when);
    let end = events.iter().rev().find(|e| e["ev"] == "end");
    let result = match end {
        Some(e) if e["ok"] == true => "terminó".to_string(),
        Some(e) => format!("no terminó: {}", plain(e["text"].as_str().unwrap_or_default(), 300)),
        None => "se cortó sin cierre".to_string(),
    };
    let lasted = events.iter().filter_map(|e| e["t"].as_f64()).fold(0.0, f64::max);
    let asks = events
        .iter()
        .filter(|e| e["ev"] == "ask" && e["kind"] == "step")
        .count();
    let mut out = format!(
        "\n## {at} · {}\n<!-- {name} -->\n\n- **Resultado:** {result}\n- **Duración:** {lasted:.0} s · **Preguntas:** {asks}\n- **Capturas:** [{name}]({name}/)\n\n",
        plain(task["text"].as_str().unwrap_or_default(), 200)
    );
    for (when, row) in rows {
        out += &format!("- {} {row}\n", clock(when));
    }
    if !left.is_empty() {
        out += "\n**Cambios de Freefall que siguen puestos:**\n\n";
        out.extend(left);
    }
    Some(out)
}

/// Add the tasks that are newer than the last one in the file: also one whose
/// client was killed, and at first all that are kept. What was edited or
/// deleted in the file stays so. `running` is left for later.
pub fn update(dir: &Path, running: Option<&str>) -> std::io::Result<()> {
    let path = dir.join(FILE);
    let mut before = match std::fs::read_to_string(&path) {
        Ok(text) => text,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => String::new(),
        Err(e) => return Err(e), // not ours to write over
    };
    let last = before
        .rsplit("<!-- ")
        .find_map(|p| p.split_once(" -->").map(|(n, _)| n.to_string()))
        .unwrap_or_default();
    if before.len() > FULL {
        let old = dir.join(format!("bitacora-{last}.md"));
        if !old.exists() && !last.contains(['/', '\\', ':']) {
            std::fs::rename(&path, old)?;
            before.clear();
        }
    }
    let mut names: Vec<String> = std::fs::read_dir(dir)?
        .flatten()
        .filter_map(|e| e.file_name().into_string().ok())
        .filter(|n| crate::record::is_ours(n))
        .map(|n| n.trim_end_matches(".jsonl").to_string())
        .filter(|n| *n > last && Some(n.as_str()) != running)
        .collect();
    names.sort();
    let mut text = String::new();
    for name in names {
        let record = std::fs::read_to_string(dir.join(format!("{name}.jsonl"))).unwrap_or_default();
        let ran = std::fs::read_to_string(dir.join(&name).join("console.txt")).unwrap_or_default();
        text += &section(&name, &record, &ran).unwrap_or_default();
    }
    if text.is_empty() {
        return Ok(());
    }
    let mut options = std::fs::OpenOptions::new();
    options.create(true).append(true);
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
    let mut file = options.open(&path)?;
    if before.is_empty() {
        text = format!("{TITLE}{text}");
    }
    file.write_all(text.as_bytes())
}

#[cfg(test)]
mod tests {
    use super::*;

    const RECORD: &str = r#"{"at":"2026-12-24 14:15:12","ev":"task","t":0.0,"text":"corregí\nesto"}
{"ev":"window","t":0.5,"title":"Scanopy <b>"}
{"ev":"command","t":1.0,"text":"wait 1000"}
{"ev":"command","t":1.5,"text":"click 5 5"}
{"ev":"ask","kind":"step","t":20.0,"text":"type [typed 9 chars] (in a console: it changes)"}
{"ev":"answer","t":118.2,"yes":true}
{"ev":"command","t":119.0,"text":"type [typed 9 chars]"}
{"ev":"say","t":130.0,"text":"Listo."}
{"ev":"end","ok":true,"t":131.0,"text":""}
"#;

    #[test]
    fn a_task_reads_in_order_with_its_commands() {
        let ran = "14:15:32 asked: rm `x`\n14:17:11 rm `x`\n14:17:12 told: again\n14:17:20 in place: /etc/x: A\n";
        let text = section("2026-12-24_14-15-12", RECORD, ran).unwrap();
        let rows: Vec<&str> = text.lines().filter(|l| l.starts_with("- 14:")).collect();
        assert_eq!(
            rows,
            [
                "- 14:15:12 Ventana: Scanopy &lt;b>",
                "- 14:15:13 Hizo: `click 5 5`",
                "- 14:15:32 **Pidió permiso para:** `` rm `x` ``",
                "- 14:17:10 **Aprobaste** a los 98 s",
                "- 14:17:11 Ejecutó: `` rm `x` ``",
                "- 14:17:12 Aviso a Freefall: again",
                "- 14:17:22 **Dijo:** Listo.",
            ]
        );
        assert!(text.contains("· corregí esto\n") && text.contains("**Resultado:** terminó"));
        assert!(text.contains("**Preguntas:** 1") && text.ends_with("siguen puestos:**\n\n- `/etc/x: A`\n"));
        assert_eq!(section("x", "nothing", ""), None);
    }

    #[test]
    fn each_task_is_added_once_and_the_users_edits_stay() {
        let d = std::env::temp_dir().join(format!("freefall-diary-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&d);
        std::fs::create_dir_all(&d).unwrap();
        let (a, b) = ("2026-12-24_14-15-12", "2026-12-24_14-21-53");
        let read = || std::fs::read_to_string(d.join(FILE)).unwrap();
        for name in [a, b] {
            std::fs::write(d.join(format!("{name}.jsonl")), RECORD).unwrap();
        }
        update(&d, Some(b)).unwrap();
        assert!(read().starts_with("# Bit") && read().contains(a) && !read().contains(b));
        std::fs::write(d.join(FILE), read().replace("Listo.", "mío")).unwrap();
        update(&d, None).unwrap();
        update(&d, None).unwrap();
        assert_eq!(read().matches("\n## ").count(), 2);
        assert!(read().contains("mío"));
        // A full one is set aside, not cut.
        std::fs::write(d.join(FILE), format!("{}{}", "x".repeat(FULL), read())).unwrap();
        let c = "2026-12-24_15-00-00";
        std::fs::write(d.join(format!("{c}.jsonl")), RECORD).unwrap();
        update(&d, None).unwrap();
        assert!(d.join(format!("bitacora-{b}.md")).is_file());
        assert!(read().contains(c) && !read().contains(b));
        std::fs::remove_dir_all(d).unwrap();
    }
}
