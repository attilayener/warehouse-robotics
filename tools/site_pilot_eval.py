#!/usr/bin/env python3
"""E4 site-pilot evaluation (VALIDATION_STRATEGY section 4, evidence ladder E0-E4).

Compares mission-level KPIs recorded at a customer site against the same
task mix replayed in simulation, which is what E4 requires: *matched mission
KPIs vs logged fleet operation* (R05 F19/F20). The tool computes no site
results of its own — it only summarises logs produced by a real pilot and by
a simulation of the same tasks, so it can be exercised offline and is safe to
run before hardware exists.

Input is two JSONL files, one JSON object per mission:

    task_id     stable identifier for the mission (required)
    source      "site" | "physical" for the site log,
                "sim" | "simulated" | "simulation" for the simulation log
    duration_s  mission wall-clock duration (s)
    success     mission succeeded (bool)
    wait_s      time the robot spent waiting for a lane/reservation (s, optional)
    deadlocks   deadlock events observed during the mission (int, optional)
    robot       robot identifier, part of the pairing key when present (optional)
    run         0-based repeat index for this task/robot (int, optional, default 0)

Repeated runs are first-class: ``(task_id, robot, run)`` identifies one
mission record, so the same task executed N times is represented as run
0..N-1 rather than as a duplicate. Records are paired for comparison by
``(task_id, robot)``, using the mean of the repeats in each log, so a site
campaign and its simulation replay may use different repeat counts.

The evidence gate is fail-closed:

* the site log must be labelled physical/site on every record (a simulation
  log copied into the site slot is refused, never quietly relabelled);
* ``--evidence`` must be E4 for a site claim, and
* ``--safety-case`` must name the ISO 3691-4 workstream output that authorises
  the deployment the pilot is evidence for.

When any gate fails the tool prints a refusal report, writes no KPI claim and
exits 2. Simulation evidence never substitutes for site evidence.

KPIs carry n, mean, sample standard deviation and a 95% interval
(1.96 * s / sqrt(n)); a KPI *matches* when the site and simulation intervals
overlap. Missions present in both logs are additionally paired task by task,
and the mean difference is reported with its own interval. The verdict takes
both into account: interval overlap alone is not enough, because wide
simulation intervals can hide a difference that is consistent across every
paired task. A paired difference whose interval excludes zero makes the
verdict divergent even when the marginal intervals overlap; a paired
difference that cannot be estimated (one repeat per task) makes it
insufficient data. Divergence is a pilot finding, not a reason to withhold
the evidence label; thresholds stay an input from the F-dimension campaign
(VS-1), never a default hidden in this tool.

Usage::

    python tools/site_pilot_eval.py site.jsonl --sim sim.jsonl --evidence E4 \\
        --safety-case ISO-3691-4-case-<ref> --out generated/site_pilot_report.json
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from collections import defaultdict
from pathlib import Path

EVIDENCE_LEVELS = ("E0", "E1", "E2", "E3", "E4")
SITE_SOURCES = {"site", "physical"}
SIM_SOURCES = {"sim", "simulated", "simulation"}
REQUIRED_FIELDS = ("task_id", "source", "duration_s", "success")


def load_jsonl(path: str) -> list[dict]:
    if path == "-":
        text = sys.stdin.read()
    else:
        text = Path(path).read_text(encoding="utf-8")
    records = []
    for i, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"line {i}: invalid JSON: {exc}")
        if not isinstance(record, dict):
            raise SystemExit(
                f"line {i}: expected a JSON object, got {type(record).__name__}"
            )
        missing = [k for k in REQUIRED_FIELDS if k not in record]
        if missing:
            raise SystemExit(f"line {i}: missing field(s): {', '.join(missing)}")
        if not isinstance(record["task_id"], str) or not record["task_id"]:
            raise SystemExit(f"line {i}: task_id must be a non-empty string")
        try:
            record["duration_s"] = float(record["duration_s"])
        except (TypeError, ValueError):
            raise SystemExit(f"line {i}: duration_s must be a number")
        if not math.isfinite(record["duration_s"]):
            raise SystemExit(f"line {i}: duration_s must be finite")
        if record["duration_s"] < 0:
            raise SystemExit(f"line {i}: duration_s must not be negative")
        if not isinstance(record["success"], bool):
            raise SystemExit(f"line {i}: success must be true or false")
        if "run" in record:
            run = record["run"]
            if not isinstance(run, int) or isinstance(run, bool) or run < 0:
                raise SystemExit(f"line {i}: run must be a non-negative integer")
        for key in ("wait_s", "deadlocks"):
            if key in record:
                try:
                    record[key] = float(record[key])
                except (TypeError, ValueError):
                    raise SystemExit(f"line {i}: {key} must be a number")
                if not math.isfinite(record[key]):
                    raise SystemExit(f"line {i}: {key} must be finite")
                if record[key] < 0:
                    raise SystemExit(f"line {i}: {key} must not be negative")
        records.append(record)
    return records


def _stats(values: list[float]) -> dict:
    if not values:
        return {"n": 0, "mean": None, "stdev": None, "ci95": None}
    mean = statistics.fmean(values)
    if len(values) < 2:
        return {"n": len(values), "mean": mean, "stdev": None, "ci95": None}
    sd = statistics.stdev(values)
    return {"n": len(values), "mean": mean, "stdev": sd, "ci95": 1.96 * sd / math.sqrt(len(values))}


def _interval(stat: dict) -> list[float] | None:
    if stat["mean"] is None:
        return None
    half = stat["ci95"] or 0.0
    return [stat["mean"] - half, stat["mean"] + half]


def _overlaps(a: list[float] | None, b: list[float] | None) -> bool | None:
    if a is None or b is None:
        return None
    return max(a[0], b[0]) <= min(a[1], b[1])


def _kpi_values(records: list[dict]) -> dict[str, list[float]]:
    values: dict[str, list[float]] = {
        "success": [1.0 if r["success"] else 0.0 for r in records],
        "duration_s": [r["duration_s"] for r in records],
    }
    waits = [r["wait_s"] for r in records if "wait_s" in r]
    if waits:
        values["wait_s"] = waits
    deadlocks = [r["deadlocks"] for r in records if "deadlocks" in r]
    if deadlocks:
        values["deadlocks"] = deadlocks
    return values


def _key(record: dict) -> tuple[str, str, int]:
    """Identity of one mission record: repeats differ only by ``run``."""
    return (record["task_id"], str(record.get("robot", "")), int(record.get("run", 0)))


def _group_key(record: dict) -> tuple[str, str]:
    """Pairing identity: every repeat of the same task on the same robot."""
    return (record["task_id"], str(record.get("robot", "")))


def _group_mean(records: list[dict], field: str) -> float | None:
    values = [r[field] for r in records if field in r]
    return statistics.fmean(values) if values else None


def _paired(site: list[dict], sim: list[dict]) -> dict:
    site_groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    sim_groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for record in site:
        site_groups[_group_key(record)].append(record)
    for record in sim:
        sim_groups[_group_key(record)].append(record)
    shared = sorted(set(site_groups) & set(sim_groups))

    def spread(groups: dict[tuple[str, str], list[dict]]) -> dict:
        counts = [len(groups[k]) for k in shared]
        return {"min": min(counts), "max": max(counts)} if counts else {}

    out: dict[str, dict] = {
        "paired_groups": len(shared),
        "repeats_per_group": {"site": spread(site_groups), "sim": spread(sim_groups)},
    }
    for field in ("duration_s", "wait_s"):
        deltas = []
        for key in shared:
            site_mean = _group_mean(site_groups[key], field)
            sim_mean = _group_mean(sim_groups[key], field)
            if site_mean is not None and sim_mean is not None:
                deltas.append((key, site_mean - sim_mean))
        if not deltas:
            continue
        stat = _stats([d for _, d in deltas])
        interval = _interval(stat)
        if stat["ci95"] is None:
            # One pair (or zero spread between pairs) cannot establish whether
            # the difference is zero; report that instead of a false yes/no.
            spans_zero = None
        else:
            spans_zero = bool(interval and interval[0] <= 0.0 <= interval[1])
        out[f"{field}_delta"] = {
            **stat,
            "ci95_interval": interval,
            "spans_zero": spans_zero,
            "per_group": {f"{k[0]}/{k[1]}": round(d, 6) for k, d in deltas},
        }
    return out


def check_claim(
    site: list[dict],
    sim: list[dict],
    evidence: str,
    safety_case: str | None,
) -> list[str]:
    """Return the reasons an E4 site claim may not be made (empty = allowed)."""
    problems: list[str] = []
    if evidence != "E4":
        problems.append(
            f"evidence level {evidence} cannot support a site claim; pass --evidence E4"
        )
    if not safety_case:
        problems.append(
            "--safety-case is required: deployment claims need the ISO 3691-4 "
            "safety-case workstream output"
        )
    if not site:
        problems.append("site log is empty")
    if not sim:
        problems.append("simulation log is empty")

    def mislabelled(records: list[dict], allowed: set[str], slot: str) -> list[str]:
        return [
            f"{slot} log record {r['task_id']!r} is labelled {r['source']!r}, "
            f"expected one of {sorted(allowed)}"
            for r in records
            if str(r["source"]).lower() not in allowed
        ]

    problems.extend(mislabelled(site, SITE_SOURCES, "site"))
    problems.extend(mislabelled(sim, SIM_SOURCES, "simulation"))

    # ``evaluate`` is also callable directly, without the loader's validation.
    # NaN passes every comparison test, so a non-finite sample would silently
    # poison the KPI means and intervals; refuse it here as well.
    for records, slot in ((site, "site"), (sim, "simulation")):
        for r in records:
            bad = [
                key
                for key in ("duration_s", "wait_s", "deadlocks")
                if isinstance(r.get(key), (int, float))
                and not isinstance(r.get(key), bool)
                and not math.isfinite(r[key])
            ]
            if bad:
                problems.append(
                    f"{slot} log record {r['task_id']!r} has non-finite "
                    f"field(s): {', '.join(bad)}"
                )

    duplicates = []
    for records in (site, sim):
        counts: dict[tuple[str, str], int] = defaultdict(int)
        for r in records:
            counts[_key(r)] += 1
        duplicates.extend(k for k, count in counts.items() if count > 1)
    if duplicates:
        problems.append(f"duplicate mission keys in a log: {sorted(duplicates)!r}")
    return problems


def evaluate(
    site: list[dict],
    sim: list[dict],
    evidence: str = "E4",
    safety_case: str | None = None,
) -> dict:
    problems = check_claim(site, sim, evidence, safety_case)
    report: dict = {
        "tool": "site_pilot_eval",
        "evidence": evidence,
        "safety_case": safety_case,
        "claim_allowed": not problems,
        "claim_blockers": problems,
        "evidence_note": (
            "E4 requires site data. Simulation runs, including Gazebo fleet "
            "checks, are not site evidence and are never relabelled here "
            "(VALIDATION_STRATEGY section 3)."
        ),
        "missions": {"site": len(site), "sim": len(sim)},
    }
    if problems:
        return report

    site_kpis = _kpi_values(site)
    sim_kpis = _kpi_values(sim)
    comparisons: dict[str, dict] = {}
    for name in sorted(set(site_kpis) & set(sim_kpis)):
        site_stat = _stats(site_kpis[name])
        sim_stat = _stats(sim_kpis[name])
        site_interval = _interval(site_stat)
        sim_interval = _interval(sim_stat)
        comparable = site_stat["ci95"] is not None and sim_stat["ci95"] is not None
        comparisons[name] = {
            "site": {**site_stat, "ci95_interval": site_interval},
            "sim": {**sim_stat, "ci95_interval": sim_interval},
            "intervals_overlap": (
                _overlaps(site_interval, sim_interval) if comparable else None
            ),
        }

    paired = _paired(site, sim)
    report["kpis"] = comparisons
    report["paired"] = paired

    reasons: list[str] = []
    overlaps = {name: c["intervals_overlap"] for name, c in comparisons.items()}
    undetermined = [name for name, ok in overlaps.items() if ok is None]
    for name, ok in overlaps.items():
        if ok is False:
            reasons.append(f"{name} intervals do not overlap")
    for name, delta in paired.items():
        if not isinstance(delta, dict) or "spans_zero" not in delta:
            continue
        if delta["spans_zero"] is False:
            reasons.append(
                f"paired {name} excludes zero (mean {delta['mean']:+.3f}, "
                f"95% interval {delta['ci95_interval']})"
            )
        elif delta["spans_zero"] is None:
            undetermined.append(name)

    if reasons:
        verdict = "divergent"
    elif not comparisons or all(ok is None for ok in overlaps.values()) or undetermined:
        verdict = "insufficient_data"
        reasons = [
            f"{name}: needs at least two repeats per side to compare"
            for name in (undetermined or list(overlaps))
        ]
    else:
        verdict = "match"
    report["verdict"] = verdict
    report["verdict_reasons"] = reasons
    report["verdict_note"] = (
        "Verdict combines interval overlap with paired per-task differences; "
        "it is descriptive only — thresholds are set from measured data "
        "(VALIDATION_STRATEGY open item VS-1), not by this tool."
    )
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("site_log", help="site mission log (JSONL), or '-' for stdin")
    parser.add_argument("--sim", required=True, help="simulation mission log (JSONL)")
    parser.add_argument("--evidence", required=True, choices=EVIDENCE_LEVELS,
                        help="evidence level label for the claim")
    parser.add_argument("--safety-case", help="ISO 3691-4 safety-case reference authorising the pilot")
    parser.add_argument("--out", type=Path, help="write JSON report here (default stdout)")
    args = parser.parse_args(argv)

    report = evaluate(
        load_jsonl(args.site_log),
        load_jsonl(args.sim),
        evidence=args.evidence,
        safety_case=args.safety_case,
    )
    text = json.dumps(report, indent=2, allow_nan=False)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
        print(f"wrote {args.out}")
    else:
        print(text)
    return 0 if report["claim_allowed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
