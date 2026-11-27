"""Mapping a virtual gear onto trainer sim parameters.

With the physical ratio fixed by the cog, road speed is k times the speed the trainer
measures, k = virtual ratio / physical ratio. Power on the road is

    P(v) = m g (s + crr) v + cw v^3

so asking the trainer for slope s' = k (s + crr) - crr and wind coefficient cw' = k^3 cw
makes P_trainer(v_trainer) equal P_road(k v_trainer) at every cadence. The trainer's own
sim loop then tracks speed changes between shifts.
"""

from __future__ import annotations

from dataclasses import dataclass

G = 9.80665


@dataclass(frozen=True)
class Road:
    slope: float = 0.0
    crr: float = 0.004
    cw: float = 0.51
    mass_kg: float = 83.0


@dataclass(frozen=True)
class TrainerSim:
    slope: float
    crr: float
    cw: float
    mass_kg: float
    clamped: bool


def road_power(road: Road, speed_ms: float) -> float:
    return road.mass_kg * G * (road.slope + road.crr) * speed_ms + road.cw * speed_ms**3


def geared_sim(road: Road, k: float, slope_limits: tuple[float, float] = (-1.0, 1.0), cw_max: float = 65.535) -> TrainerSim:
    slope = k * (road.slope + road.crr) - road.crr
    cw = road.cw * k**3
    lo, hi = slope_limits
    clamped_slope = min(hi, max(lo, slope))
    clamped_cw = min(cw_max, cw)
    return TrainerSim(clamped_slope, road.crr, clamped_cw, road.mass_kg, clamped_slope != slope or clamped_cw != cw)
