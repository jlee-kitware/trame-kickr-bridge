import random
import struct

import pytest

from kickr_bridge import kickr, zwift_protocol as zp
from kickr_bridge.dircon import Packet, decode_characteristics, encode_characteristics, short_uuid
from kickr_bridge.physics import G, Road, geared_sim, road_power


def test_packet_header():
    pkt = Packet(0x04, 7, b"\x01\x02\x03")
    assert pkt.encode() == bytes([1, 4, 7, 0, 0, 3, 1, 2, 3])


def test_characteristics_roundtrip():
    service = short_uuid(0x1818)
    chars = [(short_uuid(0x2A63), 0x04), (kickr.WAHOO_CONTROL, 0x06)]
    assert decode_characteristics(encode_characteristics(service, chars)) == (service, chars)


def test_parse_gear_and_weights():
    c = zp.parse_control(bytes.fromhex("2a0a10c0bb0120bf0628b442"))
    assert c.gear_ratio == pytest.approx(2.40)
    assert c.bike_kg == pytest.approx(8.31)
    assert c.rider_kg == pytest.approx(85.0)


def test_parse_grade():
    c = zp.parse_control(bytes.fromhex("2209108d0118ec27209003"))
    assert c.grade_percent == pytest.approx(-0.71)
    assert c.cw == pytest.approx(0.51)
    assert c.crr == pytest.approx(0.004)


def test_parse_erg():
    assert zp.parse_control(bytes.fromhex("18c801")).erg_watts == 200


def test_gear_response_matches_capture():
    assert zp.gear_response(24000) == bytes.fromhex("3c08880412060a0440c0bb01")


def test_device_info_lengths_consistent():
    fields = zp.parse_fields(zp.DEVICE_INFO_REPLY[1:])
    assert b"KICKR CORE" in fields[2]


@pytest.mark.parametrize("ratio", zp.ZWIFT_GEARS)
def test_geared_sim_matches_road_power(ratio):
    rng = random.Random(ratio)
    road = Road(slope=rng.uniform(-0.08, 0.12), crr=0.004, cw=0.51, mass_kg=85.0)
    k = ratio / (34 / 14)
    sim = geared_sim(road, k)
    assert not sim.clamped
    trainer = Road(sim.slope, sim.crr, sim.cw, sim.mass_kg)
    for v in (2.0, 5.0, 8.0, 12.0):
        assert road_power(trainer, v) == pytest.approx(road_power(road, k * v))


def test_geared_sim_clamps():
    assert geared_sim(Road(slope=0.5), 2.2, slope_limits=(-0.2, 0.2)).clamped


def test_wahoo_encodings():
    assert kickr.unlock() == bytes.fromhex("20eefc")
    assert kickr.erg(250) == bytes([0x42]) + struct.pack("<H", 250)
    assert kickr.sim_grade(0.0) == bytes([0x46]) + struct.pack("<H", 32768)
    assert kickr.sim_mode(85.0, 0.004, 0.51) == bytes([0x43]) + struct.pack("<HHH", 8500, 4, 510)


def test_power_meter_cadence_and_speed():
    meter = kickr.PowerMeter(wheel_mm=2096.0)
    meter.update(struct.pack("<HhIHHH", 0x30, 200, 1000, 0, 100, 0), now=0.0)
    meter.update(struct.pack("<HhIHHH", 0x30, 210, 1010, 2048 * 2, 103, 1024 * 2), now=2.0)
    assert meter.power == 210
    assert meter.cadence == pytest.approx(90.0)
    assert meter.speed_kmh == pytest.approx(5 * 2.096 * 3.6)


def test_power_meter_wraps():
    meter = kickr.PowerMeter()
    meter.update(struct.pack("<HhIHHH", 0x20 | 0x10, 0, 0, 0, 0xFFFF, 0xFC00), now=0.0)
    meter.update(struct.pack("<HhIHHH", 0x20 | 0x10, 0, 0, 0, 1, 0x0000), now=1.0)
    assert meter.cadence == pytest.approx(2 * 60.0)


def test_gravity_constant():
    assert G == pytest.approx(9.80665)


def test_get_request_ids():
    assert zp.get_request_id(bytes.fromhex("000810")) == 16
    assert zp.get_request_id(bytes.fromhex("00088804")) == 520
    assert zp.get_request_id(bytes.fromhex("000800")) == 0
    assert zp.get_request_id(bytes.fromhex("042a0310")) is None


def test_speed_for_power_inverts_road_power():
    from kickr_bridge.physics import speed_for_power
    road = Road(slope=0.02, crr=0.004, cw=0.255, mass_kg=85.0)
    assert speed_for_power(road, road_power(road, 9.0)) == pytest.approx(9.0, abs=1e-6)


@pytest.mark.parametrize("rolling,aero", [(1.0, 1.0), (2.6, 0.65)])
def test_trainer_fit_recovers_response(rolling, aero):
    from kickr_bridge.physics import AccuracyTracker, TrainerSim
    tracker = AccuracyTracker(max_accel=100.0)
    for i in range(80):
        sent = TrainerSim(slope=0.002 * (i % 3), crr=0.004, cw=0.3 + 0.2 * (i % 5), mass_kg=85.0, clamped=False)
        v = 5.0 + (i % 7) * 0.6
        power = sent.mass_kg * G * (sent.slope + rolling * sent.crr) * v + aero * 0.5 * sent.cw * v**3
        tracker.add(i * 0.25, power, v, Road(), steady=True, trainer_speed=v, sent=sent)
    r, q, rms = tracker.trainer_fit()
    assert r == pytest.approx(rolling, abs=0.01) and q == pytest.approx(aero, abs=0.01) and rms < 1e-6


def test_calibration_inverts_trainer_response():
    from kickr_bridge.physics import calibrate
    road = Road(slope=0.03, crr=0.004, cw=0.51, mass_kg=85.0)
    target = geared_sim(road, 1.3)
    sent = calibrate(target, 2.6, 0.65)
    for v in (5.0, 8.0, 11.0):
        trainer = sent.mass_kg * G * (sent.slope + 2.6 * sent.crr) * v + 0.65 * 0.5 * sent.cw * v**3
        wanted = target.mass_kg * G * (target.slope + target.crr) * v + 0.5 * target.cw * v**3
        assert trainer == pytest.approx(wanted)


def test_accuracy_tracker_ignores_acceleration():
    from kickr_bridge.physics import AccuracyTracker
    tracker = AccuracyTracker()
    tracker.add(0.0, 200, 5.0, Road(), steady=True)
    tracker.add(0.25, 400, 6.0, Road(), steady=True)
    assert len(tracker.samples) == 1


def test_road_power_is_realistic():
    assert 200 < road_power(Road(slope=0.0, crr=0.004, cw=0.51, mass_kg=83.0), 35 / 3.6) < 300


def test_describe_nested_control():
    assert zp.describe(bytes.fromhex("042a0a10c0bb0120bf0628b442")) == "op=0x04 {5:{2:24000 4:831 5:8500}}"
    assert zp.describe(b"RideOn\x02\x01") == "RideOn"
