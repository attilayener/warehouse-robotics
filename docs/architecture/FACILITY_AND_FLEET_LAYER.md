# Facility model and fleet-coordination layer

> **Status:** Implemented software layer (unit-tested offline, deterministic simulation, and a
> standard-library HTTP order API).
> Not validated in Gazebo multi-robot simulation, not validated on physical hardware, and not
> safety-rated. No Open-RMF or VDA 5050 conformance is claimed.
> **Basis:** FR-F1..FR-F7 in [PRODUCT_REQUIREMENTS.md](PRODUCT_REQUIREMENTS.md), section 9 of
> [MODULARITY_SPECIFICATION.md](MODULARITY_SPECIFICATION.md), TD-9/TD-11 in
> [TECHNOLOGY_DECISIONS.md](TECHNOLOGY_DECISIONS.md), ADR-007/ADR-008 in
> [ARCHITECTURE_DECISION_RECORDS.md](ARCHITECTURE_DECISION_RECORDS.md).

## 1. What this layer is

Phase 4 of the roadmap adds fleet intelligence (L6) above the single-robot autonomy stack. This
milestone implements the parts of that layer that can be built and verified without a second
physical or simulated robot:

| Component | Location | Status |
|---|---|---|
| Internal facility model (nodes, edges, zones, assets, map version) | `src/valtoryn_facility/valtoryn_facility/facility_model.py` | Implemented |
| Facility document schema | [schemas/facility-map.schema.json](../../schemas/facility-map.schema.json) | Implemented |
| Reference facility for the warehouse world | [facilities/warehouse_ref.yaml](../../facilities/warehouse_ref.yaml) | Implemented |
| Exporters: Nav2 GeoJSON, RMF nav graph, LIF, VDA 5050 order/horizon | `src/valtoryn_facility/valtoryn_facility/exporters.py` | Implemented |
| Capability dispatch with default-deny | `src/valtoryn_facility/valtoryn_facility/dispatch.py` | Implemented |
| Reservation/queue coordinator with order lifecycle | `src/valtoryn_facility/valtoryn_facility/coordinator.py` | Implemented |
| Deterministic two-robot coordination simulation | `src/valtoryn_facility/valtoryn_facility/sim.py` | Implemented (software model) |
| Facility validator | [tools/check_facility.py](../../tools/check_facility.py) | Implemented |
| Scenario runner | [tools/run_fleet_sim.py](../../tools/run_fleet_sim.py) | Implemented |
| WMS-facing order API (service + stdlib HTTP binding) | `src/valtoryn_facility/valtoryn_facility/api.py` | Implemented (skeleton) |
| Order API server CLI | [tools/serve_fleet_api.py](../../tools/serve_fleet_api.py) | Implemented |
| Coordinator throughput benchmark | [tools/benchmark_fleet.py](../../tools/benchmark_fleet.py) | Implemented (measured, single host) |

Still open (not implemented, not claimed): multi-robot Gazebo Harmonic bring-up, a ROS 2 node
publishing `FacilityMap` and consuming orders, an Open-RMF backend adapter, and any VDA 5050 MQTT
transport. Those need either a second simulated robot or a decision that gate G-E has
not yet produced.

## 2. Facility model

One internal, versioned facility model is the source of truth for route topology, zones and assets
(FR-F1, FR-A4). It is never stored in an external format; exporters derive views from it.

- **Nodes** carry an id, an open/extensible `node_type` (`station`, `junction`, `charging`,
  `waypoint`) and a 2D pose in the facility frame.
- **Edges** are directed traversal links with an optional `max_velocity`, a `bidirectional` flag and
  an open/extensible `edge_type`. Lane length is derived from node poses.
- **Zones** carry a closed polygon and one of the documented types (`keep_out`, `speed_limit`,
  `blocked`, `released`, `preferred_lane`, `restricted`). Types are open in the interface; this
  baseline enforces `speed_limit`, `keep_out` and `blocked`.
- **Assets** (docks, charging stations, pick/drop stations, door/lift hooks) carry their own
  `asset_version`, independently of the map version, and attach to a parent node.
- **Versioning:** the document carries `facility_map_version` (monotonic) and the schema its own
  SemVer; both are independent of software releases.

