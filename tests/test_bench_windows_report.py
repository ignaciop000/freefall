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


if __name__ == "__main__":
    unittest.main()
