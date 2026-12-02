"""Bench probe for TiVo mDNS advertisements and port-31339 TCP behavior.

Default mode is passive (mDNS browse + read-only TCP listen + optional second-socket
contention check). Pass --cmd to send explicit commands (mutates on-screen state).

Usage:
    .venv/bin/python scripts/probe_tivo.py 192.168.42.83
    .venv/bin/python scripts/probe_tivo.py 192.168.42.83 --listen 10 --second-client
    .venv/bin/python scripts/probe_tivo.py 192.168.42.83 --cmd "TELEPORT LIVETV" --eol cr
"""

from __future__ import annotations

import argparse
import asyncio
import os
import time

from zeroconf import ServiceBrowser, ServiceListener, Zeroconf

MDNS_TYPES = [
    "_tivo-remote._tcp.local.",
    "_tivo-videos._tcp.local.",
    "_tivo-mindrpc._tcp.local.",
    "_tivo-device._tcp.local.",
]


class _MdnsCollector(ServiceListener):
    def __init__(self, zc: Zeroconf) -> None:
        self._zc = zc
        self.found: list[tuple[str, str]] = []

    def add_service(self, zc: Zeroconf, type_: str, name: str) -> None:
        self.found.append((type_, name))

    def update_service(self, zc: Zeroconf, type_: str, name: str) -> None:
        pass

    def remove_service(self, zc: Zeroconf, type_: str, name: str) -> None:
        pass


def browse_mdns(timeout: float) -> None:
    """Browse known TiVo mDNS service types and print raw info + TXT records."""
    print(f"=== mDNS browse ({timeout:.1f}s) ===")
    zc = Zeroconf()
    collector = _MdnsCollector(zc)
    browsers = [ServiceBrowser(zc, stype, collector) for stype in MDNS_TYPES]
    try:
        time.sleep(timeout)
        if not collector.found:
            print("  (no TiVo mDNS services discovered)")
            return
        for stype, name in collector.found:
            info = zc.get_service_info(stype, name, timeout=2000)
            if info is None:
                print(f"  {stype} {name}: <no service info>")
                continue
            addrs = info.parsed_addresses()
            props = {
                k.decode("utf-8", "replace"): (
                    v.decode("utf-8", "replace") if isinstance(v, bytes) else v
                )
                for k, v in info.properties.items()
            }
            print(f"  {stype}")
            print(f"    name:   {name}")
            print(f"    server: {info.server}  addrs={addrs}  port={info.port}")
            print(f"    txt:    {props}")
    finally:
        for browser in browsers:
            browser.cancel()
        zc.close()


async def read_chunks(
    reader: asyncio.StreamReader,
    duration: float,
    label: str,
) -> list[bytes]:
    """Read raw TCP chunks for up to `duration` seconds and print reprs with timestamps."""
    chunks: list[bytes] = []
    start = time.monotonic()
    deadline = start + duration
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            chunk = await asyncio.wait_for(reader.read(4096), timeout=remaining)
        except TimeoutError:
            break
        elapsed = time.monotonic() - start
        if not chunk:
            print(f"  [{label} +{elapsed:5.2f}s] <EOF>")
            break
        print(f"  [{label} +{elapsed:5.2f}s] RECV {chunk!r}")
        chunks.append(chunk)
    return chunks


async def probe_tcp(
    host: str,
    port: int,
    listen: float,
    second_client: bool,
    commands: list[str],
    eol: bytes,
    cmd_wait: float,
) -> None:
    """Connect to port 31339, observe initial bytes, and optionally probe contention or commands."""
    print(f"\n=== TCP {host}:{port} (passive listen {listen:.1f}s) ===")
    t0 = time.monotonic()
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=5.0
        )
    except Exception as err:
        print(f"  CONNECT FAILED ({type(err).__name__}: {err})")
        return

    print(f"  CONNECTED in {time.monotonic() - t0:.3f}s")
    try:
        initial = await read_chunks(reader, listen, "c1")
        if not initial:
            print(f"  (no bytes received in {listen:.1f}s)")

        if second_client:
            print("\n=== Second concurrent TCP client check ===")
            try:
                r2, w2 = await asyncio.wait_for(
                    asyncio.open_connection(host, port), timeout=3.0
                )
            except Exception as err:
                print(f"  c2 CONNECT FAILED ({type(err).__name__}: {err})")
            else:
                print("  c2 CONNECTED")
                try:
                    c2_chunks = await read_chunks(r2, 2.0, "c2")
                    if not c2_chunks:
                        print("  (c2 received no bytes in 2.0s)")
                finally:
                    w2.close()
                    await w2.wait_closed()
                # Check if c1 is still alive after c2 connected/closed.
                await read_chunks(reader, 1.0, "c1-after-c2")

        for cmd in commands:
            wire = cmd.encode("ascii") + eol
            print(f"\n  [c1] SEND {wire!r}")
            writer.write(wire)
            await writer.drain()
            await read_chunks(reader, cmd_wait, "c1")
    finally:
        writer.close()
        await writer.wait_closed()
        print("  c1 CLOSED")


def main() -> None:
    parser = argparse.ArgumentParser(description="Probe TiVo mDNS and port 31339.")
    parser.add_argument("host", nargs="?", default=os.environ.get("TIVO_HOST"))
    parser.add_argument("--port", type=int, default=31339)
    parser.add_argument("--no-mdns", action="store_true")
    parser.add_argument("--mdns-timeout", type=float, default=3.0)
    parser.add_argument("--listen", type=float, default=4.0)
    parser.add_argument("--second-client", action="store_true")
    parser.add_argument("--cmd", action="append", default=[], help="Command(s) to send")
    parser.add_argument(
        "--eol",
        choices=("cr", "crlf", "lf"),
        default="cr",
        help="Line ending for --cmd (default: cr)",
    )
    parser.add_argument("--cmd-wait", type=float, default=2.5)
    args = parser.parse_args()

    if not args.no_mdns:
        browse_mdns(args.mdns_timeout)

    if args.host:
        eol_map = {"cr": b"\r", "crlf": b"\r\n", "lf": b"\n"}
        asyncio.run(
            probe_tcp(
                host=args.host,
                port=args.port,
                listen=args.listen,
                second_client=args.second_client,
                commands=args.cmd,
                eol=eol_map[args.eol],
                cmd_wait=args.cmd_wait,
            )
        )


if __name__ == "__main__":
    main()
