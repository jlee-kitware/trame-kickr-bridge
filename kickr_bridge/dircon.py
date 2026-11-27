"""Wahoo Direct Connect (DirCon): GATT operations framed over TCP."""

from __future__ import annotations

import asyncio
import logging
import struct
import uuid
from dataclasses import dataclass, field
from enum import IntEnum, IntFlag
from typing import Callable, Protocol

log = logging.getLogger(__name__)

HEADER = struct.Struct(">BBBBH")
UUID_LEN = 16
BASE_UUID_SUFFIX = "-0000-1000-8000-00805f9b34fb"


class Msg(IntEnum):
    DISCOVER_SERVICES = 0x01
    DISCOVER_CHARACTERISTICS = 0x02
    READ = 0x03
    WRITE = 0x04
    ENABLE_NOTIFICATIONS = 0x05
    NOTIFICATION = 0x06
    UNKNOWN_07 = 0x07
    ERROR = 0xFF


class Resp(IntEnum):
    SUCCESS = 0x00
    UNKNOWN_MESSAGE = 0x01
    UNEXPECTED_ERROR = 0x02
    SERVICE_NOT_FOUND = 0x03
    CHARACTERISTIC_NOT_FOUND = 0x04
    OPERATION_NOT_SUPPORTED = 0x05
    WRITE_FAILED = 0x06
    UNKNOWN_PROTOCOL = 0x07


class Prop(IntFlag):
    READ = 0x01
    WRITE = 0x02
    NOTIFY = 0x04
    INDICATE = 0x08


def short_uuid(n: int) -> uuid.UUID:
    return uuid.UUID(f"0000{n:04x}{BASE_UUID_SUFFIX}")


class DirConError(Exception):
    def __init__(self, resp: int, msg: str = ""):
        super().__init__(f"DirCon response {resp:#04x} {msg}".strip())
        self.resp = resp


@dataclass
class Packet:
    msg_id: int
    seq: int = 0
    payload: bytes = b""
    resp: int = Resp.SUCCESS
    version: int = 1

    def encode(self) -> bytes:
        return HEADER.pack(self.version, self.msg_id, self.seq, self.resp, len(self.payload)) + self.payload

    def __str__(self) -> str:
        name = Msg(self.msg_id).name if self.msg_id in Msg._value2member_map_ else f"{self.msg_id:#04x}"
        return f"{name} seq={self.seq} resp={self.resp} {self.payload.hex()}"


async def read_packet(reader: asyncio.StreamReader) -> Packet:
    version, msg_id, seq, resp, length = HEADER.unpack(await reader.readexactly(HEADER.size))
    payload = await reader.readexactly(length) if length else b""
    return Packet(msg_id, seq, payload, resp, version)


def take_uuid(payload: bytes) -> tuple[uuid.UUID, bytes]:
    if len(payload) < UUID_LEN:
        raise DirConError(Resp.UNEXPECTED_ERROR, "payload shorter than a UUID")
    return uuid.UUID(bytes=payload[:UUID_LEN]), payload[UUID_LEN:]


def encode_uuids(uuids: list[uuid.UUID]) -> bytes:
    return b"".join(u.bytes for u in uuids)


def decode_uuids(payload: bytes) -> list[uuid.UUID]:
    return [uuid.UUID(bytes=payload[i : i + UUID_LEN]) for i in range(0, len(payload), UUID_LEN)]


def encode_characteristics(service: uuid.UUID, chars: list[tuple[uuid.UUID, int]]) -> bytes:
    return service.bytes + b"".join(u.bytes + bytes([props]) for u, props in chars)


def decode_characteristics(payload: bytes) -> tuple[uuid.UUID, list[tuple[uuid.UUID, int]]]:
    service, rest = take_uuid(payload)
    step = UUID_LEN + 1
    chars = [(uuid.UUID(bytes=rest[i : i + UUID_LEN]), rest[i + UUID_LEN]) for i in range(0, len(rest) - step + 1, step)]
    return service, chars


NotificationHandler = Callable[[uuid.UUID, bytes], None]


