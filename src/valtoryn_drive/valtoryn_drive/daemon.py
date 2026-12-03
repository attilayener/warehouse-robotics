"""Valtoryn drive daemon: owns the CAN bus and serves joint I/O.

The daemon currently owns an in-process virtual CAN bus and one
VirtualCiA402Drive per actuated joint. It exposes a JSON-lines TCP
endpoint used by the ROS 2 hardware component and the software HIL
runner. A physical SocketCAN/CiA 402 drive adapter is not implemented;
non-virtual bus specifications are rejected explicitly.

Endpoint protocol (one JSON object per line, TCP):

- ``{"type": "command", "commands": {"<joint>": <rad/s>, ...}}``
  Sends each joint's target velocity (RPDO1 controlword is managed by
  the daemon's enable sequence) and replies with a state snapshot.
- ``{"type": "enable"}`` / ``{"type": "disable"}``
  Runs the CiA 402 shutdown -> switch-on -> enable-operation sequence
  (or quick-stop/disable) on every drive; replies with a snapshot.
- ``{"type": "state"}``
  Replies with a snapshot and no bus traffic.
- ``{"type": "heartbeat"}``
  Liveness probe; replies ``{"type": "heartbeat", "t": <monotonic>}``.
- ``{"type": "fault", "joint": "<joint>", "code": <int>}``
  Injects a fault on a virtual drive (HIL fault scenarios only; rejected
  on socketcan buses).

Every reply except heartbeat is::

    {"type": "state", "t": <monotonic>,
     "drives": {"<joint>": {position, velocity, target_velocity, state,
                            statusword, error_code, mode, fault}}}
"""
from __future__ import annotations

import json
import math
import socket
import threading
import time
from dataclasses import dataclass

from . import canopen as co
from .canopen import CanFrame, CiA402State
from .virtual_bus import VirtualCanBus, open_bus
from .virtual_drive import DriveConfig, VirtualCiA402Drive


@dataclass
class JointSpec:
    """One actuated joint = one CAN node on the bus."""

    name: str
    node_id: int
    max_velocity: float = 10.0
    velocity_tau: float = 0.05
    encoder_resolution: float = 0.0
    velocity_noise: float = 0.0


