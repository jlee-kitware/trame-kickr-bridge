import asyncio
import struct

import pytest

from kickr_bridge import kickr, zwift_protocol as zp
from kickr_bridge.bridge import Bridge, Config
from kickr_bridge.dircon import DirConClient, DirConError
from kickr_bridge.physics import Road, geared_sim

from fake_kickr import FakeKickr


class Zwift:
    def __init__(self, port: int):
        self.notifications: list[tuple] = []
        self.client = DirConClient("127.0.0.1", port, lambda c, d: self.notifications.append((c, d)))

    def on(self, char):
        return [d for c, d in self.notifications if c == char]


async def settle():
    await asyncio.sleep(0.25)


def grade_message(percent: float) -> bytes:
    hundredths = round(percent * 100)
    zig = (hundredths << 1) ^ (hundredths >> 31)
    return bytes([zp.OP_CONTROL]) + zp.encode_fields([(4, zp.encode_fields([(2, zig), (3, 5100), (4, 400)]))])


def gear_message(ratio: float, bike_kg: float = 8.0, rider_kg: float = 77.0) -> bytes:
    params = zp.encode_fields([(2, round(ratio * 10000)), (4, round(bike_kg * 100)), (5, round(rider_kg * 100))])
    return bytes([zp.OP_CONTROL]) + zp.encode_fields([(5, params)])


@pytest.fixture
async def rig():
    fake = FakeKickr()
    port = await fake.start()
    bridge = Bridge(Config(kickr_host="127.0.0.1", kickr_port=port, listen_host="127.0.0.1", listen_port=0))
    await bridge.start()
    zwift = Zwift(bridge.port)
    await zwift.client.connect()
    yield fake, bridge, zwift
    await zwift.client.close()
    await bridge.stop()
    await fake.server.close()


async def test_gatt_hides_wahoo_control_and_adds_zwift_service(rig):
    fake, bridge, zwift = rig
    services = await zwift.client.discover_services()
    assert services == [kickr.CYCLING_POWER, zp.SERVICE]
    cps = [c for c, _ in await zwift.client.discover_characteristics(kickr.CYCLING_POWER)]
    assert kickr.WAHOO_CONTROL not in cps and kickr.CP_MEASUREMENT in cps
    assert len(await zwift.client.read(cps[1])) == 4
    with pytest.raises(DirConError):
        await zwift.client.write(kickr.WAHOO_CONTROL, kickr.erg(100))


async def test_trainer_initialized(rig):
    fake, bridge, zwift = rig
    await settle()
    assert fake.control_writes[:2] == [kickr.unlock(), kickr.wheel_circumference(2096.0)]
    assert fake.control_writes[2][0] == kickr.OP_SIM


async def test_ride_on_handshake(rig):
    fake, bridge, zwift = rig
    for char in (zp.ASYNC, zp.SYNC_TX):
        await zwift.client.enable_notifications(char)
    await zwift.client.write(zp.SYNC_RX, b"RideOn\x02\x01")
    await settle()
    assert zwift.on(zp.SYNC_TX)[0] == zp.RIDE_ON_SYNC_REPLY
    assert zwift.on(zp.ASYNC)[:2] == zp.RIDE_ON_ASYNC_REPLIES


async def test_shifting_drives_trainer(rig):
    fake, bridge, zwift = rig
    await zwift.client.enable_notifications(zp.SYNC_TX)
    await settle()
    fake.control_writes.clear()

    await zwift.client.write(zp.SYNC_RX, gear_message(2.40))
    await zwift.client.write(zp.SYNC_RX, grade_message(5.0))
    await settle()
    road = Road(0.05, 0.004, 0.51, 85.0)
    expected = geared_sim(road, 2.40 / (34 / 14))
    assert kickr.sim_mode(85.0, 0.004, expected.cw) in fake.control_writes
    assert fake.control_writes[-1] == kickr.sim_grade(expected.slope)
    assert zp.gear_response(24000) in zwift.on(zp.SYNC_TX)

    fake.control_writes.clear()
    await zwift.client.write(zp.SYNC_RX, gear_message(5.49))
    await settle()
    top = geared_sim(road, 5.49 / (34 / 14))
    assert fake.control_writes == [kickr.sim_wind_resistance(top.cw), kickr.sim_grade(top.slope)]
    assert bridge.status()["gear"] == 24


async def test_erg_mode(rig):
    fake, bridge, zwift = rig
    await settle()
    await zwift.client.write(zp.SYNC_RX, bytes([zp.OP_CONTROL]) + zp.encode_fields([(3, 230)]))
    await settle()
    assert fake.control_writes[-1] == kickr.erg(230)
    assert bridge.status()["mode"] == "erg"


