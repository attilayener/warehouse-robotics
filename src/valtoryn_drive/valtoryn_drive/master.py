"""Master-side CiA 402 node: the daemon's view of a *physical* drive.

On the virtual bus the daemon owns simulated slave nodes
(:class:`~valtoryn_drive.virtual_drive.VirtualCiA402Drive`). On a real bus
the drives are separate devices, so the daemon needs the other half of the
protocol: an NMT master, an SDO client (expedited and segmented), an RPDO1
producer, TPDO1/TPDO2 consumers, heartbeat consumer and node-guard
watchdog, and the CiA 402 enable sequence that waits for the drive to
confirm each controlword transition instead of assuming it.

This class is transport-agnostic: it talks to anything with ``send`` and
``subscribe``, so the physical code path is exercised offline by putting
one of these and a :class:`VirtualCiA402Drive` on the same
:class:`~valtoryn_drive.virtual_bus.VirtualCanBus`.
"""
from __future__ import annotations

import threading
import time
from typing import Iterable

from . import canopen as co
from .canopen import CanFrame, CiA402State, SdoResponse
from .eds import DriveEds


class SdoError(RuntimeError):
    """An SDO transfer failed (timeout or drive abort)."""


class SdoAbort(SdoError):
    """The drive aborted the SDO transfer."""

    def __init__(self, index: int, subindex: int, code: int) -> None:
        super().__init__(
            f"SDO abort on {index:#06x}:{subindex} code {code:#010x}"
        )
        self.index = index
        self.subindex = subindex
        self.code = code


class SdoTimeout(SdoError):
    """No SDO response within the deadline."""


