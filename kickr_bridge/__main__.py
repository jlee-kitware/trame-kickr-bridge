from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from . import mdns
from .bridge import Bridge, Config


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="kickr-bridge", description="Zwift virtual shifting for a DirCon KICKR")
    p.add_argument("--kickr", help="trainer address host[:port]; discovered over mDNS when omitted")
    p.add_argument("--listen-port", type=int, default=36866)
    p.add_argument("--name", default="KICKR BRIDGE", help="name Zwift shows in pairing")
    p.add_argument("--chainring", type=int, default=34, help="teeth on the chainring used with the cog")
    p.add_argument("--cog", type=int, default=14)
    p.add_argument("--wheel-mm", type=float, default=2096.0)
    p.add_argument("--passthrough", action="store_true", help="forward everything unchanged (logging proxy)")
    p.add_argument("--log-frames", action="store_true", help="log every DirCon frame")
    p.add_argument("--zwift-log", metavar="FILE", help="append every message Zwift sends to this file")
    p.add_argument("--no-advertise", action="store_true")
    p.add_argument("--discover", action="store_true", help="list DirCon devices and exit")
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args(argv)


async def resolve_kickr(args: argparse.Namespace) -> tuple[str, int]:
    if args.kickr:
        host, _, port = args.kickr.partition(":")
        return host, int(port or 36866)
    devices = await mdns.discover(exclude=args.name)
    if not devices:
        sys.exit("no DirCon trainer found; pass --kickr host[:port]")
    name, host, port = devices[0]
    logging.info("using %s at %s:%d", name, host, port)
    return host, port


async def amain(args: argparse.Namespace) -> None:
    if args.discover:
        for name, host, port in await mdns.discover():
            print(f"{name}\t{host}:{port}")
        return
    host, port = await resolve_kickr(args)
    cfg = Config(
        kickr_host=host, kickr_port=port, listen_port=args.listen_port, name=args.name,
        chainring=args.chainring, cog=args.cog, wheel_mm=args.wheel_mm,
        passthrough=args.passthrough, log_frames=args.log_frames, zwift_log=args.zwift_log,
    )
    bridge = Bridge(cfg)
    await bridge.start()
    advertiser = None
    if not args.no_advertise:
        advertiser = mdns.Advertiser(cfg.name, bridge.port, mdns.local_ip_towards(host), bridge.exposed_services())
        await advertiser.start()
    try:
        await bridge.kickr.closed.wait()
        logging.error("lost connection to the trainer")
    finally:
        if advertiser:
            await advertiser.stop()
        await bridge.stop()


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(asctime)s %(name)s %(message)s")
    try:
        asyncio.run(amain(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
