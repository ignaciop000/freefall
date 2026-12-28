"""The bar for Windows (clients/windows/bar): it builds with the compiler that
ships with Windows, and only talks to the client."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

BAR = Path(__file__).resolve().parents[1] / "clients/windows/bar"
SOURCE = (BAR / "FreefallBar.cs").read_text("utf-8")
CSC = Path(os.environ.get("WINDIR", ""), "Microsoft.NET/Framework64/v4.0.30319/csc.exe")


def test_it_starts_the_client_in_drive_mode_and_gives_no_consent_itself():
    assert re.findall(r"--mode [\w-]+", SOURCE) == ["--mode drive"]
    # The task goes through stdin and the consent is the user's to give.
    assert "--yes" not in SOURCE and "--text" not in SOURCE
    assert "--show-password-managers" not in SOURCE


def test_agent_input_is_told_apart_by_the_tag_of_the_client():
    rust = (BAR.parents[1] / "core/src/safety.rs").read_text("utf-8")
    tag = int(re.search(r"EVENT_TAG: i64 = (0x[0-9A-F_]+)", rust).group(1).replace("_", ""), 16)
    assert int(re.search(r"ToInt64\(\) == (0x[0-9A-F]+)", SOURCE).group(1), 16) == tag


def test_follow_up_display_uses_explicit_terminal_outcome_only():
    assert 'question = ok && outcome == "needs_input";' in SOURCE
    assert 'all.Contains("?")' not in SOURCE
    assert 'Str(m, "outcome")' in SOURCE and 'row["outcome"] = t.Outcome' in SOURCE
    assert "if (killAt != DateTime.MaxValue && ran) { ok = false;" in SOURCE


def test_stopping_blocks_queued_bar_events_and_replies_before_ui_changes():
    handle = SOURCE.split("void Handle(Dictionary<string, object> m)", 1)[1].split("void Ask(", 1)[0]
    assert "BarProtocol.CanHandle(killAt != DateTime.MaxValue, ev)" in handle
    assert handle.index("BarProtocol.CanHandle") < handle.index("switch (ev)")
    reply = SOURCE.split("void Reply(bool ok)", 1)[1].split("void StopRun()", 1)[0]
    assert "BarProtocol.CanReply(killAt != DateTime.MaxValue" in reply
    assert reply.index("BarProtocol.CanReply") < reply.index("run.Answer")
    stop = SOURCE.split("void StopRun()", 1)[1].split("void Tick()", 1)[0]
    assert stop.index("killAt = DateTime.Now.AddSeconds(4)") < stop.index("CloseAsk()")


@pytest.mark.skipif(not CSC.is_file(), reason="needs the C# compiler of .NET Framework")
def test_the_bar_builds(tmp_path):
    r = subprocess.run(
        ["cmd", "/d", "/c", str(BAR / "build.cmd"), str(tmp_path)], capture_output=True, text=True, timeout=120
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert (tmp_path / "FreefallBar.exe").is_file()


@pytest.mark.skipif(not CSC.is_file(), reason="needs the C# compiler of .NET Framework")
def test_bar_stop_policy_headless(tmp_path):
    # Compile the production C# file itself, but choose the pure console test
    # entry point. No WPF application, worker, hooks or desktop are launched.
    output = tmp_path / "BarProtocolTests.exe"
    fixture = Path(__file__).with_name("fixtures") / "windows_bar_protocol.cs"
    hidden = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    args = [
        str(CSC),
        "/nologo",
        "/warnaserror+",
        "/target:exe",
        "/platform:x64",
        "/codepage:65001",
        "/main:BarProtocolTests",
        f"/out:{output}",
        f"/lib:{CSC.parent / 'WPF'}",
        "/r:PresentationFramework.dll",
        "/r:PresentationCore.dll",
        "/r:WindowsBase.dll",
        f"/r:{CSC.parent / 'System.Xaml.dll'}",
        "/r:System.Web.Extensions.dll",
        "/r:System.Drawing.dll",
        "/r:System.Windows.Forms.dll",
        str(BAR / "FreefallBar.cs"),
        str(fixture),
    ]
    compiled = subprocess.run(args, capture_output=True, text=True, timeout=120, creationflags=hidden)
    assert compiled.returncode == 0, compiled.stdout + compiled.stderr
    result = subprocess.run([str(output)], capture_output=True, text=True, timeout=15, creationflags=hidden)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "PASS bar Stop event/reply admission"
