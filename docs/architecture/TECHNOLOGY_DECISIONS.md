# Technology decisions — Valtoryn platform

> **Status:** Living technology decision record. Decisions below distinguish adopted software baselines,
> prototypes, deferred options and open procurement/hardware choices. This document records design rationale;
> it is not the implementation status report. See [IMPLEMENTATION_STATUS.md](../engineering/IMPLEMENTATION_STATUS.md)
> and [DEVELOPMENT_ROADMAP.md](../engineering/DEVELOPMENT_ROADMAP.md) for current delivery evidence.
> **Basis:** R01–R08 audited research.

## 1. Decision summary

| # | Decision | Status | Basis |
|---|---|---|---|
| TD-1 | ROS 2 as middleware | **Adopted — ROS 2 Jazzy CI baseline** | Only maintained ecosystem meeting all requirements; R01 §8, R04 §4.1 |
| TD-2 | ROS 2 distribution: Jazzy primary baseline, Lyrical tracked | **Decided — Jazzy on Ubuntu 24.04; CI baseline** | Gate G-A / ADR-013; Lyrical is not the current robot target |
| TD-3 | ros2_control as hardware abstraction | **Adopted — ros2_control software component implemented** | Closest existing match; R01 §2.3, R02 §3.2 |
| TD-4 | Nav2 as navigation stack behind Valtoryn interface | **Adopted — Nav2 in Gazebo simulation/CI** | Multi-kinematics, funded maintainer, plugin model; R01 §3, R06 §8.1 |
| TD-5 | SLAM Toolbox + AMCL/robot_localization for localisation | **Partially implemented — AMCL/SLAM configuration; physical localization unvalidated** | R04 §4.1, R06 §8.5 |
| TD-6 | BehaviorTree.CPP for task orchestration | **Adopted — BehaviorTree.CPP package implemented** | Nav2 precedent; R01 §8 |
| TD-7 | Gazebo Harmonic + ros_gz + gz_ros2_control as default simulator | **Adopted — Gazebo Harmonic CI simulation baseline** | Official ROS Jazzy paired LTS; R04 §2.5, R05 §4 |
| TD-8 | Fast DDS (`rmw_fastrtps_cpp`) default RMW; Zenoh spike | **Configured — rmw_fastrtps_cpp baseline; Zenoh evaluation deferred** | Default best-supported; Zenoh Tier 1 for fleet scale; R04 §2.7, §4.6 |
| TD-9 | VDA 5050 v3 as external fleet protocol only | **Prototype implemented — v3 JSON/MQTT gateway; live interoperability open** | R01 §5.3, R07 §4.3 |
| TD-10 | Open-RMF as optional backend, never core | **Deferred — optional adapter; upstream validation open** | R01 §5.1, R07 §4.3 |
| TD-11 | Minimal reservation-based baseline fleet coordinator | **Implemented baseline — software coordinator and simulation; physical fleet open** | R01 §8, R07 §4.3 |
| TD-12 | Declarative robot config + generated artifacts + capability manifest | **Implemented — robot schemas, manifests and generators; runtime hot-swap open** | R02 §6–7 |
| TD-13 | C++20 for control/RT/interfaces; Python for tools/launch/tests; no Rust on robot path | **Adopted in current codebase — C++ control/ROS components, Python tools and tests** | R04 §4.1 |
| TD-14 | WSL2/dev container for Windows dev; Linux primary | **Development preference — not a required deployment topology** | R04 §4.5, R05 §3.11 |
| TD-15 | Certified safety hardware separate from ROS; ROS read-only consumer | **Adopted architectural boundary — physical safety channel and certification open** | R08 §4, R03 §15.5 |
| TD-16 | Buy certified battery pack/BMS; do not design cell packs in gen-1 | **Recommendation — procurement decision not made** | R08 §3, R03 §11 |
| TD-17 | Differential-drive reference chassis first | **Implemented first reference variant in configuration/simulation; physical chassis unvalidated** | R03 §15.2, R04 controllers, VDA 5050 extensible kinematics |
| TD-18 | rosbag2/MCAP recording; launch_testing + Gazebo-in-loop tests | **Partially implemented — CI scenarios; MCAP recording/release policy open** | R04 §4.4 |
| TD-19 | No new middleware/simulator/navigation/safety stack | **Confirmed constraint** | R01 §8 |

