"""Virtual CiA 402 drive: a simulated motor drive on a CAN bus.

Speaks the same protocol as a physical CiA 402 drive: NMT state control,
expedited SDO object access, RPDO1 velocity+controlword commands, TPDO1
position/velocity feedback, TPDO2 status/error/mode, heartbeat producer,
and EMCY on fault. The motion plant is a first-order velocity lag with
optional encoder quantisation — the same semantics a real drive exposes,
so the drive daemon and HIL rig cannot tell it apart from hardware.

This is the "motor/drive integration" reference model for Phase 5: it is
what the commissioning tools and the HIL loop run against before a real
drive is connected.
"""
from __future__ import annotations

import math
import struct
import time
from dataclasses import dataclass

from . import canopen as co
from .canopen import CanFrame, CiA402State
from .virtual_bus import VirtualCanBus


@dataclass
class DriveConfig:
    """Configuration for one virtual drive (= one actuated joint)."""

    node_id: int
    name: str = "drive"
    max_velocity: float = 10.0  # rad/s hard limit
    velocity_tau: float = 0.05  # first-order lag, seconds
    encoder_resolution: float = 0.0  # rad quantisation step (0 = ideal)
    velocity_noise: float = 0.0  # rad/s gaussian sigma on feedback
    heartbeat_period: float = 0.1  # seconds
    vendor_id: int = 0x00000001  # 'VALT' placeholder
    product_code: int = 0x00000001
    position: float = 0.0  # initial joint position, rad


