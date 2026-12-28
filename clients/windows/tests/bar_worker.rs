//! Actual Windows worker binary, fake backends and synthetic loopback brain.
//! No native desktop, WPF, clipboard or model. Python parses the same JSON
//! lines the bar uses; this runs on any OS when FREEFALL_PYTHON is set.

use std::path::PathBuf;
use std::process::Command;

#[test]
fn the_bar_worker_stdio_contract() {
    let Ok(python) = std::env::var("FREEFALL_PYTHON") else {
        eprintln!("skipped: set FREEFALL_PYTHON to a Python with the brain installed");
        return;
    };
    let script = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("..")
        .join("scripts")
        .join("bar_worker_fixture.py");
    let output = Command::new(python)
        .arg(script)
        .args(["--client", env!("CARGO_BIN_EXE_freefall-windows")])
        .output()
        .expect("run the portable bar worker fixture");
    assert!(
        output.status.success(),
        "stdout:\n{}\nstderr:\n{}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    let stdout = String::from_utf8(output.stdout).unwrap();
    let expected: Vec<_> = [
        "drive_denied",
        "drive_eof",
        "dry_run",
        "step_approved",
        "step_stop",
        "step_eof",
        "pipe_backpressure",
    ]
    .into_iter()
    .map(|case| format!("PASS {case}"))
    .collect();
    assert_eq!(stdout.lines().collect::<Vec<_>>(), expected, "{stdout}");
    print!("{stdout}");
}
