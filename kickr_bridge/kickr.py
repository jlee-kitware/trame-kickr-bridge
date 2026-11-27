"""Wahoo trainer control characteristic and Cycling Power measurement parsing."""

from __future__ import annotations

import struct
import time
import uuid
from dataclasses import dataclass, field

from .dircon import short_uuid

CYCLING_POWER = short_uuid(0x1818)
CP_MEASUREMENT = short_uuid(0x2A63)
FTMS = short_uuid(0x1826)
FTMS_CONTROL_POINT = short_uuid(0x2AD9)
WAHOO_CONTROL = uuid.UUID("a026e005-0a7d-4ab3-97fa-f1500f9feb8b")

OP_UNLOCK = 0x20
OP_ERG = 0x42
OP_SIM = 0x43
OP_SIM_CRR = 0x44
OP_SIM_WIND_RESISTANCE = 0x45
OP_SIM_GRADE = 0x46
OP_WHEEL_CIRCUMFERENCE = 0x48


def _u16(op: int, value: float) -> bytes:
    return struct.pack("<BH", op, max(0, min(0xFFFF, round(value))))


def unlock() -> bytes:
    return bytes([OP_UNLOCK, 0xEE, 0xFC])


def erg(watts: float) -> bytes:
    return _u16(OP_ERG, watts)


def sim_mode(mass_kg: float, crr: float, cw: float) -> bytes:
    return struct.pack("<BHHH", OP_SIM, *(max(0, min(0xFFFF, round(v))) for v in (mass_kg * 100, crr * 1000, cw * 1000)))


def sim_crr(crr: float) -> bytes:
    return _u16(OP_SIM_CRR, crr * 1000)


def sim_wind_resistance(cw: float) -> bytes:
    return _u16(OP_SIM_WIND_RESISTANCE, cw * 1000)


def sim_grade(slope: float) -> bytes:
    return _u16(OP_SIM_GRADE, (max(-1.0, min(1.0, slope)) + 1.0) * 0xFFFF / 2.0)


def wheel_circumference(mm: float) -> bytes:
    return _u16(OP_WHEEL_CIRCUMFERENCE, mm * 10)


@dataclass
class _RevCounter:
    scale: float
    last: tuple[int, int] | None = None
    rate: float = 0.0
    updated: float = field(default_factory=time.monotonic)

    def update(self, revs: int, event_time: int, modulus: int, now: float) -> None:
        if self.last is not None:
            d_revs = (revs - self.last[0]) % modulus
            d_time = (event_time - self.last[1]) % 0x10000
            if d_time:
                self.rate = d_revs / (d_time / self.scale)
                self.updated = now
            elif now - self.updated > 2.0:
                self.rate = 0.0
        self.last = (revs, event_time)


@dataclass
class PowerMeter:
    """Turns Cycling Power measurements into power, cadence and speed."""

    wheel_mm: float = 2096.0
    power: int = 0
    _crank: _RevCounter = field(default_factory=lambda: _RevCounter(1024.0))
    _wheel: _RevCounter = field(default_factory=lambda: _RevCounter(2048.0))

    @property
    def cadence(self) -> float:
        return self._crank.rate * 60.0

    @property
    def speed_kmh(self) -> float:
        return self._wheel.rate * self.wheel_mm / 1000.0 * 3.6

    def update(self, data: bytes, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        flags, self.power = struct.unpack_from("<Hh", data)
        pos = 4
        if flags & 0x01:
            pos += 1
        if flags & 0x04:
            pos += 2
        if flags & 0x10:
            revs, t = struct.unpack_from("<IH", data, pos)
            self._wheel.update(revs, t, 1 << 32, now)
            pos += 6
        if flags & 0x20:
            revs, t = struct.unpack_from("<HH", data, pos)
            self._crank.update(revs, t, 1 << 16, now)
