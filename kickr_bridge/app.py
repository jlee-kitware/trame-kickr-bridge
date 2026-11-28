"""trame app: run the bridge, watch it live, and shift by hand."""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
import os
import time
from collections import deque
from pathlib import Path

import plotly.graph_objects as go
from plotly.subplots import make_subplots
from trame.app import asynchronous, get_server
from trame.ui.vuetify3 import SinglePageWithDrawerLayout
from trame.widgets import client, html, plotly, vuetify3 as v3

from . import mdns
from .bridge import Bridge, Config
from .physics import Road

log = logging.getLogger(__name__)

SETTINGS_PATH = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "kickr-bridge" / "settings.json"
SETTINGS = {
    "kickr_host": "", "kickr_port": 36866, "listen_port": 36866, "name": "KICKR BRIDGE",
    "chainring": 34, "cog": 14, "wheel_mm": 2096.0, "mass_kg": 83.0, "rolling_cal": 1.0, "aero_cal": 1.0,
    "ref_cda": 0.24, "ref_crr": 0.004,
    "passthrough": False, "log_frames": False, "advertise": True,
}
TELEMETRY_FIELDS = [
    "time", "mode", "manual", "gear", "gear_ratio", "k", "power", "model_power", "cadence", "speed", "virtual_speed",
    "road_grade", "trainer_grade", "trainer_cw", "mass", "power_error", "speed_error", "steady_samples",
    "fit_rolling", "fit_aero", "fit_rms", "rolling_cal", "aero_cal",
]
HISTORY_SECONDS = 180
TICK = 0.25

KEYBOARD = """
document.addEventListener('keydown', (e) => {
  if (['INPUT', 'TEXTAREA'].includes(e.target.tagName)) return;
  const map = { ArrowUp: 1, ArrowRight: 1, k: 1, ArrowDown: -1, ArrowLeft: -1, j: -1 };
  if (e.key in map) { window.trame.trigger('shift', [map[e.key]]); e.preventDefault(); }
});
"""


def load_settings(path: Path = SETTINGS_PATH) -> dict:
    try:
        return {**SETTINGS, **{k: v for k, v in json.loads(path.read_text()).items() if k in SETTINGS}}
    except (OSError, ValueError):
        return dict(SETTINGS)


def save_settings(values: dict, path: Path = SETTINGS_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({k: values[k] for k in SETTINGS}, indent=2))


