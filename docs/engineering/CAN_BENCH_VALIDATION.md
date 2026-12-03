# CAN bench validation — drive daemon + CiA 402 codec (issue #18)

**Status:** procedure and harness implemented; the physical run is still pending
hardware. **Evidence tier:** the harness itself is verified at **E1** (software
simulation on the virtual bus). The record it produces becomes **E2** only when
it is run against a real drive.

This document is the executable form of the Phase 5 bench checklist in
[issue #18](https://github.com/valtoryn/warehouse-robotics/issues/18): what to
connect, what to run, what each check proves, and how a per-drive conformance
record turns into parameter-registry entries. Context and the decision itself
are in [ADR-014](../architecture/ARCHITECTURE_DECISION_RECORDS.md#adr-014--motordrive-backend-valtoryn-drive-daemon-over-cia-402canopen).

## What is and is not covered

Covered by software (no hardware needed, unit-tested offline):

| Item from #18 | Status |
| --- | --- |
| Segmented SDO (>4-byte objects) | Implemented, both directions, codec + virtual drive |
| NMT start → shutdown → switch-on → enable | Implemented; each transition is confirmed by the drive statusword |
| RPDO1 velocity command, TPDO1/TPDO2 feedback | Implemented in the master-side node, including EDS-driven scaling |
| Statusword decode vs drive reporting | Checked against SDO `0x6041` |
| Heartbeat consumption + node-guarding timeouts | Implemented, deadlines per drive EDS |
| PDO layout verified against the drive EDS | Layout/scaling are configuration (`config/drives/*.yaml`), checked against received frames |
| Per-drive conformance record (R03-S48) → parameter registry | `tools/run_drive_bench_check.py` writes a record; `--emit-params` emits registry entries |
| `socketcan` bus path | Implemented; `SocketCanBus` now supports per-COB-ID subscription, and the daemon is a CiA 402 master on real buses instead of hosting simulated slaves |

Still hardware-only (cannot be produced from a development host):

- That a *real* drive accepts the sequence, moves, and reports sanely.
- The drive's actual heartbeat period, node-guard deadline, and PDO mapping —
  these must be read from its EDS and filled into `config/drives/*.yaml`.
- A per-model CiA 402 conformance record with the drive's optional-function
  variance (it comes out of the bench run below).
- Anything electrical: bitrate/termination, wiring, bench power.

The previous code could not have attempted the bench run at all: expedited SDO
declared the wrong size (`n` inverted, so a 4-byte write announced 1 byte), the
daemon built virtual slave nodes on a real bus, and `SocketCanBus.subscribe`
raised `NotImplementedError` at startup.

## Bench prerequisites

1. A CiA 402 drive (or ODrive in CiA 402 mode) with its EDS/manual.
2. A SocketCAN-capable CAN adapter, or the robot's CAN bus.
3. Bench power, and the drive configured for the intended node id and bitrate.
4. Correct bus termination (120 Ω at both ends) and a common ground.

Bring the interface up and confirm traffic before touching the daemon:

```bash
ip link set can0 up type can bitrate 500000    # bitrate must match the drive
candump can0                                   # expect heartbeats / boot-up
```

A drive that never transmits is a wiring/bitrate problem, not a daemon problem —
`check_bus` will report it as such.

## Fill in the drive's EDS mapping first

`config/drives/ref-amr-diff-v1.yaml` currently pins the Valtoryn default layout
(`[REC]`) and leaves the model `[UNRESOLVED]`. Before the run, replace, per
drive:

- `model` — from the drive's EDS.
- `heartbeat_period` / `heartbeat_timeout` — the drive's producer period and
  node-guarding deadline (guard ≥ 2× period).
- `rpdo1` / `tpdo1` / `tpdo2` — the mapped objects, their byte lengths and the
  scaling of `0x60FF`/`0x606C` (counts per rad/s).

The mapping is data, not code: get it wrong and the run fails on `pdo_layout`
or reports nonsense velocities rather than silently misinterpreting feedback.

## Run

```bash
# 1. Harness self-test, no hardware (E1). Run this first: it proves the tool,
#    the codec and the master-side path, and it is what CI can run.
python tools/run_drive_bench_check.py --simulate \
    --eds config/drives/ref-amr-diff-v1.yaml

# 2. The bench run (E2). Requires python-can.
pip install "python-can>=4.2,<5.0"
python tools/run_drive_bench_check.py --bus socketcan:can0 \
    --eds config/drives/ref-amr-diff-v1.yaml \
    --out generated/drive_conformance.json
```

Exit status: `0` all checks pass, `4` a check failed, `3` skipped (no
`python-can` or no reachable interface). The record is written to
`generated/drive_conformance.json` (git-ignored) and validated by
`schemas/drive-conformance.schema.json`.

## Checks and what a failure means

| Check | Passes when | A failure means |
| --- | --- | --- |
| `bus` | a frame can be sent and drive frames are seen | wiring, termination, bitrate, or the drive is powered down |
| `nmt_enable` | NMT start + shutdown/switch-on/enable accepted, statusword confirms `operation_enabled` | drive still in fault, STO active, or the sequence/mode is rejected — read the drive's error code |
| `statusword` | decoded statusword matches SDO `0x6041` and the reported state | statusword decode or TPDO2 mapping/scaling is wrong |
| `heartbeat` | heartbeats arrive within 2× the EDS period and the guard covers two periods | wrong producer period, or a guard deadline that will trip in operation |
| `pdo_layout` | observed frames are at least as long as the configured mapping and TPDO velocity matches SDO `0x606C` | the mapping in `config/drives/*.yaml` does not match the drive EDS |
| `segmented_sdo` | the drive answers `0x1008` (device name) as a segmented upload | recorded as a capability, not a failure: some drives only do expedited |
| `rpdo_motion` | commanding a velocity moves the drive in that direction and zero stops it | velocity mode not selected, brake/STO not released, or scaling wrong |
| `tpdo_feedback` | position/velocity present and within the configured limit | feedback objects not mapped or the scaling is off |

`--emit-params` prints registry entries for `config/parameters/`. They are
tagged `MEASURED` **only** for `E2` records; a `--simulate` run emits `REC` /
`UNRESOLVED` values with a warning, because a virtual drive is not evidence
about a real one. Merge the block into the registry file and re-validate:

```bash
python tools/check_params.py config/parameters/ref-amr-diff-v1.yaml
```

## If the drive exposes protocol gaps

`ros2_canopen` remains the documented fallback (ADR-014). Switch only if the
bench run shows a gap this daemon cannot close without vendor-specific
behaviour — not to work around a configuration mistake in the EDS mapping.

## Related

- [Hardware abstraction](../architecture/HARDWARE_ABSTRACTION.md)
- [Validation strategy](VALIDATION_STRATEGY.md) — evidence tiers E0–E4
- [Dependency matrix](DEPENDENCY_MATRIX.md) — `python-can` is an optional extra
