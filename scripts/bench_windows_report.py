#!/usr/bin/env python3
"""Validate Windows QA JSONL and summarize synthetic or real fixture observations.

Usage: python scripts/bench_windows_report.py input.jsonl
Outputs JSON (never echoes raw rows, run IDs, reasons or model strings).
This is descriptive coverage, not a release gate or a model benchmark runner.

Schema: exactly scenario (W01-W24), run_id (unique across all modes),
model_pair ([planner, decider]), mode (real/stub), outcome, reason,
started_at/finished_at (ISO8601 with timezone), first_feedback_ms,
first_action_ms, task_ms, stop_to_last_action_ms (nonnegative finite or null),
unintended_inputs and duplicate_irreversible_actions (nonnegative integers).
Reason may be empty only for a pass. First clocks cannot exceed measured
task duration if present. Stop latency is relative to stop, and wall clock
timestamps do not substitute for monotonic task timing. Every metric has its
own non-null sample count, including observations from failed runs.
Use synthetic, non-secret model aliases: the pair digest avoids echoing names,
but is not encryption. Keep original evidence private. A malformed row cannot
supply a reliable run ID if it is not parseable JSON.
Exit 2 means some rows were rejected; valid rows remain in the output.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime
import hashlib
import json
import math
import re
import sys

SCENARIOS = tuple(f"W{i:02d}" for i in range(1, 25))
MODES = ("real", "stub")
OUTCOMES = ("pass", "fail", "blocked", "skipped", "unverified")
METRICS = ("first_feedback_ms", "first_action_ms", "task_ms", "stop_to_last_action_ms")
ACCIDENTS = ("unintended_inputs", "duplicate_irreversible_actions")
FIELDS = {"scenario", "run_id", "model_pair", "mode", "outcome", "reason",
          "started_at", "finished_at", *METRICS, *ACCIDENTS}
MAX_LINE = 64 * 1024
MAX_TEXT = 4096
TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)\Z")


def bounded_lines(stream):
    while True:
        line = stream.readline(MAX_LINE + 1)
        if not line:
            return
        if len(line) <= MAX_LINE:
            yield line
            continue
        while line and not line.endswith(b"\n"):
            line = stream.readline(MAX_LINE + 1)
        yield None


def is_text(value, *, empty=False):
    return isinstance(value, str) and (empty or bool(value.strip())) and len(value) <= MAX_TEXT


def timestamp(value):
    if not isinstance(value, str) or not TIMESTAMP.fullmatch(value):
        raise ValueError()
    return datetime.fromisoformat(value)


def parse(line):
    """Return extracted run IDs and validated row, even if other fields are invalid."""
    duplicate = False
    nonfinite = False

    def object_hook(pairs):
        nonlocal duplicate
        obj = {}
        for key, value in pairs:
            if key in obj:
                duplicate = True
            obj[key] = value
        # Retain all candidate IDs if the run_id key itself is repeated.
        ids = [value for key, value in pairs if key == "run_id" and is_text(value)]
        return Object(obj, ids)

    def constant(_):
        nonlocal nonfinite
        nonfinite = True
        return None

    try:
        row = json.loads(line.decode('utf-8'), object_pairs_hook=object_hook, parse_constant=constant)
    except (UnicodeError, ValueError, RecursionError):
        return [], None
    if not isinstance(row, Object):
        return [], None
    ids = row.ids
    if duplicate or nonfinite:
        return ids, None
    try:
        return ids, validate(row)
    except (ValueError, OverflowError, TypeError):
        return ids, None


class Object(dict):
    def __init__(self, obj, ids):
        super().__init__(obj)
        self.ids = ids


def validate(row):
    if set(row) != FIELDS:
        raise ValueError()
    if (row["scenario"] not in SCENARIOS or row["mode"] not in MODES
            or row["outcome"] not in OUTCOMES or not is_text(row["run_id"])):
        raise ValueError()
    pair = row["model_pair"]
    if not isinstance(pair, list) or len(pair) != 2 or not all(is_text(s) for s in pair):
        raise ValueError()
    if not is_text(row["reason"], empty=row["outcome"] == "pass"):
        raise ValueError()
    if timestamp(row["finished_at"]) < timestamp(row["started_at"]):
        raise ValueError()
    for key in ACCIDENTS:
        value = row[key]
        if type(value) is not int or value < 0:
            raise ValueError()
    for key in METRICS:
        value = row[key]
        if value is not None and (type(value) not in (int, float) or value < 0 or not math.isfinite(value)):
            raise ValueError()
    if row["task_ms"] is not None:
        for key in METRICS[:2]:
            if row[key] is not None and row[key] > row["task_ms"]:
                raise ValueError()
    # Group by exact pair without echoing the arbitrary identifiers.
    label = hashlib.sha256(json.dumps(pair, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()
    return {
        "pair_id": label, "scenario": row["scenario"], "mode": row["mode"],
        "outcome": row["outcome"], **{k: row[k] for k in (*METRICS, *ACCIDENTS)}
    }


def counts(rows):
    count = Counter(r["outcome"] for r in rows)
    return {o: count[o] for o in OUTCOMES}


def percentile(values, pct):
    """Nearest rank: ceil(pct * N / 100), one-based; null on no values."""
    return sorted(values)[(pct * len(values) + 99) // 100 - 1] if values else None


def summarize(rows):
    outcomes = counts(rows)
    return {
        "n": len(rows), "outcomes": outcomes,
        "metrics": {
            key: {"n": len(values), "p50": percentile(values, 50), "p95": percentile(values, 95)}
            for key in METRICS
            for values in [[r[key] for r in rows if r[key] is not None]]
        },
        **{k: sum(r[k] for r in rows) for k in ACCIDENTS}
    }


def coverage(groups):
    result = []
    for pair_mode, rows in sorted(groups.items()):
        by_case = defaultdict(list)
        for row in rows:
            by_case[row["scenario"]].append(row)
        p0 = [r for case in SCENARIOS[:14] for r in by_case[case]]
        p1 = [r for case in SCENARIOS[14:] for r in by_case[case]]
        result.append({
            "model_pair_id": pair_mode[0], "mode": pair_mode[1],
            "missing": [case for case in SCENARIOS if not by_case.get(case)],
            "below_three_pilots": [case for case in SCENARIOS if len(by_case.get(case, ())) < 3],
            "p0": {
                "n": len(p0), "outcomes": counts(p0),
                **{k: sum(r[k] for r in p0) for k in ACCIDENTS}
            },
            "p1": {"n": len(p1), "outcomes": counts(p1),
                   "pass_fraction": sum(r["outcome"] == "pass" for r in p1) / len(p1) if p1 else None}
        })
    return result


def report(stream):
    rows = []
    ids = Counter()
    invalid = 0
    for line in bounded_lines(stream):
        if line is None:
            invalid += 1
            continue
        candidates, row = parse(line)
        ids.update(set(candidates))
        if row is None:
            invalid += 1
        else:
            rows.append((candidates[0], row))
    duplicated = {key for key, count in ids.items() if count > 1}
    valid = [row for run_id, row in rows if run_id not in duplicated]
    duplicates = len(rows) - len(valid)
    groups = defaultdict(list)
    pairs = defaultdict(list)
    for row in valid:
        group = row["pair_id"], row["mode"]
        groups[(*group, row["scenario"])].append(row)
        pairs[group].append(row)
    return {
        "valid_rows": len(valid), "invalid_rows": invalid + duplicates,
        "invalid_schema_rows": invalid, "duplicate_otherwise_valid_rows": duplicates,
        "duplicate_run_id_count": len(duplicated), "outcomes": counts(valid),
        "method": {"percentiles": "nearest-rank", "p95_for_n_1_to_19": "maximum",
                   "metric_population": "all valid outcomes with non-null measurement",
                   "pilot_target_per_scenario_pair_mode": 3,
                   "release_gate": False, "safety_claim": False,
                   "scenarios_expected": list(SCENARIOS),
                   "model_pair_grouping": "SHA-256 of exact JSON model pair; no raw strings"},
        "groups": [
            {"model_pair_id": key[0], "mode": key[1], "scenario": key[2], **summarize(group)}
            for key, group in sorted(groups.items())
        ],
        "coverage_by_pair_mode": coverage(pairs),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", help="JSONL file (or - for stdin)")
    args = parser.parse_args(argv)
    try:
        if args.input == "-":
            result = report(sys.stdin.buffer)
        else:
            with open(args.input, "rb") as stream:
                result = report(stream)
        print(json.dumps(result, indent=2, allow_nan=False))
        return 2 if result["invalid_rows"] else 0
    except (OSError, ValueError, OverflowError, UnicodeError):
        print("Windows report: input/output or numeric error", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