async def test_power_relayed_and_riding_data(rig):
    fake, bridge, zwift = rig
    await zwift.client.enable_notifications(kickr.CP_MEASUREMENT)
    await zwift.client.enable_notifications(zp.ASYNC)
    fake.send_power(180, 10, 0, 100, 0)
    await asyncio.sleep(0.05)
    fake.send_power(185, 11, 683, 102, 1024)
    await settle()
    power = zwift.on(kickr.CP_MEASUREMENT)
    assert struct.unpack_from("<h", power[-1], 2)[0] == 185
    riding = [zp.parse_fields(d[1:]) for d in zwift.on(zp.ASYNC) if d[0] == zp.OP_RIDING_DATA]
    assert riding and riding[-1][1] == 185 and riding[-1][2] == 90
    assert riding[-1][6] == round(34 / 14 * 10000)


async def test_passthrough_exposes_trainer_unchanged():
    fake = FakeKickr()
    port = await fake.start()
    bridge = Bridge(Config(kickr_host="127.0.0.1", kickr_port=port, listen_host="127.0.0.1", listen_port=0, passthrough=True))
    await bridge.start()
    zwift = Zwift(bridge.port)
    await zwift.client.connect()
    try:
        assert await zwift.client.discover_services() == [kickr.CYCLING_POWER]
        await zwift.client.write(kickr.WAHOO_CONTROL, kickr.erg(150))
        assert fake.control_writes == [kickr.erg(150)]
    finally:
        await zwift.client.close()
        await bridge.stop()
        await fake.server.close()


async def test_unknown_get_is_answered(rig):
    fake, bridge, zwift = rig
    await zwift.client.enable_notifications(zp.SYNC_TX)
    await zwift.client.write(zp.SYNC_RX, bytes.fromhex("000810"))
    await settle()
    assert zp.get_response(16) in zwift.on(zp.SYNC_TX)
    assert zp.get_response(16) == bytes.fromhex("3c08101200")


async def test_manual_shifting_keeps_zwift_grade(rig):
    fake, bridge, zwift = rig
    bridge.set_manual(True)
    bridge.manual_set(gear=8)
    await zwift.client.write(zp.SYNC_RX, gear_message(5.49))
    await zwift.client.write(zp.SYNC_RX, grade_message(4.0))
    await settle()
    assert bridge.gear == 8
    assert bridge.road.slope == pytest.approx(0.04)


async def test_model_power_uses_zwift_reference(rig):
    from kickr_bridge.physics import AIR_DENSITY, road_power
    fake, bridge, zwift = rig
    bridge.cfg.ref_cda, bridge.cfg.ref_crr = 0.24, 0.004
    fake.send_power(180, 10, 0, 100, 0)
    await asyncio.sleep(0.05)
    fake.send_power(185, 11, 683, 102, 1024)
    await settle()
    reference = Road(bridge.road.slope, 0.004, 0.24 * AIR_DENSITY, bridge.road.mass_kg)
    assert bridge.status()["model_power"] == round(road_power(reference, bridge.virtual_speed_ms))
    assert bridge.sent_sim.cw == pytest.approx(geared_sim(bridge.road, bridge.k).cw)


async def test_zwift_messages_logged(tmp_path):
    fake = FakeKickr()
    port = await fake.start()
    log = tmp_path / "zwift.log"
    bridge = Bridge(Config(kickr_host="127.0.0.1", kickr_port=port, listen_host="127.0.0.1", listen_port=0,
                           zwift_log=str(log)))
    await bridge.start()
    zwift = Zwift(bridge.port)
    await zwift.client.connect()
    try:
        await zwift.client.write(zp.SYNC_RX, gear_message(2.40))
        await settle()
        assert "zp 042a" in log.read_text() and "op=0x04 {5:{2:24000" in log.read_text()
    finally:
        await zwift.client.close()
        await bridge.stop()
        await fake.server.close()


async def test_ftms_grade_applies_after_ride_on(rig):
    fake, bridge, zwift = rig
    await zwift.client.write(zp.SYNC_RX, b"RideOn\x02\x04")
    await zwift.client.write(kickr.FTMS_CONTROL_POINT, bytes([0x11]) + struct.pack("<hhBB", 0, 350, 40, 51))
    await settle()
    assert bridge.road.slope == pytest.approx(0.035)
    assert bridge.road.cw == pytest.approx(0.51)


async def test_zwift_protocol_grade_takes_precedence_over_ftms(rig):
    fake, bridge, zwift = rig
    await zwift.client.write(zp.SYNC_RX, grade_message(2.0))
    await zwift.client.write(kickr.FTMS_CONTROL_POINT, bytes([0x11]) + struct.pack("<hhBB", 0, 600, 40, 51))
    await settle()
    assert bridge.road.slope == pytest.approx(0.02)
