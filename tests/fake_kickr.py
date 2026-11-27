from __future__ import annotations

import struct
import uuid

from kickr_bridge import kickr
from kickr_bridge.dircon import DirConError, DirConServer, Prop, Resp, ServerSession, short_uuid

CP_FEATURE = short_uuid(0x2A65)


class FakeKickr:
    """DirCon trainer with a Cycling Power service and the Wahoo control characteristic."""

    def __init__(self):
        self.control_writes: list[bytes] = []
        self.server = DirConServer(self)
        self.port = 0

    async def start(self) -> int:
        self.port = await self.server.start("127.0.0.1", 0)
        return self.port

    def services(self):
        return [kickr.CYCLING_POWER]

    def characteristics(self, service: uuid.UUID):
        if service != kickr.CYCLING_POWER:
            raise DirConError(Resp.SERVICE_NOT_FOUND)
        return [
            (kickr.CP_MEASUREMENT, int(Prop.NOTIFY)),
            (CP_FEATURE, int(Prop.READ)),
            (kickr.WAHOO_CONTROL, int(Prop.WRITE | Prop.NOTIFY)),
        ]

    async def read(self, session: ServerSession, char: uuid.UUID) -> bytes:
        if char == CP_FEATURE:
            return struct.pack("<I", 0x0C)
        raise DirConError(Resp.OPERATION_NOT_SUPPORTED)

    async def write(self, session: ServerSession, char: uuid.UUID, data: bytes) -> bytes:
        if char != kickr.WAHOO_CONTROL:
            raise DirConError(Resp.OPERATION_NOT_SUPPORTED)
        self.control_writes.append(data)
        session.notify(kickr.WAHOO_CONTROL, bytes([0x01, data[0], 0x01]))
        return b""

    async def set_notify(self, session: ServerSession, char: uuid.UUID, enable: bool) -> None:
        (session.subscribed.add if enable else session.subscribed.discard)(char)

    def session_closed(self, session: ServerSession) -> None:
        pass

    def send_power(self, watts: int, crank_revs: int, crank_time: int, wheel_revs: int, wheel_time: int) -> None:
        data = struct.pack("<HhIHHH", 0x30, watts, wheel_revs, wheel_time, crank_revs, crank_time)
        self.server.notify_all(kickr.CP_MEASUREMENT, data)