class DriveDaemon:
    """Owns the bus, drives the joint nodes, serves the TCP endpoint."""

    def __init__(
        self,
        bus_spec: str = "virtual",
        joints: list[JointSpec] | None = None,
        control_period: float = 0.01,
        bitrate: int = 500_000,
    ) -> None:
        if not (bus_spec == "virtual" or bus_spec.startswith("virtual:")):
            raise RuntimeError(
                "DriveDaemon currently supports virtual buses only. "
                "The physical SocketCAN/CiA 402 drive adapter is not implemented; "
                "do not connect real motors. See issue #18."
            )
        self.bus = open_bus(bus_spec, bitrate=bitrate)
        self.control_period = control_period
        self._joints: dict[str, VirtualCiA402Drive] = {}
        self._by_node: dict[int, VirtualCiA402Drive] = {}
        for spec in joints or []:
            drive = VirtualCiA402Drive(
                self.bus,
                DriveConfig(
                    node_id=spec.node_id,
                    name=spec.name,
                    max_velocity=spec.max_velocity,
                    velocity_tau=spec.velocity_tau,
                    encoder_resolution=spec.encoder_resolution,
                    velocity_noise=spec.velocity_noise,
                ),
            )
            self._joints[spec.name] = drive
            self._by_node[spec.node_id] = drive
        self._enabled = False
        self._running = False
        self._control_thread: threading.Thread | None = None
        self._listener: socket.socket | None = None
        self._clients: list[socket.socket] = []
        self._lock = threading.Lock()
        self._start_monotonic = time.monotonic()

    # -- lifecycle ------------------------------------------------------------
    def start_control_loop(self) -> None:
        """Start the cyclic drive update (PDO/heartbeat emission)."""
        if self._control_thread is not None:
            return
        self._running = True
        self._control_thread = threading.Thread(
            target=self._control_loop, name="drive-control", daemon=True
        )
        self._control_thread.start()

    def stop(self) -> None:
        self._running = False
        if self._control_thread is not None:
            self._control_thread.join(timeout=2.0)
        for sock in list(self._clients):
            self._close_client(sock)
        if self._listener is not None:
            self._listener.close()
            self._listener = None
        self.bus.close()

    def _control_loop(self) -> None:
        next_tick = time.monotonic()
        while self._running:
            for drive in self._joints.values():
                drive.tick(self.control_period)
            next_tick += self.control_period
            delay = next_tick - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            else:
                next_tick = time.monotonic()

    # -- CiA 402 sequencing ------------------------------------------------------
    def _enable_all(self) -> None:
        """NMT start + shutdown/switch-on/enable per drive, one RPDO each."""
        self.bus.send(CanFrame(co.NMT_COB_ID, bytes([co.NMT_START, 0x00])))
        for name, drive in self._joints.items():
            self._send_rpdo(drive, co.CW_SHUTDOWN, 0)
            self._send_rpdo(drive, co.CW_SWITCH_ON, 0)
            self._send_rpdo(drive, co.CW_ENABLE_OPERATION, 0)
        self._enabled = True

    def _disable_all(self) -> None:
        for drive in self._joints.values():
            self._send_rpdo(drive, co.CW_QUICK_STOP, 0)
            self._send_rpdo(drive, co.CW_DISABLE_VOLTAGE, 0)
        self.bus.send(CanFrame(co.NMT_COB_ID, bytes([co.NMT_STOP, 0x00])))
        self._enabled = False

    def _send_rpdo(self, drive: VirtualCiA402Drive, cw: int, vel: float) -> None:
        vel_mrad = int(round(vel / co.VEL_UNIT_RAD))
        self.bus.send(
            CanFrame(
                co.RPDO1_BASE + drive.node_id,
                co.encode_rpdo1(cw, vel_mrad),
            )
        )

    # -- command application -----------------------------------------------------
    def apply_command(self, commands: dict[str, float]) -> None:
        """Validate a complete joint command, then apply it atomically."""
        if not isinstance(commands, dict):
            raise ValueError("'commands' must be a JSON object")

        prepared: list[tuple[str, float, VirtualCiA402Drive]] = []
        with self._lock:
            # Validate every joint/value before mutating any drive. In
            # particular, NaN must not pass through min/max clamping and
            # become a full-scale positive command.
            for name, raw_velocity in commands.items():
                if not isinstance(name, str):
                    raise ValueError("joint names must be strings")
                drive = self._joints.get(name)
                if drive is None:
                    raise KeyError(f"unknown joint '{name}'")
                if isinstance(raw_velocity, bool) or not isinstance(raw_velocity, (int, float)):
                    raise ValueError(f"velocity for '{name}' must be a finite JSON number")
                try:
                    velocity = float(raw_velocity)
                except (TypeError, ValueError, OverflowError) as exc:
                    raise ValueError(
                        f"velocity for '{name}' must be a finite JSON number"
                    ) from exc
                if not math.isfinite(velocity):
                    raise ValueError(f"velocity for '{name}' must be finite")
                prepared.append((name, velocity, drive))

            for _name, velocity, drive in prepared:
                drive.set_target_velocity(velocity)

            if self._enabled:
                # Push an enable-state RPDO carrying the new setpoints so
                # the drives see fresh commands immediately.
                for _name, velocity, drive in prepared:
                    if drive.state == CiA402State.OPERATION_ENABLED:
                        self._send_rpdo(drive, co.CW_ENABLE_OPERATION, velocity)

    # -- state snapshot -----------------------------------------------------------
    def snapshot(self) -> dict:
        return {
            "type": "state",
            "t": time.monotonic() - self._start_monotonic,
            "enabled": self._enabled,
            "drives": {name: d.snapshot() for name, d in self._joints.items()},
        }

    # -- TCP endpoint ---------------------------------------------------------------
    def serve_forever(self, host: str = "127.0.0.1", port: int = 7700) -> None:
        """Blocking TCP server; run in a thread for tests."""
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind((host, port))
        self._listener.listen(4)
        self._listener.settimeout(0.5)
        while self._listener is not None:
            try:
                conn, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(
                target=self._serve_client, args=(conn,), daemon=True
            ).start()

    def _serve_client(self, conn: socket.socket) -> None:
        self._clients.append(conn)
        buf = b""
        try:
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not line.strip():
                        continue
                    reply = self._handle(line)
                    if reply is not None:
                        conn.sendall(json.dumps(reply).encode() + b"\n")
        except (OSError, json.JSONDecodeError):
            pass
        finally:
            self._close_client(conn)

    def _close_client(self, conn: socket.socket) -> None:
        try:
            conn.close()
        except OSError:
            pass
        if conn in self._clients:
            self._clients.remove(conn)

    def _handle(self, line: bytes) -> dict | None:
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            return {"type": "error", "error": "invalid JSON"}
        if not isinstance(msg, dict):
            return {"type": "error", "error": "request must be a JSON object"}
        mtype = msg.get("type")
        try:
            if mtype == "command":
                self.apply_command(msg.get("commands", {}))
                return self.snapshot()
            if mtype == "enable":
                self._enable_all()
                return self.snapshot()
            if mtype == "disable":
                self._disable_all()
                return self.snapshot()
            if mtype == "state":
                return self.snapshot()
            if mtype == "heartbeat":
                return {
                    "type": "heartbeat",
                    "t": time.monotonic() - self._start_monotonic,
                }
            if mtype == "fault":
                if not isinstance(self.bus, VirtualCanBus):
                    return {"type": "error", "error": "fault injection is virtual-bus only"}
                drive = self._joints.get(msg.get("joint", ""))
                if drive is None:
                    return {"type": "error", "error": "unknown joint"}
                drive.inject_fault(int(msg.get("code", 0x7500)))
                return self.snapshot()
        except (KeyError, TypeError, ValueError) as exc:
            return {"type": "error", "error": str(exc)}
        return {"type": "error", "error": f"unknown message type '{mtype}'"}

    # -- helpers -------------------------------------------------------------------
    @staticmethod
    def parse_joints(args: list[str]) -> list[JointSpec]:
        """Parse repeated ``name:node_id[:max_vel]`` specs."""
        joints = []
        for arg in args:
            parts = arg.split(":")
            name = parts[0]
            node_id = int(parts[1])
            max_vel = float(parts[2]) if len(parts) > 2 else 10.0
            joints.append(JointSpec(name=name, node_id=node_id, max_velocity=max_vel))
        return joints
