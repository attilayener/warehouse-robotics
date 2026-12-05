#!/usr/bin/env python3
"""Deterministic synthetic E0/E1 run logs for the validation pipeline.

Produces JSONL in exactly the schema ``tools/eval_run.py`` consumes, built from
a scenario whose error terms are *known in advance*, so the metrics pipeline
can be checked end to end without a robot. This is a pipeline fixture, not a
model of any real vehicle: no dynamics, no noise model, no sensor.

Profiles (``--profile``):

    drift    constant 0.01 m/s along-track odometry drift, no payload change,
             constant floor, no command tracking error.
    payload  zero drift; payload steps 0 / 25 / 50 / 75 kg in equal quarters,
             with position error 0.001 m per kg on board.
    floor    zero drift, constant payload; per-floor position offsets of
             0.02 m (concrete), 0.05 m (epoxy) and 0.10 m (expansion joint),
             plus a 0.02 m/s linear and 0.01 rad/s angular tracking error.

``expected_metrics(profile)`` returns the values ``eval_run.py`` must recover,
derived from the scenario definitions above rather than from the emitted file.
That is what makes the recorded tests known-answer tests instead of a
self-consistency check: the expectation comes from the formula, the
measurement comes from the generated log piped through the tool.

Every record carries ``"synthetic": true`` and the ``--evidence`` level, and
``eval_run.py`` refuses to label a synthetic log E2-E4. These files can be
used for E0/E1 tooling checks only; they are never validation evidence.

Usage::

    python tools/gen_validation_log.py --profile drift > drift.jsonl
    python tools/gen_validation_log.py --profile drift | \\
        python tools/eval_run.py - --evidence E1
    python tools/gen_validation_log.py --profile payload --expected
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

DT = 0.05                     # s, 20 Hz logging
STEPS = 240                   # 12 s of log
SPEED = 0.5                   # m/s commanded forward speed

DRIFT_RATE_MPS = 0.01         # m of odometry drift per second
PAYLOAD_GAIN_M_PER_KG = 0.001 # m of position error per kg on board
PAYLOAD_STEPS_KG = (0.0, 25.0, 50.0, 75.0)
FLOORS = (("concrete", 0.02), ("epoxy", 0.05), ("expansion_joint", 0.10))
FLOOR_VEL_BIAS_MPS = 0.02
FLOOR_WVEL_BIAS_RADS = 0.01
FLOOR_VELOCITY_PROFILE = "floor"

PROFILES = ("drift", "payload", "floor")
EVIDENCE_LEVELS = ("E0", "E1")


def _per_sample(profile: str, steps: int) -> list[tuple[float, str, float]]:
    """(payload_kg, floor label, floor offset m) for one profile."""
    if profile == "drift":
        return [(0.0, "concrete", 0.0) for _ in range(steps)]
    if profile == "payload":
        per_bin = max(1, steps // len(PAYLOAD_STEPS_KG))
        return [
            (
                PAYLOAD_STEPS_KG[min(i // per_bin, len(PAYLOAD_STEPS_KG) - 1)],
                "concrete",
                0.0,
            )
            for i in range(steps)
        ]
    if profile == "floor":
        return [
            (0.0, *FLOORS[i % len(FLOORS)]) for i in range(steps)
        ]
    raise ValueError(f"unknown profile '{profile}' (choose from {', '.join(PROFILES)})")


def _error_terms(profile: str) -> tuple[float, float, float, float]:
    """(drift m/s, payload m/kg, linear bias m/s, angular bias rad/s)."""
    return (
        DRIFT_RATE_MPS if profile == "drift" else 0.0,
        PAYLOAD_GAIN_M_PER_KG if profile == "payload" else 0.0,
        FLOOR_VEL_BIAS_MPS if profile == FLOOR_VELOCITY_PROFILE else 0.0,
        FLOOR_WVEL_BIAS_RADS if profile == FLOOR_VELOCITY_PROFILE else 0.0,
    )


def generate(
    profile: str,
    *,
    evidence: str = "E0",
    steps: int = STEPS,
    dt: float = DT,
    speed: float = SPEED,
) -> list[dict]:
    """Synthetic records for one profile, in ``eval_run``'s input schema."""
    if evidence not in EVIDENCE_LEVELS:
        raise ValueError(
            f"evidence must be one of {EVIDENCE_LEVELS}; synthetic logs cannot "
            f"carry a higher level"
        )
    drift_rate, payload_gain, vel_bias, wvel_bias = _error_terms(profile)
    samples = _per_sample(profile, steps)
    records = []
    for i, (payload, floor, floor_offset) in enumerate(samples):
        t = i * dt
        gt_x = speed * t
        error = drift_rate * t + payload_gain * payload + floor_offset
        records.append(
            {
                "t": t,
                "gt_x": gt_x,
                "gt_y": 0.0,
                "gt_yaw": 0.0,
                "est_x": gt_x + error,
                "est_y": 0.0,
                "est_yaw": 0.0,
                "cmd_vx": speed,
                "act_vx": speed + vel_bias,
                "cmd_vyaw": 0.0,
                "act_vyaw": wvel_bias,
                "payload_kg": payload,
                "floor": floor,
                "synthetic": True,
                "evidence": evidence,
            }
        )
    return records


