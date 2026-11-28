"""Mapping a virtual gear onto trainer sim parameters.

With the physical ratio fixed by the cog, road speed is k times the speed the trainer
measures, k = virtual ratio / physical ratio. Power on the road is

    P(v) = m g (s + crr) v + 0.5 cw v^3

with cw = Cd A rho as in FE-C and Zwift. Asking the trainer for slope s' = k (s + crr) - crr
and wind coefficient cw' = k^3 cw makes P_trainer(v_trainer) equal P_road(k v_trainer) at
every cadence. The trainer's own sim loop then tracks speed changes between shifts.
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
    return road.mass_kg * G * (road.slope + road.crr) * speed_ms + 0.5 * road.cw * speed_ms**3


def geared_sim(road: Road, k: float, slope_limits: tuple[float, float] = (-1.0, 1.0), cw_max: float = 65.535) -> TrainerSim:
    slope = k * (road.slope + road.crr) - road.crr
    cw = road.cw * k**3
    lo, hi = slope_limits
    clamped_slope = min(hi, max(lo, slope))
    clamped_cw = min(cw_max, cw)
    return TrainerSim(clamped_slope, road.crr, clamped_cw, road.mass_kg, clamped_slope != slope or clamped_cw != cw)


def speed_for_power(road: Road, power: float, v_max: float = 40.0) -> float | None:
    """Steady speed at which the road model needs the given power."""
    f = lambda v: road_power(road, v) - power
    lo, hi = 0.0, v_max
    if f(lo) > 0 or f(hi) < 0:
        return None
    for _ in range(50):
        mid = 0.5 * (lo + hi)
        lo, hi = (mid, hi) if f(mid) < 0 else (lo, mid)
    return 0.5 * (lo + hi)


@dataclass(frozen=True)
class Sample:
    t: float
    power: float
    speed: float
    road: Road


class AccuracyTracker:
    """Compares measured power with the road model at the virtual speed during steady riding."""

    def __init__(self, window: float = 60.0, smooth: float = 5.0, max_accel: float = 0.3):
        self.window, self.smooth, self.max_accel = window, smooth, max_accel
        self.samples: list[Sample] = []
        self._prev: Sample | None = None

    def add(self, t: float, power: float, speed: float, road: Road, steady: bool) -> None:
        sample = Sample(t, power, speed, road)
        prev, self._prev = self._prev, sample
        if prev and t > prev.t and abs(speed - prev.speed) / (t - prev.t) > self.max_accel:
            steady = False
        if steady and speed > 1.0:
            self.samples.append(sample)
        self.samples = [s for s in self.samples if s.t > t - self.window]

    def summary(self) -> dict:
        out = {"power_error": None, "speed_error": None, "aero_scale": None, "steady_samples": len(self.samples)}
        if not self.samples:
            return out
        recent = [s for s in self.samples if s.t > self.samples[-1].t - self.smooth]
        out["power_error"] = round(sum(s.power - road_power(s.road, s.speed) for s in recent) / len(recent), 1)
        model_speeds = [(s.speed, speed_for_power(s.road, s.power)) for s in recent]
        diffs = [v - vp for v, vp in model_speeds if vp is not None]
        if diffs:
            out["speed_error"] = round(sum(diffs) / len(diffs) * 3.6, 2)
        fit = [s for s in self.samples if s.speed > 4.0]
        aero = [0.5 * s.road.cw * s.speed**3 for s in fit]
        den = sum(a * a for a in aero)
        if len(fit) >= 20 and den > 0:
            num = sum((s.power - s.road.mass_kg * G * (s.road.slope + s.road.crr) * s.speed) * a for s, a in zip(fit, aero))
            out["aero_scale"] = round(num / den, 2)
        return out
