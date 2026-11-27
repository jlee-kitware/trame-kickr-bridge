"""DirCon advertising and discovery over mDNS.

On Windows with Bonjour installed, mDNSResponder owns UDP 5353 on each interface and
python-zeroconf never sees replies, so Bonjour's dns-sd tool is used instead.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import shutil
import socket
import sys
import uuid

from zeroconf import IPVersion, ServiceStateChange
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf

SERVICE_TYPE = "_wahoo-fitness-tnp._tcp.local."
DNS_SD_TYPE = "_wahoo-fitness-tnp._tcp"
ADVERTISED_SHORT_UUIDS = {0x1818, 0x1826, 0x1816, 0x180D}

_BROWSE_ADD = re.compile(r"\sAdd\s+\d+\s+\d+\s+\S+\s+_wahoo-fitness-tnp\._tcp\.\s+(.+?)\s*$")
_REACHED = re.compile(r"can be reached at (\S+?)\.?:(\d+)")
_ADDR_ADD = re.compile(r"\sAdd\s+\d+\s+\d+\s+\S+\s+(\d+\.\d+\.\d+\.\d+)")


def dns_sd_path() -> str | None:
    return shutil.which("dns-sd") if sys.platform == "win32" else None


def local_ip_towards(host: str) -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((host, 9))
        return s.getsockname()[0]


def fake_identity(name: str) -> tuple[str, str]:
    digest = hashlib.sha1(name.encode()).digest()
    mac = "-".join(f"{b:02X}" for b in (bytes([0x02]) + digest[:5]))
    serial = str(int.from_bytes(digest[5:10], "big"))[:9]
    return mac, serial


def service_uuid_list(services: list[uuid.UUID]) -> str:
    items = []
    for u in services:
        short = int(str(u)[4:8], 16)
        if str(u).endswith("-0000-1000-8000-00805f9b34fb") and short in ADVERTISED_SHORT_UUIDS:
            items.append(f"0x{short:04X}")
        elif not str(u).endswith("-0000-1000-8000-00805f9b34fb") and not str(u).startswith("a026"):
            items.append(str(u))
    return ",".join(items)


def txt_records(name: str, services: list[uuid.UUID]) -> dict[str, str]:
    mac, serial = fake_identity(name)
    return {"serial-number": serial, "mac-address": mac, "ble-service-uuids": service_uuid_list(services)}


def parse_browse(output: str) -> list[str]:
    return list(dict.fromkeys(m.group(1) for m in map(_BROWSE_ADD.search, output.splitlines()) if m))


def parse_lookup(output: str) -> tuple[str, int] | None:
    m = _REACHED.search(output)
    return (m.group(1), int(m.group(2))) if m else None


def parse_address(output: str) -> str | None:
    m = _ADDR_ADD.search(output)
    return m.group(1) if m else None


async def _dns_sd(*args: str, seconds: float) -> str:
    proc = await asyncio.create_subprocess_exec(dns_sd_path(), *args, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.DEVNULL)
    chunks: list[bytes] = []

    async def read():
        while line := await proc.stdout.readline():
            chunks.append(line)

    try:
        await asyncio.wait_for(read(), seconds)
    except asyncio.TimeoutError:
        pass
    finally:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
    return b"".join(chunks).decode(errors="replace")


class Advertiser:
    def __init__(self, name: str, port: int, address: str, services: list[uuid.UUID]):
        self.name, self.port, self.address = name, port, address
        self.txt = txt_records(name, services)
        self.zc: AsyncZeroconf | None = None
        self.info: AsyncServiceInfo | None = None
        self.proc: asyncio.subprocess.Process | None = None

    async def start(self) -> None:
        if dns_sd_path():
            args = ["-R", self.name, DNS_SD_TYPE, "local", str(self.port)] + [f"{k}={v}" for k, v in self.txt.items()]
            self.proc = await asyncio.create_subprocess_exec(dns_sd_path(), *args, stdout=asyncio.subprocess.DEVNULL,
                                                             stderr=asyncio.subprocess.DEVNULL)
            return
        self.info = AsyncServiceInfo(
            SERVICE_TYPE, f"{self.name}.{SERVICE_TYPE}", port=self.port,
            addresses=[socket.inet_aton(self.address)], properties=self.txt,
            server=f"{self.name.replace(' ', '-')}.local.",
        )
        self.zc = AsyncZeroconf(ip_version=IPVersion.V4Only)
        await self.zc.async_register_service(self.info)

    async def stop(self) -> None:
        if self.proc and self.proc.returncode is None:
            self.proc.kill()
            await self.proc.wait()
        if self.zc:
            await self.zc.async_unregister_service(self.info)
            await self.zc.async_close()


async def _discover_dns_sd(timeout: float) -> list[tuple[str, str, int]]:
    found = []
    for name in parse_browse(await _dns_sd("-B", DNS_SD_TYPE, seconds=timeout)):
        target = parse_lookup(await _dns_sd("-L", name, DNS_SD_TYPE, "local", seconds=2.0))
        if not target:
            continue
        host, port = target
        address = parse_address(await _dns_sd("-G", "v4", host, seconds=2.0))
        if address:
            found.append((name, address, port))
    return found


async def _discover_zeroconf(timeout: float) -> list[tuple[str, str, int]]:
    zc = AsyncZeroconf(ip_version=IPVersion.V4Only)
    names: set[str] = set()

    def on_change(zeroconf, service_type, name, state_change):
        if state_change is ServiceStateChange.Added:
            names.add(name)

    browser = AsyncServiceBrowser(zc.zeroconf, [SERVICE_TYPE], handlers=[on_change])
    await asyncio.sleep(timeout)
    found = []
    for name in sorted(names):
        info = AsyncServiceInfo(SERVICE_TYPE, name)
        if await info.async_request(zc.zeroconf, 2000) and info.parsed_addresses():
            found.append((name.removesuffix("." + SERVICE_TYPE), info.parsed_addresses()[0], info.port))
    await browser.async_cancel()
    await zc.async_close()
    return found


async def discover(timeout: float = 4.0, exclude: str | None = None) -> list[tuple[str, str, int]]:
    """Return (name, address, port) for each DirCon device found."""
    found = await (_discover_dns_sd(timeout) if dns_sd_path() else _discover_zeroconf(timeout))
    return [d for d in found if not (exclude and d[0].startswith(exclude))]
