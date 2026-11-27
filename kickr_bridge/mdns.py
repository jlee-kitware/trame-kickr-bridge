"""DirCon advertising and discovery over mDNS."""

from __future__ import annotations

import asyncio
import hashlib
import socket
import uuid

from zeroconf import IPVersion, ServiceStateChange
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf

SERVICE_TYPE = "_wahoo-fitness-tnp._tcp.local."


def local_ip_towards(host: str) -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((host, 9))
        return s.getsockname()[0]


def fake_identity(name: str) -> tuple[str, str]:
    digest = hashlib.sha1(name.encode()).digest()
    mac = ":".join(f"{b:02X}" for b in (bytes([0x02]) + digest[:5]))
    serial = str(int.from_bytes(digest[5:10], "big"))[:11]
    return mac, serial


class Advertiser:
    def __init__(self, name: str, port: int, address: str, services: list[uuid.UUID]):
        mac, serial = fake_identity(name)
        self.info = AsyncServiceInfo(
            SERVICE_TYPE,
            f"{name}.{SERVICE_TYPE}",
            port=port,
            addresses=[socket.inet_aton(address)],
            properties={
                "ble-service-uuids": ",".join(str(u) for u in services),
                "mac-address": mac,
                "serial-number": serial,
            },
            server=f"{name.replace(' ', '-')}.local.",
        )
        self.zc: AsyncZeroconf | None = None

    async def start(self) -> None:
        self.zc = AsyncZeroconf(ip_version=IPVersion.V4Only)
        await self.zc.async_register_service(self.info)

    async def stop(self) -> None:
        if self.zc:
            await self.zc.async_unregister_service(self.info)
            await self.zc.async_close()


async def discover(timeout: float = 4.0, exclude: str | None = None) -> list[tuple[str, str, int]]:
    """Return (name, address, port) for each DirCon device found."""
    zc = AsyncZeroconf(ip_version=IPVersion.V4Only)
    names: set[str] = set()

    def on_change(zeroconf, service_type, name, state_change):
        if state_change is ServiceStateChange.Added:
            names.add(name)

    browser = AsyncServiceBrowser(zc.zeroconf, [SERVICE_TYPE], handlers=[on_change])
    await asyncio.sleep(timeout)
    found = []
    for name in sorted(names):
        if exclude and name.startswith(exclude):
            continue
        info = AsyncServiceInfo(SERVICE_TYPE, name)
        if await info.async_request(zc.zeroconf, 2000) and info.parsed_addresses():
            found.append((name.removesuffix("." + SERVICE_TYPE), info.parsed_addresses()[0], info.port))
    await browser.async_cancel()
    await zc.async_close()
    return found
