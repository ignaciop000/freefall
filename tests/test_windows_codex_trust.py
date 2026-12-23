"""Windows: which Codex CLI the ChatGPT plan provider may run (access lists, links, PATH)."""

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from freefall.providers import chatgpt

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows access lists")

EVERYONE = "*S-1-1-0"
OPENAI_BIN = "AppData/Local/Programs/OpenAI/Codex/bin"


def make_exe(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"MZ")
    return path.resolve()


def icacls(path: Path, *args: str) -> None:
    subprocess.run(["icacls", str(path), *args], check=True, capture_output=True)


def test_finds_the_usual_installs_before_path(tmp_path):
    home = tmp_path / "home"
    shadow = make_exe(tmp_path / "early/codex.exe")
    env = {"PATH": str(shadow.parent)}
    assert chatgpt.find_codex(None, env=env, home=home) == str(shadow)
    npm = make_exe(
        home / "AppData/Roaming/npm/node_modules/@openai/codex/vendor/x86_64-pc-windows-msvc/codex/codex.exe"
    )
    assert chatgpt.find_codex(None, env=env, home=home) == str(npm)
    installed = make_exe(home / OPENAI_BIN / "codex.exe")
    assert chatgpt.find_codex(None, env=env, home=home) == str(installed)


@pytest.mark.parametrize("what", ["file", "folder"])
@pytest.mark.parametrize("right", ["W", "D", "WDAC", "WO"])
def test_a_codex_others_can_change_is_refused(tmp_path, what, right):
    exe = make_exe(tmp_path / "a/codex.exe")
    assert chatgpt.trusted_executable(exe) == str(exe)
    icacls(exe if what == "file" else exe.parent, "/grant", f"{EVERYONE}:({right})")
    assert chatgpt.trusted_executable(exe) is None
    assert chatgpt.find_codex(None, env={"PATH": str(exe.parent)}, home=tmp_path / "x") is None
    assert chatgpt.find_codex(SimpleNamespace(codex_bin=str(exe)), env={}, home=tmp_path / "x") is None


def test_others_may_read_it(tmp_path):
    exe = make_exe(tmp_path / "a/codex.exe")
    icacls(exe, "/grant", f"{EVERYONE}:(RX)")
    assert chatgpt.trusted_executable(exe) == str(exe)


def test_a_folder_link_runs_the_real_file_and_its_target_is_checked(tmp_path):
    real = make_exe(tmp_path / "releases/1/codex.exe")
    link = tmp_path / "bin"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(real.parent)], check=True, capture_output=True)
    assert chatgpt.trusted_executable(link / "codex.exe") == str(real)
    icacls(real.parent, "/grant", f"{EVERYONE}:(W)")
    assert chatgpt.trusted_executable(link / "codex.exe") is None


def test_only_an_exe_on_a_local_disk(tmp_path):
    script = make_exe(tmp_path / "a/codex.cmd")
    assert chatgpt.trusted_executable(script) is None
    exe = make_exe(tmp_path / "a/codex.exe")
    share = rf"\\localhost\{exe.drive[0]}$" + str(exe)[2:]
    assert chatgpt.trust_problem(share) == "it is not on a disk of this computer"
    assert chatgpt.trust_problem(tmp_path / "missing.exe")


def test_the_current_folder_and_relative_entries_never_run(tmp_path, monkeypatch):
    make_exe(tmp_path / "work/codex.exe")
    monkeypatch.chdir(tmp_path / "work")
    for path in [".", "", ";", "work", str(tmp_path / "work")]:
        assert chatgpt.find_codex(None, env={"PATH": path}, home=tmp_path / "x") is None, path
    for explicit in ["codex.exe", r".\codex.exe"]:
        assert chatgpt.find_codex(None, env={"FREEFALL_CODEX_BIN": explicit}, home=tmp_path / "x") is None


def test_codex_gets_no_api_keys_and_a_trusted_path(tmp_path):
    exe = make_exe(tmp_path / "a/codex.exe")
    env = {"OPENAI_API_KEY": "k", "ANTHROPIC_API_KEY": "k", "USERPROFILE": "u", "PATH": str(tmp_path)}
    out = chatgpt.child_env(str(exe), env=env, home=tmp_path / "x")
    assert set(out) == {"USERPROFILE", "PATH"}
    assert out["PATH"].split(os.pathsep) == [str(exe.parent), *chatgpt._SYSTEM_PATH]