class VirtualCiA402Drive:
    """Simulated CiA 402 slave node on a :class:`VirtualCanBus`."""

    def __init__(self, bus: VirtualCanBus, config: DriveConfig) -> None:
        self.bus = bus
        self.cfg = config
        self.node_id = config.node_id
        self.state = CiA402State.SWITCH_ON_DISABLED
        self.mode = co.MODE_NO_SWITCH
        self.error_code = 0
        self._fault = False
        self._controlword = 0
        self._prev_fault_reset = False
        self._target_velocity = 0.0  # rad/s
        self._velocity = 0.0  # rad/s actual
        self._position = config.position  # rad
        self._nmt_operational = False
        self._hb_toggle = 0
        self._last_hb = 0.0
        self._last_tick = time.monotonic()
        self._following_error_window = 100.0  # rad (0x6065 scaled x10)
        self._objects: dict[tuple[int, int], bytes] = {}
        self._upload_transfer: dict | None = None
        self._download_transfer: dict | None = None
        self._seed_objects()
        self._subscribe()

    # -- object dictionary ---------------------------------------------------
    def _seed_objects(self) -> None:
        self._objects[(co.OD_STATUSWORD, 0)] = struct.pack(
            "<H", co.STATUSWORD_BY_STATE[self.state]
        )
        self._objects[(co.OD_MODES_DISPLAY, 0)] = bytes([self.mode])
        self._objects[(co.OD_ERROR_CODE, 0)] = struct.pack("<H", self.error_code)
        self._objects[(co.OD_ERROR_REGISTER, 0)] = b"\x00"
        # Visible strings are >4 bytes on purpose: reading them exercises the
        # segmented SDO path a real drive uses for 0x1008.
        self._objects[(co.OD_MANUFACTURER_DEVICE_NAME, 0)] = b"VALTORYN-VDR402"
        self._objects[(co.OD_VENDOR_CONFIG, 0)] = b"VALT-CFG-1"
        self._objects[(co.OD_SUPPORTED_DRIVE_MODES, 0)] = struct.pack(
            "<I", (1 << co.MODE_PROFILE_VELOCITY) | (1 << co.MODE_HOMING)
        )
        self._objects[(co.OD_IDENTITY_VENDOR, 1)] = struct.pack(
            "<I", self.cfg.vendor_id
        )
        self._objects[(co.OD_IDENTITY_PRODUCT, 1)] = struct.pack(
            "<I", self.cfg.product_code
        )
        self._objects[(co.OD_FOLLOWING_ERROR_WINDOW, 0)] = struct.pack(
            "<H", int(self._following_error_window)
        )

    def _refresh_statusword_object(self) -> None:
        self._objects[(co.OD_STATUSWORD, 0)] = struct.pack(
            "<H", self.statusword
        )
        self._objects[(co.OD_MODES_DISPLAY, 0)] = bytes([self.mode])
        self._objects[(co.OD_ERROR_CODE, 0)] = struct.pack(
            "<H", self.error_code & 0xFFFF
        )

    @property
    def statusword(self) -> int:
        sw = co.STATUSWORD_BY_STATE[self.state]
        if self._fault:
            sw |= 0x0008
        return sw

    # -- bus wiring ------------------------------------------------------------
    def _subscribe(self) -> None:
        self.bus.subscribe(co.NMT_COB_ID, self._on_frame)
        self.bus.subscribe(co.SDO_TX_BASE + self.node_id, self._on_frame)
        self.bus.subscribe(co.RPDO1_BASE + self.node_id, self._on_frame)

    def _on_frame(self, frame: CanFrame) -> None:
        cob = frame.arbitration_id
        if cob == co.NMT_COB_ID:
            self._on_nmt(frame)
        elif cob == co.SDO_TX_BASE + self.node_id:
            self._on_sdo(frame)
        elif cob == co.RPDO1_BASE + self.node_id:
            self._on_rpdo1(frame)

    # -- NMT -------------------------------------------------------------------
    def _on_nmt(self, frame: CanFrame) -> None:
        if len(frame.data) < 2:
            return
        cmd, target = frame.data[0], frame.data[1]
        if target not in (0x00, self.node_id):
            return
        if cmd == co.NMT_RESET_NODE or cmd == co.NMT_RESET_COMMUNICATION:
            self._reset()
        elif cmd == co.NMT_START:
            self._nmt_operational = True
            self._send_heartbeat(co.HB_OPERATIONAL)
        elif cmd == co.NMT_PRE_OPERATIONAL:
            self._nmt_operational = False
            self.state = CiA402State.SWITCH_ON_DISABLED
            self._target_velocity = 0.0
        elif cmd == co.NMT_STOP:
            self._nmt_operational = False
            self._target_velocity = 0.0

    def _reset(self) -> None:
        self.state = CiA402State.SWITCH_ON_DISABLED
        self._fault = False
        self.error_code = 0
        self.mode = co.MODE_NO_SWITCH
        self._target_velocity = 0.0
        self._velocity = 0.0
        self._controlword = 0
        self._prev_fault_reset = False
        self._nmt_operational = False
        self._upload_transfer = None
        self._download_transfer = None
        self._seed_objects()
        self._send_heartbeat(co.HB_BOOTUP)

    # -- SDO -------------------------------------------------------------------
    def _on_sdo(self, frame: CanFrame) -> None:
        d = frame.data
        if len(d) < 4:
            return
        cmd = d[0]
        ccs = cmd >> 5
        index = int.from_bytes(d[1:3], "little")
        subindex = d[3]
        if ccs == co.SDO_CCS_INITIATE_UPLOAD:
            self._sdo_upload(index, subindex)
        elif ccs == co.SDO_CCS_UPLOAD_SEGMENT:
            self._sdo_upload_segment((cmd >> 4) & 0x01, index, subindex)
        elif ccs == co.SDO_CCS_INITIATE_DOWNLOAD:
            if not (cmd & 0x02) and len(d) >= 8:  # segmented initiate
                self._sdo_download_initiate(
                    index, subindex, int.from_bytes(d[4:8], "little")
                )
            else:
                self._sdo_download(index, subindex, d[4:8], cmd)
        elif ccs == co.SDO_CCS_DOWNLOAD_SEGMENT:
            self._sdo_download_segment(d)

    def _object_value(self, index: int, subindex: int) -> bytes | None:
        """Current value of an object for an SDO upload, or None if absent."""
        key = (index, subindex)
        if index == co.OD_STATUSWORD and subindex == 0:
            data = struct.pack("<H", self.statusword)
        elif index == co.OD_MODES_DISPLAY and subindex == 0:
            data = bytes([self.mode])
        elif index == co.OD_MODES_OF_OPERATION and subindex == 0:
            data = bytes([self.mode])
        elif index == co.OD_CONTROLWORD and subindex == 0:
            data = struct.pack("<H", self._controlword)
        elif index == co.OD_ERROR_CODE and subindex == 0:
            data = struct.pack("<H", self.error_code & 0xFFFF)
        elif index == co.OD_POSITION_ACTUAL and subindex == 0:
            data = struct.pack(
                "<i", int(round(self._position / co.POS_UNIT_RAD))
            )
        elif index == co.OD_VELOCITY_ACTUAL and subindex == 0:
            data = struct.pack(
                "<i", int(round(self._velocity / co.VEL_UNIT_RAD))
            )
        elif key in self._objects:
            data = self._objects[key]
        else:
            return None
        return data

    def _sdo_upload(self, index: int, subindex: int) -> None:
        data = self._object_value(index, subindex)
        if data is None:
            self._sdo_abort(index, subindex, 0x06020000)  # object does not exist
            return
        if len(data) > 4:
            self._upload_transfer = {
                "index": index,
                "subindex": subindex,
                "data": data,
                "offset": 0,
                "toggle": 0,
            }
            self.bus.send(
                co.sdo_upload_initiate_segmented(
                    index, subindex, len(data), self.node_id
                )
            )
            return
        self.bus.send(co.sdo_upload_response(index, subindex, data, self.node_id))

    def _sdo_upload_segment(self, toggle: int, index: int, subindex: int) -> None:
        transfer = self._upload_transfer
        if transfer is None:
            self._sdo_abort(index, subindex, 0x06020000)
            return
        if toggle != transfer["toggle"]:
            self._sdo_abort(index, subindex, 0x05030000)  # toggle not alternated
            self._upload_transfer = None
            return
        data = transfer["data"]
        chunk = data[transfer["offset"] : transfer["offset"] + 7]
        transfer["offset"] += len(chunk)
        last = transfer["offset"] >= len(data)
        self.bus.send(
            co.sdo_upload_segment_response(chunk, toggle, last, self.node_id)
        )
        transfer["toggle"] ^= 1
        if last:
            self._upload_transfer = None

    def _sdo_download_initiate(self, index: int, subindex: int, size: int) -> None:
        self._download_transfer = {
            "index": index,
            "subindex": subindex,
            "size": size,
            "data": bytearray(),
            "toggle": 0,
        }
        self.bus.send(co.sdo_download_ack(index, subindex, self.node_id))

    def _sdo_download_segment(self, payload: bytes) -> None:
        cmd = payload[0]
        toggle = (cmd >> 4) & 0x01
        last = bool(cmd & 0x01)
        unused = (cmd >> 1) & 0x07
        transfer = self._download_transfer
        if transfer is None:
            return
        if toggle != transfer["toggle"]:
            self._sdo_abort(
                transfer["index"], transfer["subindex"], 0x05030000
            )
            self._download_transfer = None
            return
        transfer["data"] += payload[1 : 8 - unused]
        self.bus.send(co.sdo_download_segment_ack(toggle, self.node_id))
        transfer["toggle"] ^= 1
        if last:
            key = (transfer["index"], transfer["subindex"])
            self._objects[key] = bytes(transfer["data"])[: transfer["size"]]
            self._download_transfer = None

    def _sdo_download(self, index: int, subindex: int, raw: bytes, cmd: int) -> None:
        unused = (cmd >> 2) & 0x03
        nbytes = 4 - unused
        data = raw[:nbytes]
        value = int.from_bytes(data, "little")
        key = (index, subindex)

        if index == co.OD_CONTROLWORD and subindex == 0:
            self._apply_controlword(value & 0xFFFF)
            self._controlword = value & 0xFFFF
            self._send_sdo_ack(index, subindex)
            return
        if index == co.OD_MODES_OF_OPERATION and subindex == 0:
            if value not in (
                co.MODE_NO_SWITCH,
                co.MODE_PROFILE_POSITION,
                co.MODE_PROFILE_VELOCITY,
                co.MODE_HOMING,
            ):
                self._sdo_abort(index, subindex, 0x06040041)
                return
            self.mode = value & 0xFF
            self._refresh_statusword_object()
            self._send_sdo_ack(index, subindex)
            return
        if index == co.OD_FOLLOWING_ERROR_WINDOW and subindex == 0:
            self._following_error_window = float(value)
            self._objects[key] = struct.pack("<H", value & 0xFFFF)
            self._send_sdo_ack(index, subindex)
            return
        self._sdo_abort(index, subindex, 0x06020000)

    def _send_sdo_ack(self, index: int, subindex: int) -> None:
        self.bus.send(co.sdo_download_ack(index, subindex, self.node_id))

    def _sdo_abort(self, index: int, subindex: int, abort_code: int) -> None:
        payload = (
            bytes([0x80])
            + index.to_bytes(2, "little")
            + bytes([subindex])
            + abort_code.to_bytes(4, "little")
        )
        self.bus.send(CanFrame(co.SDO_RX_BASE + self.node_id, payload))

    # -- RPDO1 / controlword ---------------------------------------------------
    def _on_rpdo1(self, frame: CanFrame) -> None:
        try:
            cw, vel_mrad = co.decode_rpdo1(frame.data)
        except ValueError:
            return
        self._apply_controlword(cw)
        self._controlword = cw
        self._target_velocity = vel_mrad * co.VEL_UNIT_RAD

    def _apply_controlword(self, cw: int) -> None:
        fault_reset = bool(cw & 0x0080) and not self._prev_fault_reset
        self._prev_fault_reset = bool(cw & 0x0080)
        if self._fault:
            if fault_reset:
                self._fault = False
                self.error_code = 0
                self.state = CiA402State.SWITCH_ON_DISABLED
            return
        # Permissive CiA 402 transition table: the canonical sequence is
        # shutdown -> switch on -> enable operation, but intermediate
        # states are accepted so bench bring-up is forgiving. The motion
        # plant only runs in OPERATION_ENABLED regardless.
        if cw == co.CW_DISABLE_VOLTAGE:
            self.state = CiA402State.SWITCH_ON_DISABLED
            self._target_velocity = 0.0
        elif cw == co.CW_SHUTDOWN:
            self.state = CiA402State.READY_TO_SWITCH_ON
            self._target_velocity = 0.0
        elif cw == co.CW_SWITCH_ON:
            self.state = CiA402State.SWITCHED_ON
        elif cw == co.CW_ENABLE_OPERATION:
            self.state = CiA402State.OPERATION_ENABLED
        elif cw == co.CW_QUICK_STOP:
            self.state = CiA402State.QUICK_STOP_ACTIVE
            self._target_velocity = 0.0

    def set_target_velocity(self, rad_s: float) -> None:
        """Set a finite target joint velocity in rad/s, clamped to limits."""
        velocity = float(rad_s)
        if not math.isfinite(velocity):
            raise ValueError("target velocity must be finite")
        vmax = self.cfg.max_velocity
        self._target_velocity = max(-vmax, min(vmax, velocity))

    # -- fault injection ---------------------------------------------------------
    def inject_fault(self, error_code: int = 0x7500) -> None:
        """Force the drive into FAULT and emit an EMCY frame."""
        self._fault = True
        self.error_code = error_code
        self.state = CiA402State.FAULT
        self._target_velocity = 0.0
        self._refresh_statusword_object()
        emcy = struct.pack("<HHBB", error_code & 0xFFFF, 0x00, self.node_id, 0)
        self.bus.send(CanFrame(co.EMCY_BASE + self.node_id, emcy))

    # -- cyclic update -----------------------------------------------------------
    def tick(self, dt: float | None = None) -> None:
        """Advance the motion plant and emit PDOs/heartbeat.

        ``dt`` defaults to wall-clock delta; pass an explicit value for
        deterministic tests.
        """
        now = time.monotonic()
        if dt is None:
            dt = now - self._last_tick
        self._last_tick = now
        dt = max(0.0, min(dt, 0.5))

        enabled = self.state == CiA402State.OPERATION_ENABLED and not self._fault
        commanded = self._target_velocity if enabled else 0.0
        # first-order lag toward commanded velocity, then hard limit
        alpha = 1.0 - math.exp(-dt / max(self.cfg.velocity_tau, 1e-6))
        self._velocity += (commanded - self._velocity) * alpha
        # hard velocity limit
        vmax = self.cfg.max_velocity
        if abs(self._velocity) > vmax:
            self._velocity = math.copysign(vmax, self._velocity)
        self._position += self._velocity * dt
        self._refresh_statusword_object()

        self._send_tpdo1()
        self._send_tpdo2()
        if now - self._last_hb >= self.cfg.heartbeat_period:
            self._last_hb = now
            self._send_heartbeat(
                co.HB_OPERATIONAL if self._nmt_operational else co.HB_PRE_OPERATIONAL
            )

    # -- PDO / heartbeat emission -------------------------------------------------
    def _quantize_pos(self, pos: float) -> float:
        res = self.cfg.encoder_resolution
        if res <= 0:
            return pos
        return round(pos / res) * res

    def _send_tpdo1(self) -> None:
        pos_mrad = int(round(self._quantize_pos(self._position) / co.POS_UNIT_RAD))
        vel = self._velocity
        if self.cfg.velocity_noise:
            import random

            vel += random.gauss(0.0, self.cfg.velocity_noise)
        vel_mrad = int(round(vel / co.VEL_UNIT_RAD))
        self.bus.send(
            CanFrame(co.TPDO1_BASE + self.node_id, co.encode_tpdo1(pos_mrad, vel_mrad))
        )

    def _send_tpdo2(self) -> None:
        self.bus.send(
            CanFrame(
                co.TPDO2_BASE + self.node_id,
                co.encode_tpdo2(self.statusword, self.error_code, self.mode),
            )
        )

    def _send_heartbeat(self, state: int) -> None:
        self.bus.send(
            CanFrame(
                co.HEARTBEAT_BASE + self.node_id,
                co.encode_heartbeat(state, self._hb_toggle),
            )
        )
        self._hb_toggle = (self._hb_toggle + 1) & 0x0F

    # -- read API for the daemon ---------------------------------------------------
    def snapshot(self) -> dict:
        """JSON-friendly state for the daemon's control endpoint."""
        return {
            "node_id": self.node_id,
            "name": self.cfg.name,
            "position": self._quantize_pos(self._position),
            "velocity": self._velocity,
            "target_velocity": self._target_velocity,
            "state": self.state.value,
            "statusword": self.statusword,
            "error_code": self.error_code,
            "mode": self.mode,
            "fault": self._fault,
        }