[facilities/warehouse_ref.yaml](../../facilities/warehouse_ref.yaml) describes the existing
`worlds/warehouse.sdf` twin: three longitudinal aisles at y = +2.9, 0.0 and -2.9 between four rack
rows, west and east halls, the four pick/drop stations from the world file, a charging bay, a
narrow-aisle speed limit over the central aisle and a keep-out polygon over the static pallet stack.
Node poses are engineering layout estimates [EST]; the world file remains the physics source of
truth, and the facility file the routing source of truth.

Routing is minimum-time Dijkstra over the lane graph, so a narrow-aisle speed cap costs time rather
than being expressed in metres. Active `blocked` zones remove lanes; active `keep_out` zones make a
node illegal, and the validator rejects a facility that places a node inside one.

Validation is two-stage: JSON Schema for shape and types, then structural rules in
`FacilityMap.validate()` — duplicate ids, unknown edge endpoints, self-loops, asset parents, zone
polygon size, speed-limit zones without a limit, and warnings for isolated or unreachable nodes.

## 3. Exporters

External formats are views, not storage:

- **Nav2 GeoJSON** — a `FeatureCollection` of node points, edge linestrings, zone polygons and asset
  points, with the map version in the document properties. This exporter is used for round-trip
  tests ([tests/test_facility.py](../../tests/test_facility.py)).
- **RMF navigation graph** — one level named after the facility frame, with vertices and lanes.
- **LIF** — a lane-indexed view with integer vertex/lane indices.
- **VDA 5050 order document** — v3 envelope (`headerId`, `timestamp`, `version`, `manufacturer`,
  `serialNumber`) plus nodes and edges with `sequenceId`, a `released` flag implementing the
  released-base + horizon model, and `apply_horizon_update()` for monotonic base extension.
  `vehicle_state()` builds the matching v3 state document (position, battery, node/edge/action
  states, safety state). Both validate against the upstream JSON schemas vendored at
  `schemas/vda5050/` ([tests/test_vda5050.py](../../tests/test_vda5050.py)).
  `vda_mqtt.py` adds the thin MQTT transport decided at gate G-E: VDA-convention topics
  (`vda5050/v3/{order,state,instantActions}/{manufacturer}/{serialNumber}`), pluggable
  paho-compatible client, inbound order → `OrderService` mapping, outbound `vehicleState` /
  `instantActions` publishing ([tests/test_vda_mqtt.py](../../tests/test_vda_mqtt.py)). This is
  schema conformance plus transport, not a conformance certificate — no live master has
  interop-tested it.

Known gap: the RMF and LIF exports have not been imported by the upstream tools. Their shapes follow
the intent recorded in FR-F1; verifying them against a running Open-RMF or traffic-editor instance is
open work.

## 4. Capability dispatch (default deny)

A task names the capabilities it requires. Dispatch only assigns it to a robot that:

1. declares every required capability,
2. has each of them verified when `require_verified` is set (a declared-only capability is refused),
3. is available with battery at or above the minimum, and
4. has a route to the pickup and from the pickup to the dropoff.

A task that declares no requirements is denied (`UNDECLARED_TASK_REQUIREMENTS`) rather than treated
as universally assignable. Capability failures are reported before transient state, so a task no
robot could ever perform reads as a capability gap rather than as fleet congestion. Among eligible
robots the nearest (shortest time to pickup) wins, with robot id as a deterministic tie-break.

Verification is a recorded reference on the capability, not a safety claim. Every reference this
project can honestly produce today points at simulation evidence.

## 5. Coordination and order lifecycle

The baseline is deliberately small (ADR-008) and deadlock-free by construction:

- A robot reserves **every node and lane of its whole route atomically**. If any part is held by
  another robot, the order stays queued and nothing is reserved — so no robot ever holds
  reservations while waiting for more, and no cyclic wait can form.
- Reservations are released as the robot advances, and all of them on completion, failure or
  verification parking. The cost of the all-or-nothing rule is reduced concurrency on shared aisles;
  finer-grained release/reservation and negotiation are future work.
- Order states: `PENDING` → `IN_PROGRESS` → `COMPLETED`, with `REJECTED` for default-deny or invalid
  orders, `FAILED` for a confirmed failed execution, and `NEEDS_VERIFICATION` for an ambiguous
  pick/drop outcome. An ambiguous outcome parks the order and frees the robot; it is never guessed
  into `COMPLETED`.