## 2. Explicitly rejected / deferred

| Option | Verdict | Reason |
|---|---|---|
| ROS 1 / custom middleware | Rejected | Ecosystem, lifecycle, security, fleet precedent all ROS 2 (R01) |
| Per-robot forks (alternative A in R02 §6) | Rejected | Violates core requirement |
| Model-driven composition (RobMoSys) | Deferred | Adoption unproven; vocabulary only (R02 §6) |
| Runtime self-describing hot-plug (alternative E) | Deferred/restricted | ros2_control static hardware set; safety risk (R02 §6) |
| VDA 5050 as internal architecture | Rejected | MQTT/JSON edge protocol, QoS 0, no security (R01 §5.3) |
| MassRobotics AMR Interop as primary | Deferred | Dormant since 2021, unlicensed repo (R01 §5.2) |
| Cartographer, Gazebo Classic | Rejected | Unmaintained / absent from Kilted+ (R04 §2.4–2.5) |
| Isaac Sim as default simulator | Deferred | GPU requirement, licence terms unread, Lyrical experimental (R04 §2.5) |
| rclrs (Rust) on robot path | Rejected for now | No stability guarantee, not a released ROS package (R04 §2.8) |
| Hub motors / mecanum for reference robot | Deferred | Insufficient datasheet evidence (R03) |
| First-party safety certification | Rejected | Aim "safety-ready"; buy certified components (R08 §3) |

## 3. Decision gates (must pass before freeze)

| Gate | Content | Owner of evidence |
|---|---|---|
| G-A | Onboard compute BSP supports Ubuntu 26.04 (or container+RT host kernel) | Compute selection workstream |
| G-B | Released Lyrical drivers for chosen LiDAR/IMU/motor drives/cameras | Driver survey |
| G-C | ROS 2 Jazzy integration spike & Gazebo Harmonic simulation: diff_drive + Nav2 + slam_toolbox | Simulation workstream |
| G-D | `ros2_control` Jazzy re-verification of static-hardware claims | Architecture |
| G-E | `vda5050_core` (or alternative) v3.0 capability assessment | Fleet workstream |
| G-F | Concrete-floor `Crr`, wheel derating, caster resistance | Supplier data / measurement |

## 4. Version baseline (proposed, conditional on gates)

| Component | Version | Constraint |
|---|---|---|
| ROS 2 | Jazzy Jalisco (active baseline; LTS to May 2029) | One LTS line per release; pin distro+Gazebo+ros_gz as a unit |
| Gazebo | Harmonic (gz-sim 8, LTS to May 2029) | Pairs natively with Jazzy on Ubuntu 24.04 LTS via packages.ros.org |
| ros2_control / ros2_controllers | 4.x on Jazzy | TwistStamped cmd_vel; HardwareComponentInterfaceParams on_init |
| Nav2 | Jazzy release | Regulated Pure Pursuit, Smac2D, Navfn, AMCL, Collision Monitor |
| slam_toolbox | 2.10.x | LGPL-2.1 — BOM tracking required |
| robot_localization | 3.11.x | Apache-2.0 |
| RMW | rmw_fastrtps_cpp default; rmw_zenoh_cpp spike | Never mix RMWs in one system |
| VDA 5050 | spec 3.0.x; library TBD | Open library lags at v2.0.0 |
| BehaviorTree.CPP | current 4.x | MIT |
| Recording | rosbag2 + MCAP | Default storage |
