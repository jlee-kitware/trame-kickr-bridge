"""DirCon-to-DirCon bridge that adds Zwift virtual shifting to a KICKR."""

from __future__ import annotations

import asyncio
import logging
import struct
import time
import uuid
from collections import deque
from dataclasses import dataclass

from . import kickr, zwift_protocol as zp
from .dircon import DirConClient, DirConError, DirConServer, Packet, Prop, Resp, ServerSession
from .physics import AIR_DENSITY, AccuracyTracker, Road, TrainerSim, calibrate, geared_sim, road_power

log = logging.getLogger(__name__)

ZWIFT_CHARS = [(zp.ASYNC, Prop.NOTIFY), (zp.SYNC_RX, Prop.WRITE), (zp.SYNC_TX, Prop.INDICATE)]
HIDDEN = {kickr.WAHOO_CONTROL}


@dataclass
class Config:
    kickr_host: str
    kickr_port: int = 36866
    listen_host: str = "0.0.0.0"
    listen_port: int = 36866
    name: str = "KICKR BRIDGE"
    chainring: int = 34
    cog: int = 14
    wheel_mm: float = 2096.0
    mass_kg: float = 83.0
    rolling_cal: float = 1.0
    aero_cal: float = 1.0
    ref_cda: float = 0.24
    ref_crr: float = 0.004
    passthrough: bool = False
    log_frames: bool = False
    zwift_log: str | None = None

    @property
    def physical_ratio(self) -> float:
        return self.chainring / self.cog


def describe_command(payload: bytes) -> str:
    op, body = payload[0], payload[1:]
    if op == kickr.OP_SIM:
        m, crr, cw = struct.unpack("<HHH", body)
        return f"sim mode  mass {m / 100:.1f} kg  crr {crr / 1000:.3f}  cw {cw / 1000:.3f}"
    if op == kickr.OP_SIM_GRADE:
        return f"grade {(struct.unpack('<H', body)[0] * 2 / 0xFFFF - 1) * 100:+.2f} %"
    if op == kickr.OP_SIM_WIND_RESISTANCE:
        return f"cw {struct.unpack('<H', body)[0] / 1000:.3f}"
    if op == kickr.OP_ERG:
        return f"erg {struct.unpack('<H', body)[0]} W"
    if op == kickr.OP_WHEEL_CIRCUMFERENCE:
        return f"wheel {struct.unpack('<H', body)[0] / 10:.0f} mm"
    if op == kickr.OP_UNLOCK:
        return "unlock"
    return payload.hex()


