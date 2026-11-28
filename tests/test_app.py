import asyncio
import json

import pytest

pytest.importorskip("trame")

from trame.app import get_server

from kickr_bridge import kickr
from kickr_bridge.app import App

from fake_kickr import FakeKickr


@pytest.fixture
async def app_rig(tmp_path, request):
    fake = FakeKickr()
    port = await fake.start()
    app = App(get_server(request.node.name, client_type="vue3"), settings_path=tmp_path / "settings.json")
    app.state.update({"kickr_host": f"127.0.0.1:{port}", "listen_port": 0, "advertise": False})
    yield fake, app
    await app.disconnect()
    await fake.server.close()


async def test_connect_saves_settings(app_rig, tmp_path):
    fake, app = app_rig
    app.state.chainring = 36
    await app.connect()
    assert app.state.connected and not app.state.alert
    assert json.loads((tmp_path / "settings.json").read_text())["chainring"] == 36


async def test_manual_shifting(app_rig):
    fake, app = app_rig
    await app.connect()
    app.set_manual(True)
    await asyncio.sleep(0.2)
    assert app.bridge.manual and app.bridge.gear == 12
    app.shift(1)
    app.shift(1)
    await asyncio.sleep(0.2)
    assert app.bridge.gear == 14
    assert fake.control_writes[-1][0] == kickr.OP_SIM_GRADE


async def test_connect_error_is_reported(app_rig):
    fake, app = app_rig
    app.state.kickr_host = "127.0.0.1:1"
    await app.connect()
    assert not app.state.connected and app.state.alert.startswith("Could not start")


def test_figure_with_history(app_rig):
    fake, app = app_rig
    app.history.extend([(0.0, 100, 80, 12, 1.0, 1.1, 30.0, 105, None), (0.25, 110, 82, 13, 1.0, 1.2, 31.0, 108, 0.4)])
    fig = app.figure()
    assert len(fig.data) == 7


async def test_discovery_errors_are_reported(app_rig, monkeypatch):
    fake, app = app_rig

    async def broken(**_):
        raise NotImplementedError

    monkeypatch.setattr("kickr_bridge.app.mdns.discover", broken)
    await app.discover()
    assert not app.state.discovering and app.state.alert.startswith("Discovery failed")


async def test_discovery_fills_address(app_rig, monkeypatch):
    fake, app = app_rig

    async def one(**_):
        return [("Wahoo KICKR ADE2", "192.168.50.203", 36866)]

    monkeypatch.setattr("kickr_bridge.app.mdns.discover", one)
    await app.discover()
    assert app.state.kickr_host == "192.168.50.203:36866"


async def test_telemetry_csv(tmp_path, request):
    import csv as csvmod
    fake = FakeKickr()
    port = await fake.start()
    app = App(get_server(request.node.name, client_type="vue3"), settings_path=tmp_path / "s.json",
              telemetry_path=tmp_path / "t.csv")
    app.state.update({"kickr_host": f"127.0.0.1:{port}", "listen_port": 0, "advertise": False})
    await app.connect()
    for _ in range(4):
        await app._step()
    app._telemetry_file.flush()
    rows = list(csvmod.DictReader((tmp_path / "t.csv").open()))
    assert len(rows) == 4 and rows[0]["mode"] == "sim" and "aero_scale" in rows[0]
    await app.disconnect()
    await fake.server.close()