- Idempotency keys make re-submission of the same request return the existing order. Reusing an
  existing `order_id` with a different key is an error, not a silent duplicate.
- Comms loss: because the entire route is released to the robot at assignment, a robot that loses
  connectivity finishes its released base and reports on reconnect (FR-F3 store-and-forward). The
  order completes only during that reconciliation and records that comms were lost.
- **Order bookkeeping is indexed.** Orders are kept in submission order for reporting, but lookup
  goes through an order-id dict, `PENDING` orders live in a separate worklist, and each robot's
  active order is tracked in a dict. Submission, id lookup, dispatch and completion therefore cost
  the same whether the coordinator holds 10 orders or 4,000; no path scans the order list except
  the reporting snapshots, which are linear by nature (section 8 measures the effect).
- **Charging is a first-class coordinator behaviour, not an order.** An idle robot whose battery
  falls below `charge_threshold` (default 30%) is dispatched to the nearest reachable
  `charging_station` asset under the same whole-route reservation rules as order work, docks on
  arrival, and recharges via `coordinator.tick(dt)` until `charge_resume` (default 80%, hysteresis
  so a robot does not oscillate). While it charges it counts as *recovering*: low-battery orders
  queue instead of being permanently rejected when the facility has chargers, and denials caused
  only by charging robots are retryable. A facility with no charging stations keeps the permanent
  `LOW_BATTERY` rejection, and a robot at 0% is stranded rather than sent driving on nothing.
  `tick` has no wall-clock assumption — the simulation calls it per step and a live gateway would
  call it on its own schedule.

## 6. Order API (FR-F7)

`api.py` exposes the coordinator as a task/order surface, and
[tools/serve_fleet_api.py](../../tools/serve_fleet_api.py) serves it over JSON/HTTP with the Python
standard library only; no web framework dependency was added. Two surfaces share one service object:

- **WMS-facing:** `POST /api/v1/orders` for intake, `GET /api/v1/orders[/{id}]` for query, and
  `POST /api/v1/orders/{id}/verification` to resolve a parked ambiguous outcome.
- **Robot gateway:** `POST /api/v1/robots/{id}/position|completed|connectivity`, the callbacks a VDA 5050
  or Nav2 bridge would deliver, plus `POST /api/v1/dispatch` to run the queue.

`POST /orders` requires an `Idempotency-Key` header (or an equivalent body field; a mismatch between the two is refused). Replaying a key returns the original order with HTTP 200 and
`idempotent_replay: true` instead of 201, and reusing an order id with a different key is a 409. Unknown
nodes, malformed or undeclared fields and malformed JSON are refused with 400 before an order exists.
Capability denial stays a coordinator decision, so it appears as a `REJECTED` order rather than as an
HTTP error: the transport does not second-guess dispatch. Comms loss is visible over the API — a
completion callback from an offline robot answers 202 `AWAITING_RECONCILIATION`, and the order only
completes when the robot reports its link back.

The service is a skeleton with optional hardening: `make_server`/`serve_fleet_api` support
bearer-token auth (all routes except `/health`), TLS via `--cert`/`--key`, and per-client
token-bucket rate limiting via `--rate-limit`. There is still no authorisation model, clock
synchronisation or WMS adapter, and the contract has not been exercised against a real WMS.
State is single-process; `state_io.py` adds an optional restart-safe persistence format —
`OrderService(state_path=...)` writes the full coordinator state atomically on every mutating
call and `serve_fleet_api.py --state-file` reloads it on start, preserving orders, idempotency
keys, reservations, in-flight routes, charge tasks and robot state. It is a single JSON document,
not a database: no replication, no concurrent writers, no schema migration beyond the version
field. It changes none of the coordinator's rules: default-deny dispatch, whole-route
reservation, idempotency and verification parking remain the authority, and the API only
exposes them.

## 7. What the scenario runner verifies, and what it does not

`tools/run_fleet_sim.py` runs two reference AMRs over the facility graph: one west-to-east through
the north aisle, one west-to-east through the south aisle, plus a payload order the fleet must
refuse. Robots advance at lane speed limits in fixed steps; the coordinator records reservations and
lane ownership. Exit status is non-zero if a move order does not complete, the payload order is not
denied for the missing capability, or a lane is traversed without its reservation.

