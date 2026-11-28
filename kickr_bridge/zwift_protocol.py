"""Trainer side of Zwift Protocol: one opcode byte followed by a protobuf message.

Field numbers follow the Zp schema (TrainerConfigSet, TrainerEnvSim, TrainerBikeSim,
TrainerNotification); the fixed replies are captures. Verify against your own traffic.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

SERVICE = uuid.UUID("00000001-19ca-4651-86e5-fa29dcdd09d1")
ASYNC = uuid.UUID("00000002-19ca-4651-86e5-fa29dcdd09d1")
SYNC_RX = uuid.UUID("00000003-19ca-4651-86e5-fa29dcdd09d1")
SYNC_TX = uuid.UUID("00000004-19ca-4651-86e5-fa29dcdd09d1")

OP_STATUS = 0x00
OP_RIDING_DATA = 0x03
OP_CONTROL = 0x04
OP_INFO = 0x2A
OP_RESPONSE = 0x3C
OP_DEVICE_INFO = 0x41
RIDE_ON = b"RideOn"

# Ratios Zwift sends for its 24 virtual gears.
ZWIFT_GEARS = [0.75, 0.87, 0.99, 1.11, 1.23, 1.38, 1.53, 1.68, 1.86, 2.04, 2.22, 2.40,
               2.61, 2.82, 3.03, 3.24, 3.49, 3.74, 3.99, 4.24, 4.54, 4.84, 5.14, 5.49]

# Replies captured from real Zwift Protocol trainers.
RIDE_ON_SYNC_REPLY = b"RideOn\x02\x00"
RIDE_ON_ASYNC_REPLIES = [
    bytes.fromhex("2a08031211220f4154582030342c2053545820303400"),
    bytes.fromhex("2a0803120d220b524944455f4f4e28322900"),
]
DEVICE_INFO_REPLY = bytes.fromhex(
    "3c080012320a30088004120405000501"
    "1a0b4b49434b5220434f524500"
    "320f3430323431383030393834000000003a0131420408011014"
)
STATUS_0800_REPLY = bytes.fromhex(
    "3c0800122408800412040004000c1a00320f42412d4534333732443932374244453a00420408011053"
)


def encode_varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def decode_varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        if pos >= len(buf):
            raise ValueError("truncated varint")
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7


def zigzag_decode(n: int) -> int:
    return (n >> 1) ^ -(n & 1)


def parse_fields(buf: bytes) -> dict[int, int | bytes]:
    """Flat protobuf decode: varint and length-delimited fields, last value wins."""
    fields: dict[int, int | bytes] = {}
    pos = 0
    while pos < len(buf):
        tag, pos = decode_varint(buf, pos)
        number, wire = tag >> 3, tag & 7
        if wire == 0:
            fields[number], pos = decode_varint(buf, pos)
        elif wire == 2:
            length, pos = decode_varint(buf, pos)
            fields[number] = buf[pos : pos + length]
            pos += length
        elif wire == 1:
            pos += 8
        elif wire == 5:
            pos += 4
        else:
            raise ValueError(f"unsupported wire type {wire}")
    return fields


def encode_fields(fields: list[tuple[int, int | bytes]]) -> bytes:
    out = bytearray()
    for number, value in fields:
        if isinstance(value, bytes):
            out += encode_varint(number << 3 | 2) + encode_varint(len(value)) + value
        else:
            out += encode_varint(number << 3) + encode_varint(value)
    return bytes(out)


@dataclass
class Control:
    """Decoded 0x04 control message. Unset fields are None."""

    erg_watts: int | None = None
    grade_percent: float | None = None
    cw: float | None = None
    crr: float | None = None
    gear_ratio: float | None = None
    bike_kg: float | None = None
    rider_kg: float | None = None
    gear_ratio_raw: int | None = None


def parse_control(payload: bytes) -> Control:
    top = parse_fields(payload)
    c = Control()
    if isinstance(top.get(3), int):
        c.erg_watts = top[3]
    if isinstance(top.get(4), bytes):
        sim = parse_fields(top[4])
        if isinstance(sim.get(2), int):
            c.grade_percent = zigzag_decode(sim[2]) / 100.0
        if isinstance(sim.get(3), int):
            c.cw = sim[3] / 10000.0
        if isinstance(sim.get(4), int):
            c.crr = sim[4] / 100000.0
    if isinstance(top.get(5), bytes):
        params = parse_fields(top[5])
        if isinstance(params.get(2), int):
            c.gear_ratio_raw = params[2]
            c.gear_ratio = params[2] / 10000.0
        if isinstance(params.get(4), int):
            c.bike_kg = params[4] / 100.0
        if isinstance(params.get(5), int):
            c.rider_kg = params[5] / 100.0
    return c


DO_DEV_INFO = 0
DO_CLIENT_SERVER_CONFIG = 16
DO_SIM_VIRT_GEAR_RATIO = 520


def get_request_id(message: bytes) -> int | None:
    if message[:1] != bytes([OP_STATUS]):
        return None
    value = parse_fields(message[1:]).get(1)
    return value if isinstance(value, int) else None


def get_response(object_id: int, page: bytes = b"") -> bytes:
    return bytes([OP_RESPONSE]) + encode_fields([(1, object_id), (2, page)])


def gear_response(ratio_raw: int) -> bytes:
    return get_response(DO_SIM_VIRT_GEAR_RATIO, encode_fields([(1, encode_fields([(8, ratio_raw)]))]))


def riding_data(power: int, cadence: int, bike_kmh: float, avg_power: int, wheel_kmh: float, real_ratio: float) -> bytes:
    """TrainerNotification: power, cadence, bike speed, averaged power, wheel speed, real gear ratio."""
    return bytes([OP_RIDING_DATA]) + encode_fields([
        (1, max(0, power)), (2, max(0, cadence)), (3, max(0, round(bike_kmh * 100))),
        (4, max(0, avg_power)), (5, max(0, round(wheel_kmh * 100))), (6, round(real_ratio * 10000)),
    ])


def describe(message: bytes) -> str:
    """Opcode plus a nested protobuf dump, for logging messages Zwift sends."""
    if not message:
        return ""
    if message.startswith(RIDE_ON):
        return "RideOn"

    def tree(buf: bytes, depth: int) -> str:
        try:
            pos, items = 0, []
            while pos < len(buf):
                tag, pos = decode_varint(buf, pos)
                number, wire = tag >> 3, tag & 7
                if wire == 0:
                    value, pos = decode_varint(buf, pos)
                    items.append(f"{number}:{value}")
                elif wire == 2:
                    length, pos = decode_varint(buf, pos)
                    chunk = buf[pos:pos + length]
                    pos += length
                    if pos > len(buf):
                        raise ValueError
                    inner = tree(chunk, depth + 1) if depth < 4 and chunk else None
                    items.append(f"{number}:{inner}" if inner else f"{number}:0x{chunk.hex()}")
                else:
                    raise ValueError
            return "{" + " ".join(items) + "}"
        except (ValueError, IndexError):
            return ""

    return f"op=0x{message[0]:02x} {tree(message[1:], 0) or '0x' + message[1:].hex()}"


def nearest_gear(ratio: float) -> int:
    return 1 + min(range(len(ZWIFT_GEARS)), key=lambda i: abs(ZWIFT_GEARS[i] - ratio))


@dataclass
class Reply:
    sync: list[bytes]
    async_: list[bytes]


def handshake_reply(message: bytes) -> Reply | None:
    """Fixed replies for handshake and info requests; None for control messages and unknowns."""
    if message.startswith(RIDE_ON):
        return Reply([RIDE_ON_SYNC_REPLY], list(RIDE_ON_ASYNC_REPLIES))
    if message[:1] == bytes([OP_DEVICE_INFO]):
        return Reply([DEVICE_INFO_REPLY], [])
    if get_request_id(message) == DO_DEV_INFO:
        return Reply([STATUS_0800_REPLY], [])
    return None
