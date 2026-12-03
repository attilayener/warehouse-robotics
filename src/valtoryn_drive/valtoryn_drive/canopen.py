"""CiA 402 / CANopen protocol codec for the Valtoryn drive daemon.

Implements the subset of CANopen/CiA 402 needed for velocity-mode wheel
drives: COB-ID layout, expedited SDO, NMT, heartbeat, RPDO/TPDO framing,
statusword decoding, and CiA 402 state-machine helpers.

Protocol notes
--------------
- Classic CAN (11-bit identifiers), CiA 402 device profile for drives.
- RPDO1 (master -> drive, cob-id 0x200 + node): Valtoryn layout
  ``[controlword u16le][target_velocity i32le][reserved u16le]`` where
  velocity is in milliradians per second (0.001 rad/s). Per-drive EDS
  configuration maps this onto object 0x60FF; the scaling factor is a
  drive parameter, not a protocol constant.
- TPDO1 (drive -> master, cob-id 0x180 + node): ``[position i32le]
  [velocity i32le]`` in milliradians and milliradians/second.
- TPDO2 (drive -> master, cob-id 0x280 + node): ``[statusword u16le]
  [error_code u16le][mode u8][reserved u8][reserved u16le]``.
- Heartbeat producer cob-id 0x700 + node; consumer expects bootup (0x00),
  pre-operational (0x7F), operational (0x05), stopped (0x04).
- SDO supports expedited transfers (1-4 byte objects) and segmented
  transfers (initiate + segment frames, CiA 301 §7.2.4) in both
  directions, so objects larger than 4 bytes (device name, identity,
  vendor blobs) can be read and written.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass
from enum import Enum

# --- COB-IDs -----------------------------------------------------------------

NMT_COB_ID = 0x000
SYNC_COB_ID = 0x080
TIME_COB_ID = 0x100
EMCY_BASE = 0x080  # EMCY = EMCY_BASE + node_id
HEARTBEAT_BASE = 0x700
SDO_TX_BASE = 0x600  # master -> slave
SDO_RX_BASE = 0x580  # slave -> master
RPDO1_BASE = 0x200
TPDO1_BASE = 0x180
TPDO2_BASE = 0x280

NMT_START = 0x01
NMT_STOP = 0x02
NMT_PRE_OPERATIONAL = 0x80
NMT_RESET_NODE = 0x81
NMT_RESET_COMMUNICATION = 0x82

HB_BOOTUP = 0x00
HB_STOPPED = 0x04
HB_OPERATIONAL = 0x05
HB_PRE_OPERATIONAL = 0x7F

# --- CiA 402 object dictionary ----------------------------------------------

OD_CONTROLWORD = 0x6040
OD_STATUSWORD = 0x6041
OD_MODES_OF_OPERATION = 0x6060
OD_MODES_DISPLAY = 0x6061
OD_POSITION_ACTUAL = 0x6064
OD_VELOCITY_ACTUAL = 0x606C
OD_FOLLOWING_ERROR_WINDOW = 0x6065
OD_ERROR_CODE = 0x603F
OD_ERROR_REGISTER = 0x100B
OD_NODE_GUARD_TIME = 0x100C
OD_MANUFACTURER_DEVICE_NAME = 0x1008
OD_VENDOR_CONFIG = 0x2100  # writable octet string, segmented-transfer probe
OD_SUPPORTED_DRIVE_MODES = 0x6502
OD_IDENTITY_VENDOR = 0x1018
OD_IDENTITY_PRODUCT = 0x101A

MODE_NO_SWITCH = 0x00
MODE_PROFILE_POSITION = 0x01
MODE_PROFILE_VELOCITY = 0x03
MODE_PROFILE_TORQUE = 0x04
MODE_HOMING = 0x06

# Controlword transition commands (CiA 402-1)
CW_DISABLE_VOLTAGE = 0x0000
CW_SHUTDOWN = 0x0006
CW_SWITCH_ON = 0x0007
CW_ENABLE_OPERATION = 0x000F
CW_QUICK_STOP = 0x0002
CW_FAULT_RESET = 0x0080  # bit 7, edge-triggered

# Wire units: milliradians and milliradians/second.
VEL_UNIT_RAD = 0.001
POS_UNIT_RAD = 0.001


class CiA402State(Enum):
    """CiA 402 device states decoded from the statusword."""

    NOT_READY_TO_SWITCH_ON = "not_ready_to_switch_on"
    SWITCH_ON_DISABLED = "switch_on_disabled"
    READY_TO_SWITCH_ON = "ready_to_switch_on"
    SWITCHED_ON = "switched_on"
    OPERATION_ENABLED = "operation_enabled"
    QUICK_STOP_ACTIVE = "quick_stop_active"
    FAULT = "fault"


# Canonical statusword values per state (CiA 402-1 table).
STATUSWORD_BY_STATE = {
    CiA402State.NOT_READY_TO_SWITCH_ON: 0x0000,
    CiA402State.SWITCH_ON_DISABLED: 0x0040,
    CiA402State.READY_TO_SWITCH_ON: 0x0021,
    CiA402State.SWITCHED_ON: 0x0023,
    CiA402State.OPERATION_ENABLED: 0x0027,
    CiA402State.QUICK_STOP_ACTIVE: 0x0007,
    CiA402State.FAULT: 0x0008,
}


def decode_statusword(statusword: int) -> CiA402State:
    """Decode a CiA 402 statusword into the device state.

    Uses bits 0-3 and 5-6 of the statusword; warning (bit7), manufacturer
    (bits 8-11), remote (bit12), target-reached (bit13) and internal-limit
    (bit14) bits do not change the device state.
    """
    sw = statusword & 0x007F
    if sw & 0x0008:  # fault
        return CiA402State.FAULT
    if sw & 0x0040:  # switch on disabled
        return CiA402State.SWITCH_ON_DISABLED
    ready = bool(sw & 0x0001)
    switched = bool(sw & 0x0002)
    enabled = bool(sw & 0x0004)
    quickstop_active = not bool(sw & 0x0020)
    if not ready:
        return CiA402State.NOT_READY_TO_SWITCH_ON
    if ready and switched and quickstop_active:
        return CiA402State.QUICK_STOP_ACTIVE
    if ready and switched and enabled:
        return CiA402State.OPERATION_ENABLED
    if ready and switched:
        return CiA402State.SWITCHED_ON
    if ready and not switched and not quickstop_active:
        return CiA402State.READY_TO_SWITCH_ON
    return CiA402State.NOT_READY_TO_SWITCH_ON


@dataclass(frozen=True)
class CanFrame:
    """A classic-CAN frame (max 8 data bytes, 11-bit identifier)."""

    arbitration_id: int
    data: bytes
    timestamp: float = 0.0
    extended_id: bool = False

    def __post_init__(self) -> None:
        if len(self.data) > 8:
            raise ValueError("classic CAN frames carry at most 8 data bytes")
        if not (0 <= self.arbitration_id <= 0x7FF):
            raise ValueError("11-bit arbitration id out of range")


# SDO command specifiers (CiA 301 §7.2.4). Bits 7-5 of the first data byte
# carry the client (ccs) / server (scs) command specifier.
SDO_CCS_DOWNLOAD_SEGMENT = 0
SDO_CCS_INITIATE_DOWNLOAD = 1
SDO_CCS_INITIATE_UPLOAD = 2
SDO_CCS_UPLOAD_SEGMENT = 3
SDO_CS_ABORT = 4

# Server-side command specifiers (bits 7-5 of a response's first byte).
SDO_SCS_UPLOAD_SEGMENT = 0
SDO_SCS_DOWNLOAD_SEGMENT = 1
SDO_SCS_INITIATE_UPLOAD = 2
SDO_SCS_INITIATE_DOWNLOAD = 3


def _expedited_command(ccs: int, nbytes: int) -> int:
    """First data byte for an expedited transfer of ``nbytes`` (1-4).

    CiA 301: ``c`` (expedited) = bit1, ``s`` (size indicated) = bit0, and
    bits 3-2 carry ``n`` = number of *unused* bytes in the 4-byte data
    field (n = 4 - nbytes). Real drives reject a mismatched n.
    """
    if not 1 <= nbytes <= 4:
        raise ValueError("expedited SDO transfers 1-4 bytes")
    return (ccs << 5) | 0x03 | ((4 - nbytes) << 2)


def sdo_download_for(index: int, subindex: int, data: bytes, node_id: int) -> CanFrame:
    """Expedited SDO download addressed to ``node_id``."""
    if len(data) > 4:
        raise ValueError("expedited SDO supports at most 4 data bytes")
    cmd = _expedited_command(SDO_CCS_INITIATE_DOWNLOAD, max(len(data), 1))
    payload = (
        bytes([cmd])
        + index.to_bytes(2, "little")
        + bytes([subindex])
        + data.ljust(4, b"\x00")
    )
    return CanFrame(SDO_TX_BASE + node_id, payload)


def sdo_upload_request(index: int, subindex: int, node_id: int) -> CanFrame:
    """SDO upload (read) initiate request addressed to ``node_id``.

    The server answers expedited (<= 4 bytes) or with a segmented-transfer
    initiate response for larger objects.
    """
    payload = (
        bytes([SDO_CCS_INITIATE_UPLOAD << 5])
        + index.to_bytes(2, "little")
        + bytes([subindex])
        + b"\x00\x00\x00\x00"
    )
    return CanFrame(SDO_TX_BASE + node_id, payload)


def sdo_download_initiate(index: int, subindex: int, size: int, node_id: int) -> CanFrame:
    """Initiate a segmented SDO download of ``size`` bytes."""
    if size <= 4:
        raise ValueError("segmented SDO is for objects larger than 4 bytes")
    cmd = (SDO_CCS_INITIATE_DOWNLOAD << 5) | 0x01  # c=0 (segmented), s=1
    payload = (
        bytes([cmd])
        + index.to_bytes(2, "little")
        + bytes([subindex])
        + size.to_bytes(4, "little")
    )
    return CanFrame(SDO_TX_BASE + node_id, payload)


def sdo_download_segment(data: bytes, toggle: int, last: bool, node_id: int) -> CanFrame:
    """One segmented download segment (1-7 data bytes) addressed to ``node_id``."""
    if not 1 <= len(data) <= 7:
        raise ValueError("an SDO segment carries 1-7 bytes")
    cmd = (SDO_CCS_DOWNLOAD_SEGMENT << 5) | ((toggle & 0x01) << 4)
    cmd |= (0x01 if last else 0x00)
    cmd |= (7 - len(data)) << 1
    return CanFrame(SDO_TX_BASE + node_id, bytes([cmd]) + data.ljust(7, b"\x00"))


def sdo_upload_segment_request(toggle: int, node_id: int) -> CanFrame:
    """Request the next segmented upload segment (toggle 0/1)."""
    cmd = (SDO_CCS_UPLOAD_SEGMENT << 5) | ((toggle & 0x01) << 4)
    return CanFrame(
        SDO_TX_BASE + node_id, bytes([cmd]) + b"\x00" * 7
    )


def sdo_download_ack(index: int, subindex: int, node_id: int) -> CanFrame:
    """Server response acknowledging an initiate download."""
    payload = (
        bytes([SDO_SCS_INITIATE_DOWNLOAD << 5])
        + index.to_bytes(2, "little")
        + bytes([subindex])
        + b"\x00\x00\x00\x00"
    )
    return CanFrame(SDO_RX_BASE + node_id, payload)


def sdo_upload_response(
    index: int, subindex: int, data: bytes, node_id: int
) -> CanFrame:
    """Server expedited upload response carrying up to 4 data bytes."""
    if len(data) > 4:
        raise ValueError("expedited SDO carries at most 4 data bytes")
    cmd = _expedited_command(SDO_SCS_INITIATE_UPLOAD, max(len(data), 1))
    payload = (
        bytes([cmd])
        + index.to_bytes(2, "little")
        + bytes([subindex])
        + data.ljust(4, b"\x00")
    )
    return CanFrame(SDO_RX_BASE + node_id, payload)


def sdo_upload_initiate_segmented(
    index: int, subindex: int, size: int, node_id: int
) -> CanFrame:
    """Server response starting a segmented upload of ``size`` bytes."""
    payload = (
        bytes([(SDO_SCS_INITIATE_UPLOAD << 5) | 0x01])
        + index.to_bytes(2, "little")
        + bytes([subindex])
        + size.to_bytes(4, "little")
    )
    return CanFrame(SDO_RX_BASE + node_id, payload)


def sdo_upload_segment_response(
    data: bytes, toggle: int, last: bool, node_id: int
) -> CanFrame:
    """Server upload segment response carrying up to 7 data bytes."""
    if not 1 <= len(data) <= 7:
        raise ValueError("an SDO segment carries 1-7 bytes")
    cmd = (SDO_SCS_UPLOAD_SEGMENT << 5) | ((toggle & 0x01) << 4)
    cmd |= 0x01 if last else 0x00
    cmd |= (7 - len(data)) << 1
    return CanFrame(SDO_RX_BASE + node_id, bytes([cmd]) + data.ljust(7, b"\x00"))


def sdo_download_segment_ack(toggle: int, node_id: int) -> CanFrame:
    """Server acknowledgement of one download segment."""
    cmd = (SDO_SCS_DOWNLOAD_SEGMENT << 5) | ((toggle & 0x01) << 4)
    return CanFrame(SDO_RX_BASE + node_id, bytes([cmd]) + b"\x00" * 7)


@dataclass(frozen=True)
class SdoResponse:
    """A parsed SDO server response (or an abort)."""

    index: int
    subindex: int
    data: bytes = b""
    abort_code: int | None = None
    segmented: bool = False
    total_size: int | None = None
    segment: bool = False
    toggle: int = 0
    last: bool = False

    @property
    def aborted(self) -> bool:
        return self.abort_code is not None


def parse_sdo_frame(frame: CanFrame) -> SdoResponse | None:
    """Parse any SDO server->client frame (initiate, segment or abort)."""
    if not (SDO_RX_BASE <= frame.arbitration_id <= SDO_RX_BASE + 0x7F):
        return None
    d = frame.data
    if len(d) < 4:
        return None
    cmd = d[0]
    scs = cmd >> 5
    index = int.from_bytes(d[1:3], "little")
    subindex = d[3]
    if scs == SDO_CS_ABORT:
        return SdoResponse(
            index, subindex, abort_code=int.from_bytes(d[4:8], "little")
        )
    if scs == SDO_SCS_INITIATE_UPLOAD:
        expedited = bool(cmd & 0x02)
        size_indicated = bool(cmd & 0x01)
        if expedited:
            nbytes = 4 - ((cmd >> 2) & 0x03) if size_indicated else 4
            return SdoResponse(index, subindex, data=d[4 : 4 + nbytes])
        total = int.from_bytes(d[4:8], "little") if size_indicated else None
        return SdoResponse(index, subindex, segmented=True, total_size=total)
    if scs == SDO_SCS_INITIATE_DOWNLOAD:
        return SdoResponse(index, subindex)
    if scs == SDO_SCS_UPLOAD_SEGMENT:
        toggle = (cmd >> 4) & 0x01
        last = bool(cmd & 0x01)
        unused = (cmd >> 1) & 0x07
        data = d[1 : 8 - min(unused, 7)]
        return SdoResponse(
            index, subindex, data=data, segment=True, toggle=toggle, last=last
        )
    if scs == SDO_SCS_DOWNLOAD_SEGMENT:
        return SdoResponse(index, subindex, toggle=(cmd >> 4) & 0x01)
    return None


def parse_sdo_response(frame: CanFrame) -> tuple[int, int, bytes] | None:
    """Parse an expedited SDO upload response.

    Returns ``(index, subindex, data)`` for expedited responses and aborts
    (empty data on abort). Returns None for non-SDO and segmented frames;
    use :func:`parse_sdo_frame` for segmented transfers.
    """
    parsed = parse_sdo_frame(frame)
    if parsed is None or parsed.segmented or parsed.segment:
        return None
    return parsed.index, parsed.subindex, parsed.data


def encode_rpdo1(controlword: int, target_velocity_mrad_s: int) -> bytes:
    """Encode an RPDO1 frame: controlword u16 + velocity i32 + reserved."""
    return struct.pack("<HiH", controlword & 0xFFFF, target_velocity_mrad_s, 0)


def decode_rpdo1(data: bytes) -> tuple[int, int]:
    """Decode an RPDO1 frame -> (controlword, target_velocity_mrad_s)."""
    if len(data) < 8:
        raise ValueError("RPDO1 frame too short")
    cw, vel, _ = struct.unpack("<HiH", data[:8])
    return cw, vel


def encode_tpdo1(position_mrad: int, velocity_mrad_s: int) -> bytes:
    return struct.pack("<ii", position_mrad, velocity_mrad_s)


def decode_tpdo1(data: bytes) -> tuple[int, int]:
    if len(data) < 8:
        raise ValueError("TPDO1 frame too short")
    return struct.unpack("<ii", data[:8])


def encode_tpdo2(statusword: int, error_code: int, mode: int) -> bytes:
    return struct.pack("<HHBBH", statusword & 0xFFFF, error_code & 0xFFFF,
                       mode & 0xFF, 0, 0)


def decode_tpdo2(data: bytes) -> tuple[int, int, int]:
    if len(data) < 8:
        raise ValueError("TPDO2 frame too short")
    sw, ec, mode, _, _ = struct.unpack("<HHBBH", data[:8])
    return sw, ec, mode


def encode_heartbeat(state: int, toggle: int) -> bytes:
    return bytes([state & 0xFF, toggle & 0x0F])


def decode_heartbeat(data: bytes) -> tuple[int, int] | None:
    if len(data) < 1:
        return None
    toggle = data[1] & 0x0F if len(data) > 1 else 0
    return data[0], toggle
