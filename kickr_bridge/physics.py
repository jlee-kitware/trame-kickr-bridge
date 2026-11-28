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
AIR_DENSITY = 1.225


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


def calibrate(sim: TrainerSim, rolling_scale: float, aero_scale: float, cw_max: float = 65.535) -> TrainerSim:
    """Correct commands for a trainer that applies rolling_scale x crr and aero_scale x cw."""
    slope = sim.slope + sim.crr * (1.0 - rolling_scale)
    cw = sim.cw / aero_scale if aero_scale > 0 else sim.cw
    clamped_slope = min(1.0, max(-1.0, slope))
    clamped_cw = min(cw_max, cw)
    return TrainerSim(clamped_slope, sim.crr, clamped_cw, sim.mass_kg,
                      sim.clamped or clamped_slope != slope or clamped_cw != cw)


@dataclass(frozen=True)
class Sample:
    t: float
    power: float
    speed: float
    road: Road
    trainer_speed: float
    sent: TrainerSim | None


def _solve2(rows: list[tuple[float, float, float]]) -> tuple[float, float] | None:
    a11 = sum(x1 * x1 for x1, _, _ in rows)
    a12 = sum(x1 * x2 for x1, x2, _ in rows)
    a22 = sum(x2 * x2 for _, x2, _ in rows)
    b1 = sum(x1 * y for x1, _, y in rows)
    b2 = sum(x2 * y for _, x2, y in rows)
    det = a11 * a22 - a12 * a12
    if a11 <= 0 or a22 <= 0 or det < 1e-3 * a11 * a22:
        return None
    return (b1 * a22 - b2 * a12) / det, (a11 * b2 - a12 * b1) / det


class AccuracyTracker:
    """Compares measured power with the road model during steady riding, and fits how the
    trainer responds to the rolling and aero terms it is sent."""

    def __init__(self, window: float = 300.0, smooth: float = 5.0, max_accel: float = 0.3, min_fit: int = 40):
        self.window, self.smooth, self.max_accel, self.min_fit = window, smooth, max_accel, min_fit
        self.samples: list[Sample] = []
        self._prev: Sample | None = None

    def clear(self) -> None:
        self.samples = []

    def add(self, t: float, power: float, speed: float, road: Road, steady: bool,
            trainer_speed: float | None = None, sent: TrainerSim | None = None) -> None:
        sample = Sample(t, power, speed, road, speed if trainer_speed is None else trainer_speed, sent)
        prev, self._prev = self._prev, sample
        if prev and t > prev.t and abs(speed - prev.speed) / (t - prev.t) > self.max_accel:
            steady = False
        if steady and speed > 1.0:
            self.samples.append(sample)
        self.samples = [s for s in self.samples if s.t > t - self.window]

    def trainer_fit(self) -> tuple[float, float, float] | None:
        """(rolling_scale, aero_scale, rms) in P = m g (s + r crr) v + q 0.5 cw v^3 on the trainer side."""
        rows = []
        for s in self.samples:
            if s.sent is None or s.trainer_speed < 2.0:
                continue
            v, sent = s.trainer_speed, s.sent
            gravity = sent.mass_kg * G * sent.slope * v
            rows.append((sent.mass_kg * G * sent.crr * v, 0.5 * sent.cw * v**3, s.power - gravity))
        if len(rows) < self.min_fit:
            return None
        fit = _solve2(rows)
        if fit is None:
            return None
        r, q = fit
        rms = (sum((y - r * x1 - q * x2) ** 2 for x1, x2, y in rows) / len(rows)) ** 0.5
        return r, q, rms

    def summary(self) -> dict:
        out = {"power_error": None, "speed_error": None, "fit_rolling": None, "fit_aero": None, "fit_rms": None,
               "steady_samples": len(self.samples)}
        if not self.samples:
            return out
        recent = [s for s in self.samples if s.t > self.samples[-1].t - self.smooth]
        out["power_error"] = round(sum(s.power - road_power(s.road, s.speed) for s in recent) / len(recent), 1)
        model_speeds = [(s.speed, speed_for_power(s.road, s.power)) for s in recent]
        diffs = [v - vp for v, vp in model_speeds if vp is not None]
        if diffs:
            out["speed_error"] = round(sum(diffs) / len(diffs) * 3.6, 2)
        if fit := self.trainer_fit():
            out["fit_rolling"], out["fit_aero"], out["fit_rms"] = round(fit[0], 2), round(fit[1], 2), round(fit[2], 1)
        return out