That is a **software** simulation of coordination logic. It does not run Gazebo, Nav2, `ros2_control`
or DDS, and it does not model collisions, kinematics, sensor noise or Wi-Fi behaviour. Two AMRs
completing coordinated missions in the physics twin is still open Phase 4 work, and nothing here is
evidence about the physical warehouse.

## 8. Measured throughput

`tools/benchmark_fleet.py` measures the coordinator in one Python process on one host. It is a
wall-clock benchmark of the software layer: no robot, ROS 2, Gazebo, DDS or Wi-Fi is involved, so
these are coordinator costs and completion rates, not a fleet-throughput prediction. The same
script is runnable by anyone with the repository, a Python 3 interpreter and no extra
dependencies:

```
python tools/benchmark_fleet.py            # full run, writes generated/benchmark_report.json
python tools/benchmark_fleet.py --quick    # small smoke run (CI)
```

Five workloads are reported: `intake` (submission cost), `dispatch` (one `assign_pending` pass
over a backlog, i.e. capability matching plus a shortest-path search per order), `cycle`
(sequential full order lifecycles at growing backlog sizes), `fleet` (closed-loop saturation run
through `FleetSimulator`) and `api` (concurrent `POST /api/v1/orders` over loopback HTTP).

**Result of one full run** (Windows 11, AMD64, 12 logical CPUs, Python 3.13.5, 2,000 intake and
dispatch orders, 1,000 HTTP requests at concurrency 8, 40 fleet orders, charging model enabled)
[FACT — measured on that host, at that revision; not reproducible on other hardware]:

| Workload | Sample | Result |
|---|---|---|
| `intake` | 2,000 orders | 255,594 orders/s (3.9 µs/order) |
| `dispatch` | 2,000 orders, one pass | 196,257 decisions/s; 2 started, 0 pending, 1,998 rejected |
| `cycle` | 250 / 1,000 / 4,000 lifecycles | 1,019 / 1,097 / 1,033 orders/s (~950 µs per order) |
| `fleet` | 40 orders, 2 robots | **40 completed, 0 rejected**, 0 violations, 1,621.8 s simulated, 88.8 completed orders per simulated hour |
| `api` | 1,000 POSTs, 8 clients | 1,535 req/s; p50 1.54 ms, p95 3.70 ms, p99 6.18 ms; no HTTP errors |

The whole run took 7.6 s of wall time. Run-to-run spread on this host is material, especially for
the short `intake` window and the API latency percentiles: earlier runs of nearby revisions
measured 92,908–225,251 orders/s for `intake`, 301–1,097 orders/s for `cycle`, and 825–1,535
req/s for the API. Treat the figures as an order of magnitude for one developer machine under
one interpreter, not as a stable constant.

What the numbers show, in plain terms:

- **Per-order cost no longer grows with the backlog.** Order lookup, pending selection and
  completion now use the order-id index, the `PENDING` worklist and the per-robot active-order map
  (section 5) instead of scanning the order list. The `cycle` workload moved from 389 / 175 / 135
  orders/s to 523 / 526 / 301 orders/s and is flat from 250 to 1,000 lifecycles. The 4,000-order
  size still reads slower, but that is the host, not the queue: repeating a fixed 250-order workload
  for the same wall time reproduces the same rise (about 1.7 to 3.7 ms/order at constant backlog),
  and running the sizes largest-first instead makes 4,000 the fastest of the three (2.93 ms/order).
  A pre-filled list of 8,000 terminal orders changes a 250-cycle run only within that same spread,
  so the remaining variation is warm-up and sustained-load behaviour of one developer machine. The
  figure is reported as measured, not as a claim that the coordinator is now constant-time on any
  hardware.
- **Dispatch is cheap per decision, but the baseline does not queue.** With two robots and 50 or
  more orders in one pass, two orders start and the rest are rejected (`NO_ELIGIBLE_ROBOT`: a busy
  robot reads as `UNAVAILABLE`). The coordinator's queue only holds orders whose route is reserved
  by another robot; it is not a multi-order backlog queue. This is measured behaviour of the
  baseline, not a bug fixed in the benchmark.
