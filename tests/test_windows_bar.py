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
    assert 'if (killAt != DateTime.MaxValue && ran) { ok = false;' in SOURCE


@pytest.mark.skipif(not CSC.is_file(), reason="needs the C# compiler of .NET Framework")
def test_the_bar_builds(tmp_path):
    r = subprocess.run(
        ["cmd", "/d", "/c", str(BAR / "build.cmd"), str(tmp_path)], capture_output=True, text=True, timeout=120
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert (tmp_path / "FreefallBar.exe").is_file()