class Bridge:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.kickr = DirConClient(cfg.kickr_host, cfg.kickr_port, self._on_kickr_notification)
        self.server = DirConServer(self, self._on_frame)
        self.gatt: dict[uuid.UUID, list[tuple[uuid.UUID, int]]] = {}
        self.meter = kickr.PowerMeter(cfg.wheel_mm)
        self.road = Road(mass_kg=cfg.mass_kg)
        self.mode = "sim"
        self.manual = False
        self.erg_watts = 0
        self.gear_raw = 0
        self.last_zwift_control = 0.0
        self.sent_sim: TrainerSim | None = None
        self.sent_erg: int | None = None
        self.last_sim: TrainerSim | None = None
        self.events: deque[str] = deque(maxlen=200)
        self.commands: deque[str] = deque(maxlen=200)
        self.frames: deque[str] = deque(maxlen=400)
        self._dirty = asyncio.Event()
        self._enabled_on_kickr: set[uuid.UUID] = set()
        self._answered_gets: set[int] = set()
        self.accuracy = AccuracyTracker()
        self.last_shift = 0.0
        self._tasks: list[asyncio.Task] = []
        self.port = cfg.listen_port
        self._zwift_log = open(cfg.zwift_log, "a", buffering=1) if cfg.zwift_log else None

    @property
    def k(self) -> float:
        return self.gear_raw / 10000.0 / self.cfg.physical_ratio if self.gear_raw else 1.0

    @property
    def gear(self) -> int:
        return zp.nearest_gear(self.gear_raw / 10000.0) if self.gear_raw else 0

    def event(self, text: str) -> None:
        log.info(text)
        self.events.append(f"{time.strftime('%H:%M:%S')}  {text}")

    def status(self) -> dict:
        sim = self.last_sim
        return {
            "kickr": not self.kickr.closed.is_set(),
            "clients": len(self.server.sessions),
            "mode": "passthrough" if self.cfg.passthrough else self.mode,
            "manual": self.manual,
            "gear": self.gear,
            "gear_ratio": round(self.gear_raw / 10000.0, 2),
            "k": round(self.k, 3),
            "road_grade": round(self.road.slope * 100, 2),
            "trainer_grade": round(sim.slope * 100, 2) if sim else 0.0,
            "trainer_cw": round(sim.cw, 3) if sim else 0.0,
            "clamped": bool(sim and sim.clamped),
            "erg_watts": self.erg_watts,
            "power": self.meter.power,
            "cadence": round(self.meter.cadence),
            "speed": round(self.meter.speed_kmh, 1),
            "virtual_speed": round(self.meter.speed_kmh * self.k, 1),
            "mass": round(self.road.mass_kg, 1),
            "model_power": round(road_power(self.reference_road, self.virtual_speed_ms)) if self.mode == "sim" else None,
            **self.accuracy.summary(),
        }

    @property
    def reference_road(self) -> Road:
        """Zwift's in-game physics for the current road, used to judge the trainer."""
        return Road(self.road.slope, self.cfg.ref_crr, self.cfg.ref_cda * AIR_DENSITY, self.road.mass_kg)

    @property
    def virtual_speed_ms(self) -> float:
        return self.meter.speed_kmh * self.k / 3.6

    def sample_accuracy(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        steady = self.mode == "sim" and self.meter.cadence > 50 and now - self.last_shift > 3.0
        self.accuracy.add(now, self.meter.power, self.virtual_speed_ms, self.reference_road, steady,
                          trainer_speed=self.meter.speed_kmh / 3.6, sent=self.sent_sim)

    def set_reference(self, cda: float, crr: float) -> None:
        self.cfg.ref_cda, self.cfg.ref_crr = cda, crr
        self.accuracy.clear()
        self.event(f"reference CdA {cda:.3f}  Crr {crr:.4f}")

    def set_calibration(self, rolling: float, aero: float) -> None:
        self.cfg.rolling_cal, self.cfg.aero_cal = rolling, aero
        self.event(f"calibration rolling x{rolling:.2f}  aero x{aero:.2f}")
        self._dirty.set()

    async def start(self) -> None:
        await self.kickr.connect()
        try:
            await self._discover_kickr()
            if not self.cfg.passthrough:
                await self._init_kickr()
            self.port = await self.server.start(self.cfg.listen_host, self.cfg.listen_port)
        except BaseException:
            await self.kickr.close()
            raise
        self._tasks = [asyncio.create_task(self._control_loop()), asyncio.create_task(self._riding_data_loop())]
        self.event(f"serving DirCon on port {self.port} ({'passthrough' if self.cfg.passthrough else 'virtual shifting'})")

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        if self._zwift_log:
            self._zwift_log.close()
            self._zwift_log = None
        await self.server.close()
        await self.kickr.close()

    def exposed_services(self) -> list[uuid.UUID]:
        services = list(self.gatt)
        return services if self.cfg.passthrough else services + [zp.SERVICE]

    # Live controls

    def set_manual(self, on: bool) -> None:
        if on != self.manual:
            self.manual = on
            self.event("manual shifting on" if on else "manual shifting off, gears follow Zwift")

    def manual_set(self, gear: int | None = None, grade_percent: float | None = None) -> None:
        raw = round(zp.ZWIFT_GEARS[max(1, min(24, gear)) - 1] * 10000) if gear else None
        self._apply_control(zp.Control(gear_ratio_raw=raw, grade_percent=grade_percent))

    def set_drivetrain(self, chainring: int, cog: int, mass_kg: float | None = None) -> None:
        self.cfg.chainring, self.cfg.cog = chainring, cog
        if mass_kg and self.manual:
            self.road = Road(self.road.slope, self.road.crr, self.road.cw, mass_kg)
        self.event(f"drivetrain {chainring}/{cog} (ratio {self.cfg.physical_ratio:.3f})")
        self._dirty.set()

    async def set_wheel(self, mm: float) -> None:
        self.cfg.wheel_mm = self.meter.wheel_mm = mm
        if not self.cfg.passthrough:
            await self._command(kickr.wheel_circumference(mm))

    # Trainer setup

    async def _discover_kickr(self) -> None:
        self.gatt = {}
        for service in await self.kickr.discover_services():
            self.gatt[service] = await self.kickr.discover_characteristics(service)
        self.event("trainer services: " + ", ".join(str(s)[:8] for s in self.gatt))

    async def _init_kickr(self) -> None:
        chars = {c for cs in self.gatt.values() for c, _ in cs}
        if kickr.WAHOO_CONTROL not in chars:
            raise RuntimeError("trainer has no Wahoo control characteristic; cannot control resistance")
        for char in (kickr.CP_MEASUREMENT, kickr.WAHOO_CONTROL):
            await self._enable_on_kickr(char)
        await self._command(kickr.unlock())
        await self._command(kickr.wheel_circumference(self.cfg.wheel_mm))
        self._dirty.set()

    async def _enable_on_kickr(self, char: uuid.UUID) -> None:
        if char not in self._enabled_on_kickr:
            await self.kickr.enable_notifications(char)
            self._enabled_on_kickr.add(char)

    async def _command(self, payload: bytes) -> None:
        self.commands.append(f"{time.strftime('%H:%M:%S')}  {describe_command(payload)}")
        await self.kickr.write(kickr.WAHOO_CONTROL, payload)

    def _frame(self, text: str) -> None:
        if self.cfg.log_frames:
            log.info(text)
            self.frames.append(f"{time.strftime('%H:%M:%S')}  {text}")

    def _on_frame(self, direction: str, pkt: Packet) -> None:
        if self.cfg.log_frames:
            self._frame(f"zwift {'->' if direction == 'rx' else '<-'} {pkt}")

    def _on_kickr_notification(self, char: uuid.UUID, data: bytes) -> None:
        if self.cfg.log_frames:
            self._frame(f"kickr notify {str(char)[:8]} {data.hex()}")
        if char == kickr.CP_MEASUREMENT:
            try:
                self.meter.update(data)
            except struct.error:
                log.warning("bad power measurement %s", data.hex())
        if char not in HIDDEN or self.cfg.passthrough:
            self.server.notify_all(char, data)

    # GattProvider

    def services(self) -> list[uuid.UUID]:
        return self.exposed_services()

    def characteristics(self, service: uuid.UUID) -> list[tuple[uuid.UUID, int]]:
        if service == zp.SERVICE and not self.cfg.passthrough:
            return [(c, int(p)) for c, p in ZWIFT_CHARS]
        if service not in self.gatt:
            raise DirConError(Resp.SERVICE_NOT_FOUND)
        return [(c, p) for c, p in self.gatt[service] if self.cfg.passthrough or c not in HIDDEN]

    def _is_zwift_char(self, char: uuid.UUID) -> bool:
        return not self.cfg.passthrough and char in (zp.ASYNC, zp.SYNC_RX, zp.SYNC_TX)

    def _check_visible(self, char: uuid.UUID) -> None:
        if not self.cfg.passthrough and char in HIDDEN:
            raise DirConError(Resp.CHARACTERISTIC_NOT_FOUND)

    async def read(self, session: ServerSession, char: uuid.UUID) -> bytes:
        if self._is_zwift_char(char):
            return b""
        self._check_visible(char)
        return await self.kickr.read(char)

    async def write(self, session: ServerSession, char: uuid.UUID, data: bytes) -> bytes:
        if char == zp.SYNC_RX and not self.cfg.passthrough:
            self._zwift_write(session, data)
            return b""
        if char == kickr.FTMS_CONTROL_POINT and not self.cfg.passthrough:
            self._ftms_write(session, data)
            return b""
        if char in HIDDEN and not self.cfg.passthrough:
            self._log_zwift("hidden", data, f"write to {char}")
        self._check_visible(char)
        return await self.kickr.write(char, data)

    async def set_notify(self, session: ServerSession, char: uuid.UUID, enable: bool) -> None:
        if not self._is_zwift_char(char):
            self._check_visible(char)
            if enable:
                await self._enable_on_kickr(char)
        (session.subscribed.add if enable else session.subscribed.discard)(char)

    def session_closed(self, session: ServerSession) -> None:
        self.event(f"Zwift disconnected ({session.peer})")

    # Zwift Protocol

    def _log_zwift(self, channel: str, data: bytes, text: str) -> None:
        if self._zwift_log:
            stamp = time.strftime("%H:%M:%S") + f".{int(time.time() * 1000) % 1000:03d}"
            self._zwift_log.write(f"{stamp} {channel} {data.hex()} {text}\n")

    def _zwift_write(self, session: ServerSession, data: bytes) -> None:
        self._log_zwift("zp", data, zp.describe(data))
        if reply := zp.handshake_reply(data):
            if data.startswith(zp.RIDE_ON):
                self.event(f"Zwift RideOn handshake from {session.peer}")
            for m in reply.sync:
                session.notify(zp.SYNC_TX, m)
            for m in reply.async_:
                session.notify(zp.ASYNC, m)
        elif (object_id := zp.get_request_id(data)) is not None:
            if object_id == zp.DO_SIM_VIRT_GEAR_RATIO:
                session.notify(zp.SYNC_TX, zp.gear_response(self.gear_raw or 24000))
            else:
                if object_id not in self._answered_gets:
                    self._answered_gets.add(object_id)
                    log.info("answering Zwift get for data object %d with an empty page", object_id)
                session.notify(zp.SYNC_TX, zp.get_response(object_id))
        elif data[:1] == bytes([zp.OP_CONTROL]):
            try:
                control = zp.parse_control(data[1:])
            except ValueError:
                log.warning("unparsed Zwift control %s", data.hex())
                return
            self.last_zwift_control = time.monotonic()
            if self.manual:
                control.gear_ratio_raw = None
            self._apply_control(control)
            if (requested := zp.parse_control(data[1:]).gear_ratio_raw) is not None:
                session.notify(zp.SYNC_TX, zp.gear_response(requested or 24000))
            session.notify(zp.ASYNC, self._riding_data())
        else:
            log.info("unhandled Zwift message %s", data.hex())

    def _apply_control(self, c: zp.Control) -> None:
        if c.erg_watts is not None:
            if self.mode != "erg":
                self.event("ERG mode")
            self.mode, self.erg_watts = "erg", c.erg_watts
        road = self.road
        if c.grade_percent is not None or c.gear_ratio_raw is not None:
            if self.mode != "sim":
                self.event("SIM mode")
            self.mode = "sim"
        if c.grade_percent is not None:
            road = Road(c.grade_percent / 100.0, c.crr or road.crr, c.cw or road.cw, road.mass_kg)
        if c.bike_kg is not None and c.rider_kg is not None:
            road = Road(road.slope, road.crr, road.cw, c.bike_kg + c.rider_kg)
        if c.gear_ratio_raw is not None and c.gear_ratio_raw != self.gear_raw:
            self.gear_raw = c.gear_ratio_raw
            self.last_shift = time.monotonic()
            if self.gear_raw:
                self.event(f"gear {self.gear}  ratio {self.gear_raw / 10000.0:.2f}  k {self.k:.3f}")
        self.road = road
        self._dirty.set()

    def _ftms_write(self, session: ServerSession, data: bytes) -> None:
        if not data:
            return
        op = data[0]
        session.notify(kickr.FTMS_CONTROL_POINT, bytes([0x80, op, 0x01]))
        if op == 0x05 and len(data) >= 3:
            control = zp.Control(erg_watts=struct.unpack_from("<h", data, 1)[0])
        elif op == 0x11 and len(data) >= 7:
            wind, grade, crr, cw = struct.unpack_from("<hhBB", data, 1)
            control = zp.Control(grade_percent=grade / 100.0, crr=crr / 10000.0 or None, cw=cw / 100.0 or None)
        else:
            self._log_zwift("ftms", data, f"op=0x{op:02x}")
            return
        self._log_zwift("ftms", data, str(control))
        if time.monotonic() - self.last_zwift_control < 5.0:
            return
        self._apply_control(control)

    def _riding_data(self) -> bytes:
        m = self.meter
        return zp.riding_data(m.power, round(m.cadence), m.speed_kmh * self.k, m.power, m.speed_kmh, self.cfg.physical_ratio)

    async def _riding_data_loop(self) -> None:
        if self.cfg.passthrough:
            return
        while True:
            await asyncio.sleep(0.25)
            self.sample_accuracy()
            self.server.notify_all(zp.ASYNC, self._riding_data())

    # Trainer control

    async def _control_loop(self) -> None:
        if self.cfg.passthrough:
            return
        while True:
            await self._dirty.wait()
            self._dirty.clear()
            try:
                await self._push()
            except (DirConError, asyncio.TimeoutError, ConnectionError) as exc:
                log.warning("trainer command failed: %s", exc)
            await asyncio.sleep(0.05)

    async def _push(self) -> None:
        if self.mode == "erg":
            if self.sent_erg != self.erg_watts:
                await self._command(kickr.erg(self.erg_watts))
                self.sent_erg, self.sent_sim = self.erg_watts, None
            return
        sim = calibrate(geared_sim(self.road, self.k), self.cfg.rolling_cal, self.cfg.aero_cal)
        self.last_sim = sim
        prev = self.sent_sim
        if prev is None or prev.mass_kg != sim.mass_kg or prev.crr != sim.crr:
            await self._command(kickr.sim_mode(sim.mass_kg, sim.crr, sim.cw))
        elif prev.cw != sim.cw:
            await self._command(kickr.sim_wind_resistance(sim.cw))
        if prev is None or prev.slope != sim.slope:
            await self._command(kickr.sim_grade(sim.slope))
        self.sent_sim, self.sent_erg = sim, None