class PhysicalCiA402Drive:
    """Master-side driver for one physical CiA 402 node."""

    def __init__(self, bus, eds: DriveEds, control_period: float = 0.01) -> None:
        self.bus = bus
        self.eds = eds
        self.node_id = eds.node_id
        self.control_period = control_period

        self.state = CiA402State.NOT_READY_TO_SWITCH_ON
        self._statusword = 0
        self._error_code = 0
        self._mode = 0
        self._position = 0.0
        self._velocity = 0.0
        self._target_velocity = 0.0
        self._controlword = 0
        self._fault = False
        self._enabled = False
        self._nmt_operational = False

        self._created = time.monotonic()
        self._last_heartbeat = 0.0
        self._heartbeat_state: int | None = None
        self._last_tpdo1 = 0.0
        self._last_tpdo2 = 0.0
        self._tpdo1_raw: dict[str, float] = {}
        self._tpdo2_raw: dict[str, float] = {}

        self._lock = threading.RLock()
        self._rx: list[SdoResponse] = []

        self._subscribe()

    # -- bus wiring ------------------------------------------------------------
    def _subscribe(self) -> None:
        for cob_id in (
            self.eds.tpdo1_cob_id,
            self.eds.tpdo2_cob_id,
            self.eds.heartbeat_cob_id,
            co.EMCY_BASE + self.node_id,
        ):
            self.bus.subscribe(cob_id, self.on_frame)
        # All SDO responses for this node share the SDO RX COB-ID.
        self.bus.subscribe(co.SDO_RX_BASE + self.node_id, self.on_frame)

    def on_frame(self, frame: CanFrame) -> None:
        cob = frame.arbitration_id
        if cob == self.eds.tpdo1_cob_id:
            self._on_tpdo1(frame)
        elif cob == self.eds.tpdo2_cob_id:
            self._on_tpdo2(frame)
        elif cob == self.eds.heartbeat_cob_id:
            self._on_heartbeat(frame)
        elif cob == co.EMCY_BASE + self.node_id:
            self._on_emcy(frame)
        elif cob == co.SDO_RX_BASE + self.node_id:
            parsed = co.parse_sdo_frame(frame)
            if parsed is not None:
                with self._lock:
                    self._rx.append(parsed)

    def _on_tpdo1(self, frame: CanFrame) -> None:
        try:
            values = self.eds.decode_tpdo1(frame.data)
        except ValueError:
            return
        with self._lock:
            self._tpdo1_raw = values
            self._position = float(values.get("position", self._position))
            self._velocity = float(values.get("velocity", self._velocity))
            self._last_tpdo1 = time.monotonic()

    def _on_tpdo2(self, frame: CanFrame) -> None:
        try:
            values = self.eds.decode_tpdo2(frame.data)
        except ValueError:
            return
        with self._lock:
            self._tpdo2_raw = values
            statusword = int(values.get("statusword", 0))
            self._statusword = statusword
            self._error_code = int(values.get("error_code", 0))
            self._mode = int(values.get("mode", self._mode))
            self._last_tpdo2 = time.monotonic()
        self.state = co.decode_statusword(statusword)
        self._fault = self.state is CiA402State.FAULT

    def _on_heartbeat(self, frame: CanFrame) -> None:
        parsed = co.decode_heartbeat(frame.data)
        if parsed is None:
            return
        state, _toggle = parsed
        with self._lock:
            self._heartbeat_state = state
            self._last_heartbeat = time.monotonic()

    def _on_emcy(self, frame: CanFrame) -> None:
        if len(frame.data) >= 2:
            self._error_code = int.from_bytes(frame.data[:2], "little")
            self._fault = True

    # -- liveness --------------------------------------------------------------
    @property
    def heartbeat_age(self) -> float:
        if self._last_heartbeat <= 0.0:
            return time.monotonic() - self._created
        return time.monotonic() - self._last_heartbeat

    @property
    def heartbeat_ok(self) -> bool:
        """Node-guard verdict: a heartbeat arrived inside the EDS deadline."""
        return self.heartbeat_age <= self.eds.heartbeat_timeout

    @property
    def lost(self) -> bool:
        return not self.heartbeat_ok

    # -- SDO client ------------------------------------------------------------
    def _await_response(self, deadline: float) -> SdoResponse | None:
        while time.monotonic() < deadline:
            with self._lock:
                if self._rx:
                    return self._rx.pop(0)
            time.sleep(0.002)
        return None

    def _request(self, frame: CanFrame, index: int, subindex: int, timeout: float) -> SdoResponse:
        with self._lock:
            self._rx.clear()
        self.bus.send(frame)
        response = self._await_response(time.monotonic() + timeout)
        if response is None:
            raise SdoTimeout(
                f"no SDO response from node {self.node_id} for "
                f"{index:#06x}:{subindex} within {timeout:.3f}s"
            )
        if response.aborted:
            raise SdoAbort(index, subindex, response.abort_code or 0)
        return response

    def read_sdo(
        self, index: int, subindex: int = 0, timeout: float | None = None
    ) -> bytes:
        """Read an object, following a segmented transfer when offered."""
        timeout = self.eds.sdo_timeout if timeout is None else timeout
        response = self._request(
            co.sdo_upload_request(index, subindex, self.node_id),
            index,
            subindex,
            timeout,
        )
        if not response.segmented:
            return response.data

        deadline = time.monotonic() + max(timeout * 8, 1.0)
        chunks: list[bytes] = []
        toggle = 0
        while True:
            segment = self._request(
                co.sdo_upload_segment_request(toggle, self.node_id),
                index,
                subindex,
                max(timeout, 0.05),
            )
            if not segment.segment:
                raise SdoError(
                    f"node {self.node_id} did not continue segmented upload of "
                    f"{index:#06x}:{subindex}"
                )
            if segment.toggle != toggle:
                raise SdoError(
                    f"node {self.node_id} SDO toggle mismatch on {index:#06x}:"
                    f"{subindex} (expected {toggle}, got {segment.toggle})"
                )
            chunks.append(segment.data)
            toggle ^= 1
            if segment.last:
                break
            if time.monotonic() > deadline:
                raise SdoTimeout(
                    f"segmented SDO upload of {index:#06x}:{subindex} exceeded "
                    f"{deadline - time.monotonic():.1f}s"
                )
        data = b"".join(chunks)
        if response.total_size is not None:
            data = data[: response.total_size]
        return data

    def write_sdo(
        self, index: int, subindex: int, data: bytes, timeout: float | None = None
    ) -> None:
        """Write an object, using a segmented transfer above 4 bytes."""
        timeout = self.eds.sdo_timeout if timeout is None else timeout
        data = bytes(data)
        if len(data) <= 4:
            self._request(
                co.sdo_download_for(index, subindex, data, self.node_id),
                index,
                subindex,
                timeout,
            )
            return
        self._request(
            co.sdo_download_initiate(index, subindex, len(data), self.node_id),
            index,
            subindex,
            timeout,
        )
        toggle = 0
        offset = 0
        while offset < len(data):
            chunk = data[offset : offset + 7]
            offset += len(chunk)
            last = offset >= len(data)
            ack = self._request(
                co.sdo_download_segment(chunk, toggle, last, self.node_id),
                index,
                subindex,
                max(timeout, 0.05),
            )
            if ack.toggle != toggle and not last:
                raise SdoError(
                    f"node {self.node_id} SDO toggle mismatch on {index:#06x}:"
                    f"{subindex} (expected {toggle}, got {ack.toggle})"
                )
            toggle ^= 1

    # -- controlword / RPDO1 ---------------------------------------------------
    def send_controlword(self, controlword: int, target_velocity: float = 0.0) -> None:
        vmax = self.eds.max_velocity
        velocity = max(-vmax, min(vmax, float(target_velocity)))
        with self._lock:
            self._controlword = controlword & 0xFFFF
            self._target_velocity = velocity
        self.bus.send(
            CanFrame(
                self.eds.rpdo1_cob_id,
                self.eds.encode_rpdo1(controlword, velocity),
            )
        )

    def command_velocity(self, velocity: float) -> None:
        """Send a velocity setpoint; the drive must already be enabled."""
        self.send_controlword(co.CW_ENABLE_OPERATION, velocity)

    def _wait_for_state(
        self, states: Iterable[CiA402State], deadline: float
    ) -> bool:
        wanted = set(states)
        while time.monotonic() < deadline:
            if self.state in wanted:
                return True
            try:
                raw = self.read_sdo(co.OD_STATUSWORD, 0, timeout=self.eds.sdo_timeout)
            except SdoError:
                pass
            else:
                if raw:
                    self._statusword = int.from_bytes(raw[:2], "little")
                    self.state = co.decode_statusword(self._statusword)
                    if self.state in wanted:
                        return True
            time.sleep(0.01)
        return self.state in wanted

    def enable(self, step_timeout: float | None = None) -> bool:
        """NMT start, then shutdown -> switch-on -> enable-operation.

        Each transition is confirmed by the drive's statusword before the
        next controlword is sent, which is what CiA 402 requires and what a
        real drive enforces.
        """
        step_timeout = (
            step_timeout
            if step_timeout is not None
            else max(6 * self.eds.heartbeat_timeout, 1.0)
        )
        self.bus.send(CanFrame(co.NMT_COB_ID, bytes([co.NMT_START, 0x00])))
        self._nmt_operational = True

        # Clear a latched fault first; bit 7 is edge-triggered.
        if self.state is CiA402State.FAULT or self._fault:
            self.send_controlword(co.CW_FAULT_RESET)
            time.sleep(self.control_period * 2)
            self.send_controlword(0x0000)
            if not self._wait_for_state(
                {CiA402State.SWITCH_ON_DISABLED}, time.monotonic() + step_timeout
            ):
                return False

        sequence = (
            (co.CW_SHUTDOWN, {CiA402State.READY_TO_SWITCH_ON}),
            (co.CW_SWITCH_ON, {CiA402State.SWITCHED_ON, CiA402State.OPERATION_ENABLED}),
            (co.CW_ENABLE_OPERATION, {CiA402State.OPERATION_ENABLED}),
        )
        for controlword, states in sequence:
            self.send_controlword(controlword)
            if not self._wait_for_state(states, time.monotonic() + step_timeout):
                return False
        self._enabled = True
        return True

    def disable(self) -> None:
        """Quick stop, disable voltage, then NMT stop."""
        self.send_controlword(co.CW_QUICK_STOP)
        self.send_controlword(co.CW_DISABLE_VOLTAGE)
        self.bus.send(CanFrame(co.NMT_COB_ID, bytes([co.NMT_STOP, 0x00])))
        self._nmt_operational = False
        self._enabled = False

    # -- cyclic update ---------------------------------------------------------
    def tick(self, dt: float | None = None) -> None:
        """Refresh watchdog state; the drive itself is not simulated."""
        if self._fault or self.state is CiA402State.FAULT:
            self._fault = True

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "node_id": self.node_id,
                "name": self.eds.name,
                "position": self._position,
                "velocity": self._velocity,
                "target_velocity": self._target_velocity,
                "state": self.state.value,
                "statusword": self._statusword,
                "error_code": self._error_code,
                "mode": self._mode,
                "fault": self._fault,
                "heartbeat_ok": self.heartbeat_ok,
                "heartbeat_age": round(self.heartbeat_age, 4),
                "enabled": self._enabled,
                "controlword": self._controlword,
            }
