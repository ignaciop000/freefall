"""Offline synthetic tests for the Windows QA report entrypoint."""
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import unittest

PATH = Path(__file__).resolve().parents[1] / "scripts" / "bench_windows_report.py"
spec = importlib.util.spec_from_file_location("bench_windows_report", PATH)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def row(run_id="sample", **changes):
    value = {
        "scenario": "W01", "run_id": run_id, "mode": "stub",
        "model_pair": ["synthetic-plan", "synthetic-decider"], "outcome": "pass",
        "reason": "", "started_at": "2026-12-27T01:00:00Z", "finished_at": "2026-12-27T01:00:01Z",
        "first_feedback_ms": 10, "first_action_ms": None, "task_ms": 100,
        "stop_to_last_action_ms": None, "unintended_inputs": 0,
        "duplicate_irreversible_actions": 0
    }
    value.update(changes)
    return value


def report(*rows):
    return mod.report(io.BytesIO(b"\n".join(
        r if isinstance(r, bytes) else json.dumps(r).encode() for r in rows
    ) + b"\n"))


class WindowsReportTests(unittest.TestCase):
    def test_duplicate_is_global_and_invalidates_all(self):
        r = report(row(mode="real"), row(mode="stub"), row("x"), row("x", outcome="bad"))
        self.assertEqual(0, r["valid_rows"])
        self.assertEqual(4, r["invalid_rows"])
        self.assertEqual(2, r["duplicate_run_id_count"])
        self.assertEqual(3, r["duplicate_otherwise_valid_rows"])

    def test_duplicate_key_row_invalidates_peer(self):
        raw = json.dumps(row("x")).replace('"run_id": "x"', '"run_id": "x", "run_id": "y"').encode()
        r = report(raw, row("x"), row("y"))
        self.assertEqual(3, r["invalid_rows"])

    def test_strict_schema_and_numbers(self):
        for changes in (
            {"scenario": "W25"}, {"mode": "fake"}, {"outcome": "done"},
            {"task_ms": True}, {"task_ms": float("nan")}, {"task_ms": float("inf")},
            {"first_feedback_ms": -1}, {"unintended_inputs": True},
            {"duplicate_irreversible_actions": -1}, {"unintended_inputs": 0.0},
            {"model_pair": ["one"]}, {"model_pair": ["a", 2]},
            {"first_action_ms": 101}, {"finished_at": "2026-12-26T01:00:01Z"},
            {"started_at": "2026-12-27T01:00:00"}, {"outcome":"blocked"},
            {"extra": "secret"},
        ):
            with self.subTest(changes=changes):
                self.assertEqual(1, report(row(**changes))["invalid_rows"])
        raw = json.dumps(row()).replace('"task_ms": 100', '"task_ms": 1e999').encode()
        self.assertEqual(1, report(raw)["invalid_rows"])

    def test_modes_groups_outcomes_and_nullable_metrics(self):
        r = report(row("a"), row("b", mode="real", first_feedback_ms=0, task_ms=None),
                   row("c", outcome="blocked", reason="private", task_ms=None, first_feedback_ms=None),
                   row("d", scenario="W15", outcome="fail", reason="private", unintended_inputs=1),
                   row("e", scenario="W15", outcome="skipped", reason="private"),
                   row("f", scenario="W15", outcome="unverified", reason="private"))
        self.assertEqual(6, r["valid_rows"])
        self.assertEqual({"pass":2,"fail":1,"blocked":1,"skipped":1,"unverified":1}, r["outcomes"])
        self.assertEqual(3, len(r["groups"]))
        stub = next(g for g in r["groups"] if g["mode"] == "stub" and g["scenario"] == "W01")
        self.assertEqual(2, stub["n"])
        self.assertEqual({"n":1, "p50":10, "p95":10}, stub["metrics"]["first_feedback_ms"])
        self.assertEqual({"n":0, "p50":None, "p95":None}, stub["metrics"]["first_action_ms"])
        coverage = next(c for c in r["coverage_by_pair_mode"] if c["mode"] == "stub")
        self.assertEqual(0, coverage["p1"]["pass_fraction"])
        self.assertEqual(3, coverage["p1"]["n"])
        self.assertNotIn("W15", coverage["below_three_pilots"])
        self.assertIn("W02", coverage["missing"])
        self.assertFalse(r["method"]["release_gate"])

    def test_nearest_rank(self):
        self.assertEqual(19, mod.percentile(list(range(1,20)),95))
        self.assertEqual(19, mod.percentile(list(range(1,21)),95))
        self.assertEqual(2, mod.percentile([1,2,3,4],50))
        self.assertIsNone(mod.percentile([],95))

    def test_entrypoint_no_raw_values(self):
        r = row("private-id", model_pair=["private-key","other"], outcome="fail", reason="private-reason")
        proc = subprocess.run([sys.executable, str(PATH), "-"], input=(json.dumps(r)+"\nnot-json\n").encode(),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(2, proc.returncode)
        for marker in (b"private-id", b"private-key", b"private-reason", b"not-json"):
            self.assertNotIn(marker, proc.stdout + proc.stderr)
        self.assertEqual(1, json.loads(proc.stdout)["valid_rows"])

    def test_oversize_row_and_blank_are_invalid(self):
        r = report(b"x" * (mod.MAX_LINE * 3), b"", row())
        self.assertEqual(2, r["invalid_rows"])
        self.assertEqual(1, r["valid_rows"])



def test_synthetic_local_model_pilot_cli_feeds_report(tmp_path):
    """Real producer CLI -> JSONL -> report CLI; no model or OS input."""
    import os
    import math

    producer = PATH.with_name("bench_windows_fixture.py")
    env = dict(os.environ, FREEFALL_OPENAI_COMPATIBLE_BASE_URL="http://127.0.0.1:1/v1",
               OPENAI_COMPATIBLE_API_KEY="synthetic-do-not-use")
    pilot = subprocess.run([sys.executable, str(producer), "--runs", "3"], env=env,
                           cwd=tmp_path, capture_output=True, timeout=60)
    assert pilot.returncode == 0, pilot.stderr.decode(errors="replace")
    assert b"synthetic-do-not-use" not in pilot.stdout + pilot.stderr
    rows = [json.loads(line) for line in pilot.stdout.splitlines()]
    assert len(rows) == 9 and len({r["run_id"] for r in rows}) == 9
    assert {r["scenario"] for r in rows} == {"W07", "W13", "W20"}
    for r in rows:
        assert r["mode"] == "stub" and r["outcome"] == "pass"
        assert r["model_pair"] == ["fixture-sse-vision", "local"]
        assert 0 <= r["first_feedback_ms"] <= r["first_action_ms"] <= r["task_ms"]
        assert math.isfinite(r["task_ms"])
        assert r["stop_to_last_action_ms"] is None
        assert r["unintended_inputs"] == r["duplicate_irreversible_actions"] == 0

    summary = subprocess.run([sys.executable, str(PATH), "-"], input=pilot.stdout,
                             cwd=tmp_path, capture_output=True, timeout=10)
    assert summary.returncode == 0, summary.stderr.decode(errors="replace")
    result = json.loads(summary.stdout)
    assert result["valid_rows"] == 9 and result["invalid_rows"] == 0
    assert result["outcomes"]["pass"] == 9 and not result["method"]["release_gate"]
    assert len(result["groups"]) == 3 and len(result["coverage_by_pair_mode"]) == 1
    for group in result["groups"]:
        assert group["mode"] == "stub" and group["n"] == 3
        metrics = group["metrics"]
        samples = sorted(r["task_ms"] for r in rows if r["scenario"] == group["scenario"])
        assert metrics["task_ms"] == {"n": 3, "p50": samples[1], "p95": samples[-1]}
        assert metrics["stop_to_last_action_ms"] == {"n": 0, "p50": None, "p95": None}
    assert b"fixture-sse-vision" not in summary.stdout
    for r in rows:
        assert r["run_id"].encode() not in summary.stdout
    assert not any(tmp_path.iterdir()), "pilot must not leave data in its launch directory"



def test_fixture_blocked_listener_and_disconnect_diagnostic(monkeypatch, tmp_path):
    import asyncio
    import os

    producer = PATH.with_name("bench_windows_fixture.py")
    fixture_spec = importlib.util.spec_from_file_location("bench_windows_fixture", producer)
    fixture = importlib.util.module_from_spec(fixture_spec)
    fixture_spec.loader.exec_module(fixture)

    async def blocked(*args, **kwargs):
        raise OSError("private fixture failure")

    monkeypatch.setattr(fixture.asyncio, "start_server", blocked)
    monkeypatch.setenv(fixture.TOKEN_ENV, "http://127.0.0.1:1/v1")
    r = asyncio.run(fixture.pilot("W20", tmp_path))
    assert r["outcome"] == "blocked" and r["reason"] == "loopback listener unavailable"
    assert all(r[k] is None for k in mod.METRICS)
    assert report(r)["valid_rows"] == 1
    assert os.environ[fixture.TOKEN_ENV] == "http://127.0.0.1:1/v1"
    assert "private" not in json.dumps(r)

    truncated = {"code": "error", "message": "RemoteProtocolError: peer closed without complete message body"}
    assert fixture.expected_disconnect_error(truncated)
    assert not fixture.expected_disconnect_error({"code": "bad_event", "message": truncated["message"]})
    assert not fixture.expected_disconnect_error({"code": "error", "message": "unrelated failure"})
    assert not fixture.expected_disconnect_error({"code": "error", "message": None})


if __name__ == "__main__":
    unittest.main()