class App:
    def __init__(self, server=None, settings_path: Path = SETTINGS_PATH, telemetry_path: Path | None = None):
        self.server = server or get_server("kickr-bridge", client_type="vue3")
        self.state, self.ctrl = self.server.state, self.server.controller
        self.settings_path = settings_path
        self.bridge: Bridge | None = None
        self.advertiser: mdns.Advertiser | None = None
        self.history: deque[tuple] = deque(maxlen=int(HISTORY_SECONDS / TICK))
        self.want_connected = False
        self._tick = 0
        self._last_retry = 0.0
        self.telemetry = None
        if telemetry_path:
            telemetry_path.parent.mkdir(parents=True, exist_ok=True)
            self._telemetry_file = telemetry_path.open("w", newline="")
            self.telemetry = csv.DictWriter(self._telemetry_file, TELEMETRY_FIELDS, extrasaction="ignore")
            self.telemetry.writeheader()

        self.state.update(load_settings(settings_path))
        self.state.update({
            "trame__title": "KICKR Bridge", "devices": [], "discovering": False, "busy": False,
            "connected": False, "alert": "", "manual": False, "manual_grade": 0.0,
            "events": [], "commands": [], "frames": [], "log_tab": "events",
            **self._idle_status(),
        })
        self._bind()
        self._layout()

    @staticmethod
    def _idle_status() -> dict:
        return {
            "kickr": False, "clients": 0, "mode": "-", "gear": 0, "gear_ratio": 0.0, "k": 1.0,
            "road_grade": 0.0, "trainer_grade": 0.0, "trainer_cw": 0.0, "clamped": False,
            "erg_watts": 0, "power": 0, "cadence": 0, "speed": 0.0, "virtual_speed": 0.0, "mass": 0.0,
            "model_power": None, "power_error": None, "speed_error": None, "steady_samples": 0,
            "fit_rolling": None, "fit_aero": None, "fit_rms": None,
        }

    # Actions

    def _bind(self) -> None:
        s, c = self.state, self.ctrl
        c.discover = lambda: asynchronous.create_task(self.discover())
        c.connect = lambda: asynchronous.create_task(self.connect())
        c.disconnect = lambda: asynchronous.create_task(self.disconnect())
        c.shift_up = lambda: self.shift(1)
        c.shift_down = lambda: self.shift(-1)
        self.server.trigger("shift")(self.shift)

        @s.change("chainring", "cog", "mass_kg")
        def _drivetrain(chainring, cog, mass_kg, **_):
            if self.bridge and int(chainring or 0) > 0 and int(cog or 0) > 0:
                self.bridge.set_drivetrain(int(chainring), int(cog), float(mass_kg or 0) or None)

        @s.change("wheel_mm")
        def _wheel(wheel_mm, **_):
            if self.bridge and float(wheel_mm or 0) > 1000:
                asynchronous.create_task(self.bridge.set_wheel(float(wheel_mm)))

        @s.change("rolling_cal", "aero_cal")
        def _calibration(rolling_cal, aero_cal, **_):
            if self.bridge and float(rolling_cal or 0) > 0 and float(aero_cal or 0) > 0:
                self.bridge.set_calibration(float(rolling_cal), float(aero_cal))
                save_settings({k: self.state[k] for k in SETTINGS}, self.settings_path)

        @s.change("ref_cda", "ref_crr")
        def _reference(ref_cda, ref_crr, **_):
            if self.bridge and float(ref_cda or 0) > 0 and float(ref_crr or 0) >= 0:
                self.bridge.set_reference(float(ref_cda), float(ref_crr))
                save_settings({k: self.state[k] for k in SETTINGS}, self.settings_path)

        c.apply_fit = self.apply_fit
        c.reset_fit = self.reset_fit

        @s.change("manual")
        def _manual(manual, **_):
            self.set_manual(bool(manual))

        @s.change("manual_grade")
        def _grade(manual_grade, **_):
            if self.bridge and s.manual:
                self.bridge.manual_set(grade_percent=float(manual_grade))

    def set_manual(self, on: bool) -> None:
        self.state.manual = on
        if not self.bridge:
            return
        self.bridge.set_manual(on)
        if on:
            r = self.bridge.road
            self.bridge.road = Road(r.slope, r.crr, r.cw, float(self.state.mass_kg))
            self.bridge.manual_set(gear=self.bridge.gear or 12, grade_percent=float(self.state.manual_grade))

    def apply_fit(self) -> None:
        if self.bridge and (fit := self.bridge.accuracy.trainer_fit()):
            self.state.rolling_cal, self.state.aero_cal = round(fit[0], 2), round(fit[1], 2)
            self.bridge.set_calibration(self.state.rolling_cal, self.state.aero_cal)
            save_settings({k: self.state[k] for k in SETTINGS}, self.settings_path)
            self.state.flush()

    def reset_fit(self) -> None:
        if self.bridge:
            self.bridge.accuracy.clear()

    def shift(self, delta: int) -> None:
        if not self.bridge or not self.state.manual:
            return
        self.bridge.manual_set(gear=max(1, min(24, (self.bridge.gear or 12) + int(delta))))
        self._publish()

    async def discover(self) -> None:
        with self.state:
            self.state.discovering = True
        error = ""
        try:
            found = await mdns.discover(timeout=3.0, exclude=self.state.name)
        except Exception as exc:
            log.exception("discovery failed")
            found, error = [], f"Discovery failed: {exc!r}"
        with self.state:
            self.state.discovering = False
            self.state.devices = [{"title": f"{n}  ({h}:{p})", "value": f"{h}:{p}"} for n, h, p in found]
            if found:
                self.state.kickr_host = f"{found[0][1]}:{found[0][2]}"
            else:
                self.state.alert = error or "No DirCon devices found. Enter the trainer address by hand."

    def config(self) -> Config:
        s = self.state
        host, _, port = str(s.kickr_host).strip().partition(":")
        return Config(
            kickr_host=host, kickr_port=int(port or s.kickr_port), listen_port=int(s.listen_port), name=s.name,
            chainring=int(s.chainring), cog=int(s.cog), wheel_mm=float(s.wheel_mm), mass_kg=float(s.mass_kg),
            rolling_cal=float(s.rolling_cal), aero_cal=float(s.aero_cal),
            ref_cda=float(s.ref_cda), ref_crr=float(s.ref_crr),
            passthrough=bool(s.passthrough), log_frames=bool(s.log_frames),
            zwift_log=str(self.settings_path.parent / "zwift_messages.log"),
        )

    async def connect(self) -> None:
        if self.bridge:
            return
        with self.state:
            self.state.busy, self.state.alert = True, ""
        try:
            cfg = self.config()
            if not cfg.kickr_host:
                raise ValueError("Set the trainer address first.")
            bridge = Bridge(cfg)
            await asyncio.wait_for(bridge.start(), 10)
            self.bridge = bridge
            self.want_connected = True
            if self.state.advertise:
                self.advertiser = mdns.Advertiser(cfg.name, bridge.port, mdns.local_ip_towards(cfg.kickr_host),
                                                  bridge.exposed_services())
                await self.advertiser.start()
                bridge.event(f"advertising '{cfg.name}' for Zwift")
            save_settings({k: self.state[k] for k in SETTINGS}, self.settings_path)
            if self.state.manual:
                self.set_manual(True)
        except Exception as exc:
            log.exception("connect failed")
            with self.state:
                self.state.alert = f"Could not start: {exc}"
        finally:
            with self.state:
                self.state.busy = False
                self.state.connected = self.bridge is not None

    async def disconnect(self, keep_wanting: bool = False) -> None:
        self.want_connected = keep_wanting
        bridge, advertiser = self.bridge, self.advertiser
        self.bridge = self.advertiser = None
        if advertiser:
            await advertiser.stop()
        if bridge:
            await bridge.stop()
        with self.state:
            self.state.connected = False
            self.state.update(self._idle_status())

    # Live updates

    async def run_ticker(self) -> None:
        while True:
            await asyncio.sleep(TICK)
            try:
                await self._step()
            except Exception:
                log.exception("ui update failed")

    async def _step(self) -> None:
        if self.bridge and self.bridge.kickr.closed.is_set():
            self.bridge.event("lost the trainer connection")
            events = list(self.bridge.events)
            await self.disconnect(keep_wanting=True)
            with self.state:
                self.state.events = list(reversed(events))
                self.state.alert = "Lost the trainer. Reconnecting..."
        if not self.bridge and self.want_connected and time.monotonic() - self._last_retry > 3:
            self._last_retry = time.monotonic()
            await self.connect()
            if self.bridge:
                with self.state:
                    self.state.alert = ""
        if not self.bridge:
            return
        st = self.bridge.status()
        self.history.append((time.monotonic(), st["power"], st["cadence"], st["gear"], st["road_grade"],
                             st["trainer_grade"], st["virtual_speed"], st["model_power"], st["speed_error"]))
        self._tick += 1
        if self.telemetry:
            self.telemetry.writerow({"time": round(time.time(), 2), **st})
            if self._tick % 4 == 0:
                self._telemetry_file.flush()
        self._publish(st, chart=self._tick % 2 == 0)

    def _publish(self, st: dict | None = None, chart: bool = False) -> None:
        if not self.bridge:
            return
        st = st or self.bridge.status()
        with self.state:
            self.state.update(st)
            self.state.events = list(reversed(self.bridge.events))
            self.state.commands = list(reversed(self.bridge.commands))
            self.state.frames = list(reversed(self.bridge.frames))
        if chart:
            self.ctrl.chart_update(self.figure())

    def figure(self) -> go.Figure:
        fig = make_subplots(rows=3, cols=1, shared_xaxes=True, vertical_spacing=0.05, row_heights=[0.45, 0.3, 0.25],
                            specs=[[{"secondary_y": True}], [{"secondary_y": True}], [{}]])
        if self.history:
            now = self.history[-1][0]
            t, power, cadence, gear, road, trainer, speed, model, speed_error = zip(*self.history)
            x = [ti - now for ti in t]
            fig.add_scatter(x=x, y=power, name="power W", line=dict(color="#e4572e", width=2), row=1, col=1)
            fig.add_scatter(x=x, y=model, name="model W", line=dict(color="#e4572e", width=1.5, dash="dot"),
                            row=1, col=1)
            fig.add_scatter(x=x, y=cadence, name="cadence", line=dict(color="#29335c", width=1.5), row=1, col=1,
                            secondary_y=True)
            fig.add_scatter(x=x, y=gear, name="gear", line=dict(color="#17bebb", width=2, shape="hv"), row=2, col=1)
            fig.add_scatter(x=x, y=road, name="road %", line=dict(color="#76b041", width=1.5), row=2, col=1,
                            secondary_y=True)
            fig.add_scatter(x=x, y=trainer, name="trainer %", line=dict(color="#76b041", width=1, dash="dot"),
                            row=2, col=1, secondary_y=True)
            fig.add_scatter(x=x, y=speed_error, name="speed error km/h", line=dict(color="#8e44ad", width=2),
                            connectgaps=False, row=3, col=1)
        fig.add_hline(y=0, line=dict(color="gray", width=1, dash="dash"), row=3, col=1)
        fig.update_layout(margin=dict(l=50, r=50, t=10, b=30), height=560, legend=dict(orientation="h", y=1.06),
                          paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)", uirevision="keep")
        fig.update_xaxes(range=[-HISTORY_SECONDS, 0], title_text="seconds", row=3, col=1)
        fig.update_yaxes(title_text="W", row=1, col=1, rangemode="tozero")
        fig.update_yaxes(title_text="rpm", row=1, col=1, secondary_y=True, rangemode="tozero")
        fig.update_yaxes(title_text="gear", row=2, col=1, range=[0, 25])
        fig.update_yaxes(title_text="grade %", row=2, col=1, secondary_y=True)
        fig.update_yaxes(title_text="km/h", row=3, col=1)
        return fig

    # Layout

    def _tile(self, label: str, value: str, unit: str = "", big: bool = False) -> None:
        with v3.VCard(variant="tonal", classes="pa-3 fill-height"):
            html.Div(label, classes="text-caption text-medium-emphasis")
            with html.Div(classes="d-flex align-baseline"):
                html.Span(value, classes="text-h2 font-weight-bold" if big else "text-h4 font-weight-medium")
                html.Span(unit, classes="ml-1 text-body-2 text-medium-emphasis")

    def _layout(self) -> None:
        with SinglePageWithDrawerLayout(self.server, full_height=True) as layout:
            client.Script(KEYBOARD)
            layout.title.set_text("KICKR Bridge")
            with layout.toolbar:
                v3.VSpacer()
                v3.VChip("{{ kickr ? 'trainer' : 'no trainer' }}", color=("kickr ? 'success' : 'error'",),
                         prepend_icon=("kickr ? 'mdi-bike' : 'mdi-bike-fast'",), classes="mr-2")
                v3.VChip("Zwift {{ clients }}", color=("clients ? 'success' : undefined",), classes="mr-2")
                v3.VChip("{{ manual ? 'manual' : mode }}", color=("manual ? 'warning' : 'primary'",), classes="mr-2")
                v3.VChip("clamped", color="orange", v_show=("clamped",), classes="mr-2")
                v3.VBtn("Connect", v_if=("!connected",), color="primary", variant="flat", loading=("busy",),
                        click=self.ctrl.connect, classes="mr-2")
                v3.VBtn("Disconnect", v_else=True, color="error", variant="tonal", click=self.ctrl.disconnect,
                        classes="mr-2")

            with layout.drawer as drawer:
                drawer.width = 320
                with html.Div(classes="pa-3"):
                    html.Div("Trainer", classes="text-overline")
                    with html.Div(classes="d-flex align-center"):
                        v3.VCombobox(v_model=("kickr_host",), items=("devices",), label="address",
                                     item_title="title", item_value="value", return_object=False,
                                     density="compact", hide_details=True, disabled=("connected",))
                        v3.VBtn(icon="mdi-magnify", variant="text", loading=("discovering",),
                                click=self.ctrl.discover, disabled=("connected",))
                    v3.VTextField(v_model=("name",), label="name shown in Zwift", density="compact",
                                  classes="mt-3", hide_details=True, disabled=("connected",))
                    with v3.VRow(dense=True, classes="mt-1"):
                        with v3.VCol():
                            v3.VSwitch(v_model=("advertise",), label="advertise", color="primary",
                                       density="compact", hide_details=True, disabled=("connected",))
                        with v3.VCol():
                            v3.VSwitch(v_model=("passthrough",), label="passthrough", color="warning",
                                       density="compact", hide_details=True, disabled=("connected",))
                    v3.VSwitch(v_model=("log_frames",), label="log DirCon frames", density="compact",
                               hide_details=True, disabled=("connected",))

                    v3.VDivider(classes="my-3")
                    html.Div("Drivetrain", classes="text-overline")
                    with v3.VRow(dense=True):
                        with v3.VCol():
                            v3.VTextField(v_model=("chainring",), type="number", label="chainring",
                                          density="compact", hide_details=True)
                        with v3.VCol():
                            v3.VTextField(v_model=("cog",), type="number", label="cog",
                                          density="compact", hide_details=True)
                    with v3.VRow(dense=True, classes="mt-2"):
                        with v3.VCol():
                            v3.VTextField(v_model=("wheel_mm",), type="number", label="wheel mm",
                                          density="compact", hide_details=True)
                        with v3.VCol():
                            v3.VTextField(v_model=("mass_kg",), type="number", label="rider+bike kg",
                                          density="compact", hide_details=True)
                    html.Div("physical ratio {{ (chainring / cog).toFixed(3) }}",
                             classes="text-caption text-medium-emphasis mt-1")
                    with v3.VRow(dense=True, classes="mt-2"):
                        with v3.VCol():
                            v3.VTextField(v_model=("rolling_cal",), type="number", step="0.05", label="rolling cal",
                                          density="compact", hide_details=True)
                        with v3.VCol():
                            v3.VTextField(v_model=("aero_cal",), type="number", step="0.05", label="aero cal",
                                          density="compact", hide_details=True)
                    with v3.VRow(dense=True, classes="mt-2"):
                        with v3.VCol():
                            v3.VTextField(v_model=("ref_cda",), type="number", step="0.01", label="Zwift CdA",
                                          density="compact", hide_details=True)
                        with v3.VCol():
                            v3.VTextField(v_model=("ref_crr",), type="number", step="0.001", label="Zwift Crr",
                                          density="compact", hide_details=True)
                    html.Div("Zwift's physics, the reference for model power and errors",
                             classes="text-caption text-medium-emphasis mt-1")

                    v3.VDivider(classes="my-3")
                    html.Div("Manual control", classes="text-overline")
                    v3.VSwitch(v_model=("manual",), label="shift here", color="warning",
                               density="compact", hide_details=True, disabled=("!connected || passthrough",))
                    with html.Div(v_show=("manual",)):
                        with html.Div(classes="d-flex align-center justify-space-between my-2"):
                            v3.VBtn(icon="mdi-minus", size="x-large", color="primary", click=self.ctrl.shift_down)
                            html.Div("{{ gear }}", classes="text-h2 font-weight-bold")
                            v3.VBtn(icon="mdi-plus", size="x-large", color="primary", click=self.ctrl.shift_up)
                        v3.VSlider(v_model=("manual_grade",), min=-10, max=20, step=0.5, thumb_label="always",
                                   label="grade %", hide_details=True, classes="mt-6")
                        html.Div("Arrow keys or j / k shift. Grade follows Zwift when it is connected.",
                                 classes="text-caption text-medium-emphasis")

            with layout.content:
                with v3.VContainer(fluid=True, classes="pa-3"):
                    v3.VAlert(v_if=("alert",), text=("alert",), type="warning", variant="tonal",
                              closable=True, click_close="alert = ''", classes="mb-3")
                    with v3.VRow(dense=True):
                        with v3.VCol(cols=12, md=3):
                            with v3.VCard(variant="tonal", color="primary", classes="pa-3 fill-height"):
                                html.Div("Gear", classes="text-caption")
                                html.Div("{{ gear || '-' }}", classes="text-h1 font-weight-bold")
                                html.Div("ratio {{ gear_ratio.toFixed(2) }}  ·  k {{ k.toFixed(3) }}",
                                         classes="text-body-2")
                        with v3.VCol(cols=6, md=3):
                            self._tile("Power", "{{ power }}", "W", big=True)
                        with v3.VCol(cols=6, md=3):
                            self._tile("Cadence", "{{ cadence }}", "rpm", big=True)
                        with v3.VCol(cols=12, md=3):
                            self._tile("Virtual speed", "{{ virtual_speed.toFixed(1) }}", "km/h", big=True)
                    with v3.VRow(dense=True):
                        with v3.VCol(cols=6, md=2):
                            self._tile("Road grade", "{{ road_grade.toFixed(1) }}", "%")
                        with v3.VCol(cols=6, md=2):
                            self._tile("Trainer grade", "{{ trainer_grade.toFixed(1) }}", "%")
                        with v3.VCol(cols=6, md=2):
                            self._tile("Trainer cw", "{{ trainer_cw.toFixed(2) }}", "kg/m")
                        with v3.VCol(cols=6, md=2):
                            self._tile("Trainer speed", "{{ speed.toFixed(1) }}", "km/h")
                        with v3.VCol(cols=6, md=2):
                            self._tile("ERG target", "{{ erg_watts }}", "W")
                        with v3.VCol(cols=6, md=2):
                            self._tile("Mass", "{{ mass }}", "kg")
                    with v3.VRow(dense=True):
                        with v3.VCol(cols=6, md=3):
                            self._tile("Model power", "{{ model_power ?? '-' }}", "W")
                        with v3.VCol(cols=6, md=3):
                            self._tile("Power error, 5 s", "{{ power_error ?? '-' }}", "W")
                        with v3.VCol(cols=6, md=3):
                            self._tile("Speed error, 5 s", "{{ speed_error ?? '-' }}", "km/h")
                        with v3.VCol(cols=6, md=3):
                            with v3.VCard(variant="tonal", classes="pa-3 fill-height"):
                                html.Div("Trainer fit ({{ steady_samples }} steady samples)",
                                         classes="text-caption text-medium-emphasis")
                                html.Div("rolling x{{ fit_rolling ?? '-' }}  aero x{{ fit_aero ?? '-' }}",
                                         classes="text-h6")
                                html.Div("rms {{ fit_rms ?? '-' }} W", classes="text-caption")
                                with html.Div(classes="d-flex mt-1"):
                                    v3.VBtn("Apply", size="small", color="primary", variant="tonal",
                                            disabled=("fit_rolling == null",), click=self.ctrl.apply_fit, classes="mr-2")
                                    v3.VBtn("Reset", size="small", variant="text", click=self.ctrl.reset_fit)
                    with v3.VCard(classes="mt-3 pa-2"):
                        chart = plotly.Figure(display_mode_bar=False, style="height: 560px; width: 100%;")
                        self.ctrl.chart_update = chart.update
                    with v3.VCard(classes="mt-3"):
                        with v3.VTabs(v_model=("log_tab",), density="compact"):
                            v3.VTab("Events", value="events")
                            v3.VTab("Trainer commands", value="commands")
                            v3.VTab("Frames", value="frames")
                        for key in ("events", "commands", "frames"):
                            with v3.VCardText(v_show=f"log_tab === '{key}'",
                                              style="height: 260px; overflow-y: auto; font-family: monospace; font-size: 12px"):
                                html.Div("{{ line }}", v_for=f"(line, i) in {key}")
        self.ctrl.on_server_ready.add(lambda **_: self.ctrl.chart_update(self.figure()))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="kickr-bridge-ui", description="KICKR virtual shifting bridge with a trame UI")
    p.add_argument("--port", type=int, default=8080, help="web UI port")
    p.add_argument("--host", default="0.0.0.0", help="web UI bind address")
    p.add_argument("--connect", action="store_true", help="connect to the saved trainer on start")
    p.add_argument("--record", type=Path, metavar="CSV", help="write live telemetry to this CSV file (4 rows/s)")
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(asctime)s %(name)s %(message)s")
    for name in ("trame_server", "trame_client", "wslink", "aiohttp"):
        logging.getLogger(name).setLevel(logging.WARNING)
    app = App(telemetry_path=args.record)

    @app.ctrl.on_server_ready.add
    def _start(**_):
        asynchronous.create_task(app.run_ticker())
        if args.connect:
            asynchronous.create_task(app.connect())

    app.server.start(port=args.port, host=args.host, open_browser=False)


if __name__ == "__main__":
    main()