def _rmse(values: list[float]) -> float:
    return math.sqrt(sum(v * v for v in values) / len(values)) if values else float("nan")


def expected_metrics(
    profile: str,
    *,
    steps: int = STEPS,
    dt: float = DT,
    speed: float = SPEED,
) -> dict:
    """What ``eval_run.py`` must report for this profile, from the formulas.

    Position error at sample *i* is ``drift_rate * t_i + payload_gain * p_i +
    floor_offset_i``; the profile definitions make exactly one of those terms
    non-zero (or, for ``floor``, only the floor term varies), so each reported
    number follows in closed form from the constants at the top of this module.
    """
    drift_rate, payload_gain, vel_bias, wvel_bias = _error_terms(profile)
    samples = _per_sample(profile, steps)
    errors = [
        drift_rate * (i * dt) + payload_gain * payload + floor_offset
        for i, (payload, _floor, floor_offset) in enumerate(samples)
    ]

    by_floor: dict[str, list[float]] = {}
    for error, (_payload, floor, _offset) in zip(errors, samples):
        by_floor.setdefault(floor, []).append(error)

    out: dict = {
        "samples": steps,
        "position_rmse_m": _rmse(errors),
        "position_max_m": max(errors),
        # Ground truth and estimate share a heading in every profile.
        "yaw_rmse_rad": 0.0,
        "yaw_max_rad": 0.0,
        # A constant command offset has RMS and maximum equal to its magnitude.
        "vel_rmse_mps": abs(vel_bias),
        "vel_max_mps": abs(vel_bias),
        "wvel_rmse_rads": abs(wvel_bias),
        "wvel_max_rads": abs(wvel_bias),
        "per_floor": {
            floor: {
                "samples": len(values),
                "position_rmse_m": _rmse(values),
                "position_max_m": max(values),
            }
            for floor, values in sorted(by_floor.items())
        },
    }
    if profile == "payload":
        out["payload_sensitivity_m_per_kg"] = payload_gain
        out["payload_bins"] = {
            str(payload): payload_gain * payload for payload in PAYLOAD_STEPS_KG
        }
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", default="drift", choices=PROFILES,
                        help="which known scenario to generate (default: drift)")
    parser.add_argument("--evidence", default="E0", choices=EVIDENCE_LEVELS,
                        help="evidence label stamped on every record (E0/E1 only)")
    parser.add_argument("--steps", type=int, default=STEPS, help="sample count")
    parser.add_argument("--dt", type=float, default=DT, help="sample period (s)")
    parser.add_argument("--speed", type=float, default=SPEED,
                        help="commanded forward speed (m/s)")
    parser.add_argument("--out", type=Path, help="write JSONL here (default stdout)")
    parser.add_argument("--expected", action="store_true",
                        help="print the metrics eval_run must recover, not the log")
    args = parser.parse_args(argv)

    if args.steps < 1:
        raise SystemExit("--steps must be at least 1")
    if args.dt <= 0.0:
        raise SystemExit("--dt must be positive")

    if args.expected:
        print(json.dumps(
            expected_metrics(args.profile, steps=args.steps, dt=args.dt, speed=args.speed),
            indent=2,
        ))
        return 0

    records = generate(
        args.profile,
        evidence=args.evidence,
        steps=args.steps,
        dt=args.dt,
        speed=args.speed,
    )
    text = "".join(json.dumps(record) + "\n" for record in records)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
        print(f"wrote {args.out} ({len(records)} records)", file=sys.stderr)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
