"""Per-drive EDS configuration for the drive daemon.

The CiA 402 device profile fixes the object dictionary but *not* the PDO
mapping, scaling, heartbeat period or node-guarding timeouts: those come
from each drive's EDS. This module holds them as configuration so a bench
bring-up can match the drive in front of it instead of assuming the
Valtoryn default layout.

Defaults reproduce the canonical Valtoryn layout documented in
:mod:`valtoryn_drive.canopen`, so an unconfigured daemon behaves exactly as
before. Everything here is mapping/scale data, never a protocol change.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterable, Mapping

from . import canopen as co


@dataclass(frozen=True)
class PdoEntry:
    """One mapped object inside a PDO, in wire order."""

    name: str
    index: int
    subindex: int = 0
    length: int = 4
    signed: bool = False
    scale: float = 1.0  # physical value = raw integer * scale

    def __post_init__(self) -> None:
        if self.length not in (1, 2, 4):
            raise ValueError(f"PDO entry '{self.name}': length must be 1, 2 or 4")

    def encode(self, value: float) -> bytes:
        raw = int(round(float(value) / self.scale)) if self.scale else int(value)
        return raw.to_bytes(self.length, "little", signed=self.signed)

    def decode(self, data: bytes) -> float:
        if len(data) < self.length:
            raise ValueError(f"PDO entry '{self.name}': short payload")
        raw = int.from_bytes(data[: self.length], "little", signed=self.signed)
        return raw * self.scale


# Canonical Valtoryn layouts (see canopen module docstring).
DEFAULT_RPDO1: tuple[PdoEntry, ...] = (
    PdoEntry("controlword", co.OD_CONTROLWORD, 0, 2, signed=False),
    PdoEntry("target_velocity", 0x60FF, 0, 4, signed=True, scale=co.VEL_UNIT_RAD),
)
DEFAULT_TPDO1: tuple[PdoEntry, ...] = (
    PdoEntry("position", co.OD_POSITION_ACTUAL, 0, 4, signed=True, scale=co.POS_UNIT_RAD),
    PdoEntry("velocity", co.OD_VELOCITY_ACTUAL, 0, 4, signed=True, scale=co.VEL_UNIT_RAD),
)
DEFAULT_TPDO2: tuple[PdoEntry, ...] = (
    PdoEntry("statusword", co.OD_STATUSWORD, 0, 2, signed=False),
    PdoEntry("error_code", co.OD_ERROR_CODE, 0, 2, signed=False),
    PdoEntry("mode", co.OD_MODES_DISPLAY, 0, 1, signed=False),
)


def _entries(raw: Any, default: tuple[PdoEntry, ...]) -> tuple[PdoEntry, ...]:
    if raw is None:
        return default
    if not isinstance(raw, Iterable):
        raise ValueError("PDO mapping must be a list of entries")
    out = []
    for item in raw:
        if isinstance(item, PdoEntry):
            out.append(item)
            continue
        if not isinstance(item, Mapping):
            raise ValueError(f"PDO entry must be a mapping or PdoEntry, got {item!r}")
        out.append(
            PdoEntry(
                name=str(item["name"]),
                index=int(item["index"]),
                subindex=int(item.get("subindex", 0)),
                length=int(item.get("length", 4)),
                signed=bool(item.get("signed", False)),
                scale=float(item.get("scale", 1.0)),
            )
        )
    return tuple(out)


def pdo_size(entries: Iterable[PdoEntry]) -> int:
    """Payload length (bytes) the mapping needs, padded to a CAN frame."""
    total = sum(e.length for e in entries)
    if total > 8:
        raise ValueError(f"PDO mapping is {total} bytes; classic CAN allows 8")
    return max(total, 1)


def encode_pdo(entries: Iterable[PdoEntry], values: Mapping[str, float]) -> bytes:
    """Encode signal values into one PDO payload (zero-filled to 8 bytes)."""
    payload = b"".join(e.encode(float(values[e.name])) for e in entries)
    return payload.ljust(8, b"\x00")


def decode_pdo(entries: Iterable[PdoEntry], data: bytes) -> dict[str, float]:
    """Decode a received PDO payload into signal values."""
    out: dict[str, float] = {}
    offset = 0
    for entry in entries:
        out[entry.name] = entry.decode(data[offset:])
        offset += entry.length
    return out


@dataclass(frozen=True)
class DriveEds:
    """Everything per-drive that is not fixed by CiA 402 itself."""

    node_id: int
    name: str = "drive"
    model: str = "unconfigured"
    rpdo1_cob_id: int = 0
    tpdo1_cob_id: int = 0
    tpdo2_cob_id: int = 0
    heartbeat_cob_id: int = 0
    rpdo1: tuple[PdoEntry, ...] = DEFAULT_RPDO1
    tpdo1: tuple[PdoEntry, ...] = DEFAULT_TPDO1
    tpdo2: tuple[PdoEntry, ...] = DEFAULT_TPDO2
    heartbeat_period: float = 0.1  # expected producer period, s
    heartbeat_timeout: float = 0.3  # node-guarding deadline, s
    sdo_timeout: float = 0.2  # SDO round-trip deadline, s
    max_velocity: float = 10.0  # rad/s

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "rpdo1_cob_id", self.rpdo1_cob_id or co.RPDO1_BASE + self.node_id
        )
        object.__setattr__(
            self, "tpdo1_cob_id", self.tpdo1_cob_id or co.TPDO1_BASE + self.node_id
        )
        object.__setattr__(
            self, "tpdo2_cob_id", self.tpdo2_cob_id or co.TPDO2_BASE + self.node_id
        )
        object.__setattr__(
            self,
            "heartbeat_cob_id",
            self.heartbeat_cob_id or co.HEARTBEAT_BASE + self.node_id,
        )
        if self.heartbeat_timeout <= 0:
            raise ValueError(f"drive {self.name}: heartbeat_timeout must be > 0")
        # Fail at configuration time, not mid-bench, on an unmappable layout.
        pdo_size(self.rpdo1)
        pdo_size(self.tpdo1)
        pdo_size(self.tpdo2)

    @property
    def rpdo1_length(self) -> int:
        return pdo_size(self.rpdo1)

    @property
    def tpdo1_length(self) -> int:
        return pdo_size(self.tpdo1)

    @property
    def tpdo2_length(self) -> int:
        return pdo_size(self.tpdo2)

    def encode_rpdo1(self, controlword: int, target_velocity: float) -> bytes:
        return encode_pdo(
            self.rpdo1,
            {"controlword": controlword, "target_velocity": target_velocity},
        )

    def decode_tpdo1(self, data: bytes) -> dict[str, float]:
        return decode_pdo(self.tpdo1, data)

    def decode_tpdo2(self, data: bytes) -> dict[str, float]:
        return decode_pdo(self.tpdo2, data)

    def with_velocity_limit(self, max_velocity: float) -> "DriveEds":
        return replace(self, max_velocity=max_velocity)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "DriveEds":
        return cls(
            node_id=int(raw["node_id"]),
            name=str(raw.get("name", f"node{raw['node_id']}")),
            model=str(raw.get("model", "unconfigured")),
            rpdo1_cob_id=int(raw.get("rpdo1_cob_id", 0) or 0),
            tpdo1_cob_id=int(raw.get("tpdo1_cob_id", 0) or 0),
            tpdo2_cob_id=int(raw.get("tpdo2_cob_id", 0) or 0),
            heartbeat_cob_id=int(raw.get("heartbeat_cob_id", 0) or 0),
            rpdo1=_entries(raw.get("rpdo1"), DEFAULT_RPDO1),
            tpdo1=_entries(raw.get("tpdo1"), DEFAULT_TPDO1),
            tpdo2=_entries(raw.get("tpdo2"), DEFAULT_TPDO2),
            heartbeat_period=float(raw.get("heartbeat_period", 0.1)),
            heartbeat_timeout=float(raw.get("heartbeat_timeout", 0.3)),
            sdo_timeout=float(raw.get("sdo_timeout", 0.2)),
            max_velocity=float(raw.get("max_velocity", 10.0)),
        )

    def to_dict(self) -> dict[str, Any]:
        def _dump(entries: tuple[PdoEntry, ...]) -> list[dict[str, Any]]:
            return [
                {
                    "name": e.name,
                    "index": e.index,
                    "subindex": e.subindex,
                    "length": e.length,
                    "signed": e.signed,
                    "scale": e.scale,
                }
                for e in entries
            ]

        return {
            "node_id": self.node_id,
            "name": self.name,
            "model": self.model,
            "rpdo1_cob_id": self.rpdo1_cob_id,
            "tpdo1_cob_id": self.tpdo1_cob_id,
            "tpdo2_cob_id": self.tpdo2_cob_id,
            "heartbeat_cob_id": self.heartbeat_cob_id,
            "rpdo1": _dump(self.rpdo1),
            "tpdo1": _dump(self.tpdo1),
            "tpdo2": _dump(self.tpdo2),
            "heartbeat_period": self.heartbeat_period,
            "heartbeat_timeout": self.heartbeat_timeout,
            "sdo_timeout": self.sdo_timeout,
            "max_velocity": self.max_velocity,
        }


def load_eds_file(path: Path | str) -> list[DriveEds]:
    """Load ``drives:`` from a per-drive EDS mapping file (YAML)."""
    import yaml

    doc = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    drives = doc.get("drives") if isinstance(doc, Mapping) else None
    if not drives:
        raise ValueError(f"{path}: expected a top-level 'drives' list")
    return [DriveEds.from_dict(d) for d in drives]
