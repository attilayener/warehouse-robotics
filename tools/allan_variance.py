#!/usr/bin/env python3
"""Allan variance analysis for IMU commissioning (Phase 5).

Computes the overlapping Allan deviation of uniformly-sampled IMU rate
data (gyro and accelerometer channels) and extracts the standard noise
parameters used to populate the Valtoryn parameter registry:

  - bias_instability: minimum Allan deviation (units of the channel)
  - random_walk:      white-noise coefficient k, where ADEV ~ k / sqrt(tau)
                      evaluated at the shortest cluster time
  - rate_random_walk / velocity_random_walk equivalents are reported
    per channel; consumers map units (rad/s -> deg/h etc.) downstream.

Input formats
-------------
  CSV with header row; recognised column names (case-insensitive):
    t, timestamp            -> sample time (s); must be uniform
    ax, ay, az              -> accelerometer (m/s^2)
    gx, gy, gz              -> gyroscope (rad/s)
  or JSON list of objects with the same keys.

Every analysed channel is reported independently; missing channels are
skipped. Output is JSON on stdout (or --out).

Evidence label: commissioning analysis tool — produces [CALC] values from
measured logs; the logs themselves are E2 component data once collected
on hardware.

Usage:
  python tools/allan_variance.py imu_log.csv --out allan.json
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from pathlib import Path

CHANNELS = ("ax", "ay", "az", "gx", "gy", "gz")


def load_samples(path: Path) -> tuple[list[float], dict[str, list[float]]]:
    """Load a CSV/JSON log into (timestamps, {channel: values})."""
    text = path.read_text()
    if path.suffix.lower() == ".json":
        rows = json.loads(text)
        if not isinstance(rows, list):
            raise ValueError("JSON input must be a list of sample objects")
    else:
        rows = list(csv.DictReader(text.splitlines()))
    if not rows:
        raise ValueError("empty input")

    norm = [{k.lower(): v for k, v in r.items()} for r in rows]
    tkey = next((k for k in ("t", "timestamp", "time") if k in norm[0]), None)
    if tkey is None:
        raise ValueError("no timestamp column (t/timestamp/time)")
    ts = [float(r[tkey]) for r in norm]
    data: dict[str, list[float]] = {}
    for ch in CHANNELS:
        if ch in norm[0]:
            data[ch] = [float(r[ch]) for r in norm]
    if not data:
        raise ValueError(f"no recognised channels (need any of {CHANNELS})")
    return ts, data


def check_uniform(ts: list[float]) -> float:
    """Return the sample period; raise if sampling is not uniform."""
    dts = [b - a for a, b in zip(ts, ts[1:])]
    if not dts:
        raise ValueError("need at least 2 samples")
    dt = sum(dts) / len(dts)
    worst = max(abs(d - dt) for d in dts)
    if worst > dt * 0.01 + 1e-9:
        raise ValueError(f"non-uniform sampling: dt={dt:.6f}s jitter={worst:.6f}s")
    return dt


def allan_deviation(x: list[float], dt: float, max_clusters: int = 100) -> list[dict]:
    """Overlapping Allan deviation for uniformly sampled rate data.

    For cluster size m (tau = m*dt):
      sigma(tau) = sqrt( 1/(2*(N-2m)) * sum_i (avg(x[i+m:i+2m])
                        - avg(x[i:i+m]))^2 )
    computed with cumulative sums for O(N) per tau.
    """
    n = len(x)
    if n < 16:
        raise ValueError("need at least 16 samples for Allan analysis")
    csum = [0.0]
    for v in x:
        csum.append(csum[-1] + v)

    def window_mean(i: int, m: int) -> float:
        return (csum[i + m] - csum[i]) / m

    out = []
    # tau values: m = 1,2,4,8,... up to N//3, capped
    m = 1
    while m <= n // 3 and len(out) < max_clusters:
        count = n - 2 * m
        if count < 4:
            break
        acc = 0.0
        for i in range(count):
            d = window_mean(i + m, m) - window_mean(i, m)
            acc += d * d
        var = acc / (2.0 * count)
        adev = math.sqrt(max(var, 0.0))
        out.append({"tau": m * dt, "adev": adev, "m": m})
        m *= 2
    return out


def noise_parameters(curve: list[dict]) -> dict:
    """Extract bias instability and random-walk coefficient from the curve."""
    if not curve:
        return {"bias_instability": None, "random_walk": None}
    best = min(curve, key=lambda p: p["adev"])
    # white frequency noise: adev = k / sqrt(tau); k = adev*sqrt(tau)
    first = curve[0]
    return {
        "bias_instability": best["adev"],
        "bias_instability_tau": best["tau"],
        "random_walk": first["adev"] * math.sqrt(first["tau"]),
        "random_walk_tau": first["tau"],
    }


def analyse(path: Path) -> dict:
    ts, data = load_samples(path)
    dt = check_uniform(ts)
    report = {
        "tool": "allan_variance",
        "input": str(path),
        "samples": len(ts),
        "dt": dt,
        "duration": ts[-1] - ts[0],
        "channels": {},
    }
    for ch, vals in data.items():
        # remove mean (bias) — Allan deviation is about fluctuations
        mean = sum(vals) / len(vals)
        centred = [v - mean for v in vals]
        curve = allan_deviation(centred, dt)
        report["channels"][ch] = {
            "mean": mean,
            "curve": curve,
            **noise_parameters(curve),
        }
    return report


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Allan variance for IMU logs")
    ap.add_argument("input", type=Path, help="CSV or JSON sample log")
    ap.add_argument("--out", type=Path, help="write JSON report here")
    args = ap.parse_args(argv)
    report = analyse(args.input)
    text = json.dumps(report, indent=2)
    if args.out:
        args.out.write_text(text + "\n")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