- **The closed loop now ends on demand, not on battery.** With the charging model, the `fleet`
  workload completes all 40 submitted orders: robots that drop below the charge threshold dock at
  `charge_west`, recharge to the resume threshold, and take further orders. Simulated time grows
  (1,621.8 s vs 431.8 s before) because charging dwell is now simulated, and throughput per
  simulated hour is lower (88.8 vs 108.4) for the same reason — the fleet does strictly more work.
  The run converges with zero reservation violations and no order left pending.
- **The API is coordination-bound, not transport-bound at this size.** 715 requests/s over 8
  persistent connections with sub-30 ms p99 includes JSON parsing, validation and a full order
  submission; the stdlib HTTP server is not the limiting factor at this load.

No speed threshold is asserted in CI or in the tests: non-zero exit means a correctness failure
(an unaccounted order, a stalled order, a reservation violation or an HTTP error), never a slow
number. `tests/test_fleet_benchmark.py` runs the same workloads at tiny sizes and checks only
accounting and report shape.

## 9. Validation performed

- `python tools/check_facility.py` — 1 document, 0 errors, 0 warnings.
- `python tools/run_fleet_sim.py` — both move orders `COMPLETED`, payload order denied with the
  missing capability cited, 0 reservation violations, report written to `generated/fleet_report.json`.
- `python tools/benchmark_fleet.py` — exit 0; full run 19.6 s wall, numbers in section 8
  (`generated/benchmark_report.json`). `python tools/benchmark_fleet.py --quick` is the CI smoke step.
- `python -m unittest tests.test_fleet_benchmark -v` — 7 tests, all passing: intake accounting,
  dispatch accounting, lifecycle completion, fleet convergence without violations, API success and
  order count, percentile edges, and failure reporting for an incomplete cycle.
- `python -m unittest tests.test_facility -v` — 43 tests, all passing: schema and structural
  validation, routing with speed limits and blocked lanes, exporter round-trip and VDA 5050 horizon
  rules, default-deny dispatch, queueing, idempotency, verification parking, comms-loss
  reconciliation, determinism, reservation release, and a guard asserting that submission replay,
  `order`, `has_order`, dispatch and `active_order` never walk the order list.
- `python -m unittest tests.test_fleet_api -v` — 29 tests, all passing, exercising the order API over a
  real `ThreadingHTTPServer` on an ephemeral loopback port: intake, idempotent replay, key/order-id
  conflicts, validation errors, default-deny dispatch, reservation and queueing, ambiguous outcome and
  verification, comms-loss reconciliation, robot callbacks, state filtering, 404/405 handling and eight
  concurrent submissions under one idempotency key.
- `python -m unittest tests.test_state_io -v` — 11 tests, all passing: state round-trip fidelity
  (orders, reservations, routes, charge tasks, robot capabilities, tuning), in-flight order resumption
  after restore, idempotent replay across restart, charge-task recovery, and rejection of foreign,
  malformed or newer-version documents; plus service-level persistence on mutation and replay-key
  rebuild.
- Charging coverage lives in `tests/test_facility.py` (`ChargingTests`, 5 tests): retryable
  low-battery queueing, permanent rejection without chargers, charge dispatch and reservation,
  full dock→charge→resume→order cycle, and the stranded empty-battery case.

## 10. Unresolved

- Coordination algorithm beyond all-or-nothing reservation (negotiation, partial reservation,
  multi-robot Gazebo validation).
- RMF graph and LIF export verification against upstream tooling.
- VDA 5050 live-master interop (gate G-E remainder): the v3 order/state/instantActions codecs are
  schema-valid and `vda_mqtt.py` implements the MQTT transport, but no certification-body or real
  master has validated the exchange.
- Order API hardening beyond auth/TLS/rate-limit: authorisation scopes, replication and contract
  validation against an actual WMS. The current surface — including its optional single-file state
  persistence — is a skeleton, not an interoperable contract.
- Charging fidelity: the model is a scalar battery fraction recharged at a fixed rate while docked;
  it does not model charger contention, battery-swap, charge-curve nonlinearity, or what a robot
  does when every charger is reserved (it waits, then stays low-battery-rejected).
- Throughput characterisation beyond one host and one closed-loop scenario (section 8). The
  numbers say nothing about ROS 2, Gazebo or a physical fleet.
- Material-handling and docking hardware remain stubs; nothing in this layer is a safety claim.
