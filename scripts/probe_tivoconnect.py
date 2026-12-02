"""Read-only bench probe for TiVoConnect (HTTPS port 443) and Mind port availability.

Reads TIVO_HOST and TIVO_MAK from environment variables or the gitignored repo-root
.env file (never prints the MAK).

Usage:
    .venv/bin/python scripts/probe_tivoconnect.py
    .venv/bin/python scripts/probe_tivoconnect.py --host 192.168.42.83 --items 10
    .venv/bin/python scripts/probe_tivoconnect.py --raw-xml
"""

from __future__ import annotations

import argparse
import os
import socket
import ssl
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENV_FILE = REPO_ROOT / ".env"


def load_dotenv(path: Path) -> dict[str, str]:
    """Parse simple KEY=VALUE lines from a .env file without extra dependencies."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key:
            values[key] = val
    return values


def _make_ssl_context(*, legacy: bool) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    if legacy:
        # TiVo Series 4 uses older cert/cipher parameters that OpenSSL 3 blocks
        # at its default security level, even though it negotiates TLS 1.2.
        if hasattr(ssl, "OP_LEGACY_SERVER_CONNECT"):
            ctx.options |= ssl.OP_LEGACY_SERVER_CONNECT
        ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
    return ctx


def probe_tls_443(host: str, port: int = 443) -> ssl.SSLContext | None:
    """Test TLS handshake profiles on port 443 and return the first working SSLContext."""
    print(f"=== TLS probe ({host}:{port}) ===")
    for label, legacy in (("default", False), ("legacy (SECLEVEL=0)", True)):
        ctx = _make_ssl_context(legacy=legacy)
        t0 = time.monotonic()
        try:
            with (
                socket.create_connection((host, port), timeout=5.0) as raw_sock,
                ctx.wrap_socket(raw_sock, server_hostname=host) as tls_sock,
            ):
                    elapsed = time.monotonic() - t0
                    version = tls_sock.version()
                    cipher = tls_sock.cipher()
                    print(
                        f"  [{label}] OK in {elapsed:.2f}s  "
                        f"version={version}  cipher={cipher}"
                    )
                    return ctx
        except OSError as err:
            elapsed = time.monotonic() - t0
            print(f"  [{label}] FAILED in {elapsed:.2f}s: {type(err).__name__}: {err}")
    return None


def probe_tcp_ports(host: str, ports: tuple[int, ...]) -> None:
    """Passive TCP connect check (no bytes sent) to see which TiVo ports listen."""
    print(f"\n=== Passive TCP port check ({host}) ===")
    for port in ports:
        t0 = time.monotonic()
        try:
            with socket.create_connection((host, port), timeout=2.0):
                elapsed = time.monotonic() - t0
                print(f"  port {port}: OPEN ({elapsed:.2f}s)")
        except TimeoutError:
            print(f"  port {port}: TIMEOUT")
        except OSError as err:
            print(f"  port {port}: CLOSED ({type(err).__name__}: {err.strerror or err})")


def _strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child_map(elem: ET.Element) -> dict[str, str]:
    result: dict[str, str] = {}
    for child in elem:
        name = _strip_ns(child.tag)
        text = (child.text or "").strip()
        if text:
            result[name] = text
    return result


def summarize_container(label: str, xml_text: str, *, show_raw: bool) -> None:
    """Print container details, item tags, and sample items from TiVoConnect XML."""
    print(f"\n=== {label} ===")
    if show_raw:
        print(xml_text)
        return

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as err:
        print(f"  XML parse error: {err}")
        print(f"  First 500 chars: {xml_text[:500]!r}")
        return

    print(f"  Root tag: {root.tag}")
    for child in root:
        tag = _strip_ns(child.tag)
        if tag == "Details":
            print(f"  Container Details: {_child_map(child)}")
        elif tag in {"ItemStart", "ItemCount"}:
            print(f"  {tag}: {(child.text or '').strip()}")

    items = [child for child in root if _strip_ns(child.tag) == "Item"]
    print(f"  Items returned: {len(items)}")

    all_detail_keys: set[str] = set()
    in_progress_titles: list[str] = []
    for idx, item in enumerate(items):
        details_elem = next(
            (c for c in item if _strip_ns(c.tag) == "Details"), None
        )
        links_elem = next((c for c in item if _strip_ns(c.tag) == "Links"), None)
        details = _child_map(details_elem) if details_elem is not None else {}
        all_detail_keys.update(details.keys())
        if details.get("InProgress", "").lower() == "yes":
            in_progress_titles.append(details.get("Title", "<untitled>"))

        if idx < 5:
            link_names = (
                [_strip_ns(c.tag) for c in links_elem] if links_elem is not None else []
            )
            interesting = {
                k: v
                for k, v in details.items()
                if k
                in {
                    "ContentType",
                    "SourceFormat",
                    "Title",
                    "EpisodeTitle",
                    "SourceChannel",
                    "SourceStation",
                    "InProgress",
                    "Duration",
                    "CaptureDate",
                    "TotalItems",
                    "CopyProtected",
                    "HighDefinition",
                    "EpisodeNumber",
                    "Description",
                }
            }
            print(f"  Item[{idx}]: {interesting}  links={link_names}")

    if all_detail_keys:
        print(f"  All <Details> tags seen: {sorted(all_detail_keys)}")
    if in_progress_titles:
        print(f"  In-progress recordings: {in_progress_titles}")


def probe_tivoconnect(
    host: str,
    mak: str,
    ssl_ctx: ssl.SSLContext,
    *,
    item_count: int,
    show_raw: bool,
) -> None:
    """Query root and NowPlaying TiVoConnect endpoints using HTTP Digest auth."""
    auth = httpx.DigestAuth("tivo", mak)
    base = f"https://{host}/TiVoConnect"
    queries = [
        ("Root container (/)", {"Command": "QueryContainer", "Container": "/"}),
        (
            f"NowPlaying top-level (ItemCount={item_count})",
            {
                "Command": "QueryContainer",
                "Container": "/NowPlaying",
                "ItemCount": str(item_count),
            },
        ),
        (
            f"NowPlaying recursive (Recurse=Yes, ItemCount={item_count})",
            {
                "Command": "QueryContainer",
                "Container": "/NowPlaying",
                "Recurse": "Yes",
                "ItemCount": str(item_count),
            },
        ),
    ]

    with httpx.Client(auth=auth, verify=ssl_ctx, timeout=15.0) as client:
        for label, params in queries:
            t0 = time.monotonic()
            try:
                resp = client.get(base, params=params)
            except httpx.HTTPError as err:
                print(f"\n=== {label} ===")
                print(f"  HTTP error: {type(err).__name__}: {err}")
                continue
            elapsed = time.monotonic() - t0
            print(
                f"\n[GET {resp.url.path}?{resp.url.query.decode()}] "
                f"HTTP {resp.status_code} ({len(resp.content)} bytes, {elapsed:.2f}s)"
            )
            if resp.status_code != 200:
                print(f"  WWW-Authenticate: {resp.headers.get('www-authenticate')}")
                print(f"  Body snippet: {resp.text[:300]!r}")
                continue
            summarize_container(label, resp.text, show_raw=show_raw)


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only TiVoConnect & port probe")
    parser.add_argument("--host", help="TiVo IP or hostname (default: TIVO_HOST in .env)")
    parser.add_argument(
        "--env-file",
        type=Path,
        default=DEFAULT_ENV_FILE,
        help="Path to .env file containing TIVO_HOST and TIVO_MAK",
    )
    parser.add_argument(
        "--items",
        type=int,
        default=10,
        help="ItemCount to request from /NowPlaying (default: 10)",
    )
    parser.add_argument(
        "--raw-xml",
        action="store_true",
        help="Print raw XML responses instead of summarized fields",
    )
    args = parser.parse_args()

    dotenv = load_dotenv(args.env_file)
    host = args.host or os.environ.get("TIVO_HOST") or dotenv.get("TIVO_HOST", "")
    mak = os.environ.get("TIVO_MAK") or dotenv.get("TIVO_MAK", "")

    if not host:
        print("Missing TIVO_HOST (pass --host or set TIVO_HOST in .env)", file=sys.stderr)
        return 2

    probe_tcp_ports(host, (443, 1413, 1502))
    ssl_ctx = probe_tls_443(host)
    if ssl_ctx is None:
        print("\nCould not negotiate TLS on port 443.", file=sys.stderr)
        return 1

    if not mak:
        print(
            "\nTIVO_MAK is empty — skipped authenticated TiVoConnect queries. "
            f"Add TIVO_MAK=<10-digit-mak> to {args.env_file} and re-run.",
            file=sys.stderr,
        )
        return 0

    probe_tivoconnect(
        host,
        mak,
        ssl_ctx,
        item_count=args.items,
        show_raw=args.raw_xml,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