class DirConClient:
    """Client side of a DirCon link, used to talk to the real trainer."""

    def __init__(self, host: str, port: int, on_notification: NotificationHandler, timeout: float = 3.0):
        self.host, self.port = host, port
        self.on_notification = on_notification
        self.timeout = timeout
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._lock = asyncio.Lock()
        self._pending: asyncio.Future[Packet] | None = None
        self._seq = 0
        self._task: asyncio.Task | None = None
        self.closed = asyncio.Event()

    async def connect(self) -> None:
        self._reader, self._writer = await asyncio.open_connection(self.host, self.port)
        self.closed.clear()
        self._task = asyncio.create_task(self._read_loop())

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
        if self._writer:
            self._writer.close()
        self.closed.set()

    async def _read_loop(self) -> None:
        try:
            while True:
                pkt = await read_packet(self._reader)
                if pkt.msg_id == Msg.NOTIFICATION:
                    char, data = take_uuid(pkt.payload)
                    self.on_notification(char, data)
                elif self._pending and not self._pending.done():
                    self._pending.set_result(pkt)
                else:
                    log.warning("unexpected packet from trainer: %s", pkt)
        except (asyncio.IncompleteReadError, ConnectionError) as exc:
            log.warning("trainer connection closed: %s", exc)
        finally:
            if self._pending and not self._pending.done():
                self._pending.set_exception(ConnectionError("trainer connection closed"))
            self.closed.set()

    async def request(self, msg_id: int, payload: bytes = b"") -> Packet:
        async with self._lock:
            self._seq = (self._seq + 1) & 0xFF
            self._pending = asyncio.get_running_loop().create_future()
            self._writer.write(Packet(msg_id, self._seq, payload).encode())
            await self._writer.drain()
            pkt = await asyncio.wait_for(self._pending, self.timeout)
        if pkt.resp != Resp.SUCCESS:
            raise DirConError(pkt.resp, Msg(msg_id).name)
        return pkt

    async def discover_services(self) -> list[uuid.UUID]:
        return decode_uuids((await self.request(Msg.DISCOVER_SERVICES)).payload)

    async def discover_characteristics(self, service: uuid.UUID) -> list[tuple[uuid.UUID, int]]:
        return decode_characteristics((await self.request(Msg.DISCOVER_CHARACTERISTICS, service.bytes)).payload)[1]

    async def read(self, char: uuid.UUID) -> bytes:
        return take_uuid((await self.request(Msg.READ, char.bytes)).payload)[1]

    async def write(self, char: uuid.UUID, data: bytes) -> bytes:
        return take_uuid((await self.request(Msg.WRITE, char.bytes + data)).payload)[1]

    async def enable_notifications(self, char: uuid.UUID, enable: bool = True) -> None:
        await self.request(Msg.ENABLE_NOTIFICATIONS, char.bytes + bytes([1 if enable else 0]))


class GattProvider(Protocol):
    """What a DirCon server exposes. Raise DirConError to answer with an error code."""

    def services(self) -> list[uuid.UUID]: ...
    def characteristics(self, service: uuid.UUID) -> list[tuple[uuid.UUID, int]]: ...
    async def read(self, session: "ServerSession", char: uuid.UUID) -> bytes: ...
    async def write(self, session: "ServerSession", char: uuid.UUID, data: bytes) -> bytes: ...
    async def set_notify(self, session: "ServerSession", char: uuid.UUID, enable: bool) -> None: ...
    def session_closed(self, session: "ServerSession") -> None: ...


@dataclass(eq=False)
class ServerSession:
    writer: asyncio.StreamWriter
    peer: str
    subscribed: set[uuid.UUID] = field(default_factory=set)

    def notify(self, char: uuid.UUID, data: bytes) -> None:
        if self.writer.is_closing():
            return
        self.writer.write(Packet(Msg.NOTIFICATION, 0, char.bytes + data).encode())


class DirConServer:
    """Server side of a DirCon link, the face the bridge shows to Zwift."""

    def __init__(self, gatt: GattProvider, on_packet: Callable[[str, Packet], None] | None = None):
        self.gatt = gatt
        self.on_packet = on_packet
        self.sessions: set[ServerSession] = set()
        self._server: asyncio.Server | None = None

    async def start(self, host: str, port: int) -> int:
        self._server = await asyncio.start_server(self._handle, host, port)
        return self._server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()
        for s in list(self.sessions):
            s.writer.close()

    def notify_all(self, char: uuid.UUID, data: bytes) -> None:
        for s in self.sessions:
            if char in s.subscribed:
                s.notify(char, data)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = "%s:%s" % writer.get_extra_info("peername")[:2]
        session = ServerSession(writer, peer)
        self.sessions.add(session)
        log.info("client connected: %s", peer)
        try:
            while True:
                pkt = await read_packet(reader)
                if self.on_packet:
                    self.on_packet("rx", pkt)
                reply = await self._dispatch(session, pkt)
                if self.on_packet:
                    self.on_packet("tx", reply)
                writer.write(reply.encode())
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            self.sessions.discard(session)
            self.gatt.session_closed(session)
            writer.close()
            log.info("client disconnected: %s", peer)

    async def _dispatch(self, session: ServerSession, pkt: Packet) -> Packet:
        try:
            payload = await self._payload(session, pkt)
            return Packet(pkt.msg_id, pkt.seq, payload)
        except DirConError as exc:
            return Packet(pkt.msg_id, pkt.seq, b"", exc.resp)
        except Exception:
            log.exception("error handling %s", pkt)
            return Packet(pkt.msg_id, pkt.seq, b"", Resp.UNEXPECTED_ERROR)

    async def _payload(self, session: ServerSession, pkt: Packet) -> bytes:
        match pkt.msg_id:
            case Msg.DISCOVER_SERVICES:
                return encode_uuids(self.gatt.services())
            case Msg.DISCOVER_CHARACTERISTICS:
                service, _ = take_uuid(pkt.payload)
                return encode_characteristics(service, self.gatt.characteristics(service))
            case Msg.READ:
                char, _ = take_uuid(pkt.payload)
                return char.bytes + await self.gatt.read(session, char)
            case Msg.WRITE:
                char, data = take_uuid(pkt.payload)
                return char.bytes + await self.gatt.write(session, char, data)
            case Msg.ENABLE_NOTIFICATIONS:
                char, flag = take_uuid(pkt.payload)
                await self.gatt.set_notify(session, char, bool(flag[:1] != b"\x00"))
                return char.bytes
            case Msg.UNKNOWN_07:
                return b""
        raise DirConError(Resp.UNKNOWN_MESSAGE)
