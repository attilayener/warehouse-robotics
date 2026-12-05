#!/usr/bin/env python3
"""Validate the F-dimension threshold registry, and apply it to eval_run reports.

Issue #23 asks for the F-dimension thresholds to be *set from measured data for
the validated domain*. Until that data exists, a threshold must never be used to
pass or fail anything, and a value must never appear without the provenance that
justifies it. This tool enforces both rules on
``config/thresholds/f-dimensions.yaml``:

* schema validation (``schemas/f-dimension-thresholds.schema.json``), plus the
  semantic rules that hold even when ``jsonschema`` is not installed;
* coverage: every F-dimension from F1 to F20 has at least one row;
* provenance: ``PROPOSED`` rows must carry a value and point at the protocol
  section that derives it, ``MEASURED`` rows must carry evidence E2-E4 and the
  log they came from, and ``UNRESOLVED`` rows must carry no value at all;
* application: ``--report`` compares an ``eval_run``/``site_pilot_eval`` report
  against the registry and **refuses** (exit 2) unless every applied row is
  ``MEASURED`` and the report itself is labelled E3 or E4.

Exit status: 0 valid (or all applied thresholds met), 1 validation error or a
breached measured threshold, 2 refusal (unmeasured threshold, or a report that
cannot support the claim).

Usage::

    python tools/check_thresholds.py
    python tools/check_thresholds.py --report generated/run.metrics.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REGISTRY = ROOT / "config" / "thresholds" / "f-dimensions.yaml"
SCHEMA_PATH = ROOT / "schemas" / "f-dimension-thresholds.schema.json"
DIMENSIONS = [f"F{n}" for n in range(1, 21)]
MEASURED_EVIDENCE = ("E2", "E3", "E4")
CLAIM_EVIDENCE = ("E3", "E4")


def load_registry(path: Path) -> dict:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise SystemExit(f"{path}: registry must be a mapping")
    return data


def _semantic_errors(registry: dict) -> list[str]:
    errors: list[str] = []
    rows = registry.get("rows")
    if not isinstance(rows, list) or not rows:
        return ["registry has no 'rows' list"]

    seen_ids: set[str] = set()
    seen_fields: set[tuple[str, str]] = set()
    for i, row in enumerate(rows):
        where = f"row {i}"
        if not isinstance(row, dict):
            errors.append(f"{where}: not a mapping")
            continue
        rid = str(row.get("id", ""))
        where = f"row {rid or i}"
        if rid in seen_ids:
            errors.append(f"{where}: duplicate id")
        seen_ids.add(rid)

        status = row.get("status")
        value = row.get("value")
        evidence = row.get("evidence")
        source = str(row.get("source") or "")
        measured_from = row.get("measured_from")

        key = (str(row.get("dimension")), str(row.get("metric_field")))
        if key in seen_fields:
            errors.append(f"{where}: duplicate {key[0]} metric field {key[1]}")
        seen_fields.add(key)

        if status == "UNRESOLVED":
            if value is not None:
                errors.append(f"{where}: UNRESOLVED row must have value: null")
            if evidence is not None:
                errors.append(f"{where}: UNRESOLVED row must have evidence: null")
        elif status in ("PROPOSED", "MEASURED"):
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                errors.append(f"{where}: {status} row needs a numeric value")
            if not source or source == "None":
                errors.append(f"{where}: {status} row needs a source")
        else:
            errors.append(f"{where}: status must be PROPOSED, MEASURED or UNRESOLVED")

        if status == "MEASURED":
            if evidence not in MEASURED_EVIDENCE:
                errors.append(
                    f"{where}: MEASURED row needs evidence E2-E4 (simulation cannot set a threshold)"
                )
            if not measured_from:
                errors.append(
                    f"{where}: MEASURED row needs measured_from (the log or report it came from)"
                )
        if row.get("comparator") not in ("<=", ">="):
            errors.append(f"{where}: comparator must be '<=' or '>='")

    present = {row.get("dimension") for row in rows if isinstance(row, dict)}
    for dim in DIMENSIONS:
        if dim not in present:
            errors.append(f"missing threshold row(s) for {dim}")
    return errors


def validate(registry: dict) -> list[str]:
    """Schema (when available) plus semantic rules. Returns [] when valid."""
    errors: list[str] = []
    try:
        import jsonschema
    except ImportError:
        jsonschema = None
    if jsonschema is not None:
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        validator = jsonschema.Draft202012Validator(schema)
        for err in sorted(validator.iter_errors(registry), key=lambda e: list(e.path)):
            path = "/".join(str(p) for p in err.path) or "<root>"
            errors.append(f"schema: {path}: {err.message}")
    errors += _semantic_errors(registry)
    return errors


def summarise(registry: dict) -> str:
    counts = {"PROPOSED": 0, "MEASURED": 0, "UNRESOLVED": 0}
    for row in registry.get("rows", []):
        counts[row.get("status")] = counts.get(row.get("status"), 0) + 1
    return (
        f"{len(registry.get('rows', []))} rows: "
        f"{counts['MEASURED']} MEASURED, {counts['PROPOSED']} PROPOSED, "
        f"{counts['UNRESOLVED']} UNRESOLVED"
    )


def _metric_value(overall: dict, field: str):
    if field in overall:
        return overall[field]
    # eval_run groups per-floor metrics; expose the worst floor for a spread field.
    if field.startswith("per_floor") and isinstance(overall.get("per_floor"), dict):
        rmse = [
            m.get("position_rmse_m")
            for m in overall["per_floor"].values()
            if isinstance(m, dict) and isinstance(m.get("position_rmse_m"), (int, float))
        ]
        if len(rmse) >= 2:
            return max(rmse) - min(rmse)
    return None


def apply_report(registry: dict, report: dict) -> tuple[int, list[str]]:
    """Compare a report against the registry. Returns (exit_code, lines)."""
    lines: list[str] = []
    evidence = report.get("evidence")
    overall = report.get("overall")
    if not isinstance(overall, dict):
        lines.append("report has no 'overall' object; cannot apply thresholds")
        return 2, lines
    if evidence not in CLAIM_EVIDENCE:
        lines.append(
            f"refusing to apply thresholds to an {evidence} report: thresholds govern "
            "E3/E4 claims, and simulation evidence cannot set or test them "
            "(VALIDATION_STRATEGY section 2)"
        )
        return 2, lines

    applicable = []
    for row in registry.get("rows", []):
        value = _metric_value(overall, str(row.get("metric_field")))
        if value is None or not isinstance(value, (int, float)):
            continue
        applicable.append((row, float(value)))

    if not applicable:
        lines.append("no registry metric is present in the report; nothing to apply")
        return 2, lines

    unmeasured = [(row, value) for row, value in applicable if row.get("status") != "MEASURED"]
    if unmeasured:
        for row, value in unmeasured:
            lines.append(
                f"REFUSE {row['id']} {row['metric_field']}={value:g} {row['unit']}: "
                f"threshold is {row['status']}, not measured"
            )
        lines.append(
            "issue #23 requires thresholds set from measured data; a proposed or "
            "unresolved threshold cannot pass or fail a hardware run"
        )
        return 2, lines

    failures = 0
    for row, value in applicable:
        limit = float(row["value"])
        ok = value <= limit if row["comparator"] == "<=" else value >= limit
        failures += 0 if ok else 1
        lines.append(
            f"{'PASS' if ok else 'FAIL'} {row['id']} {row['metric_field']}={value:g} "
            f"{row['unit']} {row['comparator']} {limit:g} "
            f"(MEASURED, {row['evidence']}, {row['measured_from']})"
        )
    return (0 if failures == 0 else 1), lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("registry", nargs="?", type=Path, default=DEFAULT_REGISTRY,
                        help="threshold registry YAML (default: config/thresholds/f-dimensions.yaml)")
    parser.add_argument("--report", type=Path,
                        help="eval_run/site_pilot_eval JSON report to compare against the registry")
    args = parser.parse_args(argv)

    registry = load_registry(args.registry)
    errors = validate(registry)
    print(f"{args.registry}: {summarise(registry)}")
    if errors:
        for err in errors:
            print("ERROR:  ", err)
        print(f"{len(errors)} error(s)")
        return 1

    if args.report is None:
        print("registry valid; no measured thresholds yet, so issue #23 stays open")
        return 0

    report = json.loads(args.report.read_text(encoding="utf-8"))
    code, lines = apply_report(registry, report)
    for line in lines:
        print(line)
    return code


if __name__ == "__main__":
    sys.exit(main())
