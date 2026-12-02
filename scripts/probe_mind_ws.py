"""Read-only bench probe for TiVo local Mind WebSocket (port 1502, MAK-only).

Reads TIVO_HOST and TIVO_MAK from environment variables or the gitignored repo-root
.env file. Redacts the MAK from all output (including bodyAuthenticate, which TiVo
echoes back).

Usage:
    .venv/bin/python scripts/probe_mind_ws.py
    .venv/bin/python scripts/probe_mind_ws.py --host 192.168.42.83 --schema 14
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiohttp

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENV_FILE = REPO_ROOT / ".env"


def load_dotenv(path: Path) -> dict[str, str]:
    """Parse simple KEY=VALUE lines from a .env file."""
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


def redact(text: str, secret: str) -> str:
    """Replace any occurrence of the MAK before printing."""
    if secret and secret in text:
        return text.replace(secret, "<REDACTED_MAK>")
    return text


class MindWsClient:
    """Minimal read-only client for TiVo's local Mind RPC WebSocket (port 1502)."""

    def __init__(self, ws: aiohttp.ClientWebSocketResponse, schema: int = 17) -> None:
        self._ws = ws
        self.schema = schema
        self._rpc_id = 0
        self._session_id = random.randint(0x100000, 0x7FFFFFFF)

    def _build_frame(
        self,
        request_type: str,
        payload: dict[str, Any],
        *,
        schema: int | None = None,
        monitor: bool = False,
    ) -> tuple[int, str]:
        self._rpc_id += 1
        rpc_id = self._rpc_id
        body_id = str(payload.get("bodyId", ""))
        response_count = "multiple" if monitor else "single"
        eol = "\r\n"
        headers = (
            f"Type: request{eol}"
            f"RpcId: {rpc_id}{eol}"
            f"SchemaVersion: {schema if schema is not None else self.schema}{eol}"
            f"Content-Type: application/json{eol}"
            f"RequestType: {request_type}{eol}"
            f"ResponseCount: {response_count}{eol}"
            f"BodyId: {body_id}{eol}"
            f"X-ApplicationName: Quicksilver{eol}"
            f"X-ApplicationVersion: 1.2{eol}"
            f"X-ApplicationSessionId: 0x{self._session_id:x}{eol}"
        )
        body_obj = dict(payload)
        body_obj["type"] = request_type
        body = json.dumps(body_obj, separators=(",", ":"))
        header_bytes = len(headers.encode("utf-8")) + 2
        body_bytes = len(body.encode("utf-8"))
        frame = f"MRPC/2 {header_bytes} {body_bytes}{eol}{headers}{eol}{body}"
        return rpc_id, frame

    async def call(
        self,
        request_type: str,
        payload: dict[str, Any],
        *,
        schema: int | None = None,
        monitor: bool = False,
        wait_seconds: float = 10.0,
    ) -> tuple[dict[str, str], dict[str, Any]]:
        """Send one MRPC/2 request over the WebSocket and await its matching RpcId reply."""
        rpc_id, frame = self._build_frame(
            request_type, payload, schema=schema, monitor=monitor
        )
        await self._ws.send_str(frame)
        async with asyncio.timeout(wait_seconds):
            while True:
                msg = await self._ws.receive()
                if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING):
                    raise ConnectionError(f"WebSocket closed while waiting for {request_type}")
                if msg.type == aiohttp.WSMsgType.ERROR:
                    raise ConnectionError(f"WebSocket error: {self._ws.exception()}")
                raw = (
                    msg.data.decode("utf-8")
                    if msg.type == aiohttp.WSMsgType.BINARY
                    else str(msg.data)
                )
                head_raw, _, body_raw = raw.partition("\r\n\r\n")
                headers: dict[str, str] = {}
                for line in head_raw.splitlines()[1:]:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        headers[k.strip()] = v.strip()
                if headers.get("RpcId") == str(rpc_id):
                    return headers, json.loads(body_raw) if body_raw else {}


def _preview(obj: Any, mak: str, max_len: int = 900) -> str:
    text = redact(json.dumps(obj, indent=2), mak)
    if max_len > 0 and len(text) > max_len:
        return text[:max_len] + f"\n... ({len(text)} chars total)"
    return text


async def run_probe(
    host: str, port: int, mak: str, initial_schema: int, *, max_len: int = 900
) -> int:
    url = f"ws://{host}:{port}/"
    print(f"=== Connecting to {url} (subprotocol=com.tivo.mindrpc.2) ===")
    timeout = aiohttp.ClientTimeout(total=20)
    async with (
        aiohttp.ClientSession(timeout=timeout) as session,
        session.ws_connect(url, protocols=("com.tivo.mindrpc.2",)) as ws,
    ):
        print(f"  Connected! negotiated protocol={ws.protocol!r}")
        client = MindWsClient(ws, schema=initial_schema)

        # 1. Authenticate with MAK
        t0 = time.monotonic()
        _, auth_resp = await client.call(
            "bodyAuthenticate",
            {"credential": {"type": "makCredential", "key": mak}},
        )
        elapsed = time.monotonic() - t0
        status = auth_resp.get("status")
        device_ids = auth_resp.get("deviceId")
        print(f"  bodyAuthenticate ({elapsed:.2f}s): status={status!r} deviceId={device_ids!r}")
        if status != "success":
            safe = {k: v for k, v in auth_resp.items() if k != "credential"}
            print(f"  Auth failed: {_preview(safe, mak)}")
            return 1

        # 2. bodyConfigSearch (also checks schema version fallback & disk stats)
        t0 = time.monotonic()
        _, cfg_resp = await client.call("bodyConfigSearch", {"bodyId": "-"})
        if cfg_resp.get("type") == "error" and "schema" in json.dumps(cfg_resp).lower():
            print(f"  Schema {client.schema} rejected; falling back to 14")
            client.schema = 14
            _, cfg_resp = await client.call("bodyConfigSearch", {"bodyId": "-"})
        elapsed = time.monotonic() - t0
        print(f"\n=== bodyConfigSearch ({elapsed:.2f}s, schema={client.schema}) ===")
        body_id = ""
        if cfg_resp.get("bodyConfig"):
            bc = cfg_resp["bodyConfig"][0]
            body_id = bc.get("bodyId", "")
            summary = {
                k: bc.get(k)
                for k in (
                    "bodyId",
                    "friendlyName",
                    "softwareVersion",
                    "maxMindVersion",
                    "userDiskSize",
                    "userDiskUsed",
                    "tunerCount",
                    "isStandby",
                    "state",
                    "imageFetchingInfo",
                )
                if k in bc
            }
            print(_preview(summary, mak))
            print(f"  All bodyConfig keys: {sorted(bc.keys())}")
        else:
            print(_preview(cfg_resp, mak))

        if not body_id and isinstance(device_ids, list) and device_ids:
            first = device_ids[0]
            body_id = first.get("id", "") if isinstance(first, dict) else str(first)

        # 3. Read-only capability probes
        now = datetime.now(UTC)
        now_str = now.strftime("%Y-%m-%d %H:%M:%S")
        later_str = (now + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")

        probes: list[tuple[str, str, dict[str, Any], bool]] = [
            (
                "whatsOnSearch",
                "whatsOnSearch",
                {"bodyId": body_id},
                False,
            ),
            (
                "tunerStateEventRegister (first event)",
                "tunerStateEventRegister",
                {"bodyId": body_id},
                True,
            ),
            (
                "channelSearch (received OTA channels, first 5)",
                "channelSearch",
                {
                    "bodyId": body_id,
                    "isReceived": True,
                    "levelOfDetail": "medium",
                    "count": 5,
                },
                False,
            ),
            (
                "offerSearch (live guide right now, first 3)",
                "offerSearch",
                {
                    "bodyId": body_id,
                    "minEndTime": now_str,
                    "maxStartTime": later_str,
                    "levelOfDetail": "medium",
                    "count": 3,
                },
                False,
            ),
            (
                "gridRowSearch (guide grid right now, first 3)",
                "gridRowSearch",
                {
                    "bodyId": body_id,
                    "minEndTime": now_str,
                    "maxStartTime": later_str,
                    "orderBy": ["channelNumber"],
                    "rowCount": 3,
                    "levelOfDetail": "medium",
                },
                False,
            ),
            (
                "recordingSearch (inProgress)",
                "recordingSearch",
                {
                    "bodyId": body_id,
                    "state": ["inProgress"],
                    "levelOfDetail": "medium",
                    "count": 5,
                },
                False,
            ),
            (
                "recordingSearch (scheduled / To-Do, first 5)",
                "recordingSearch",
                {
                    "bodyId": body_id,
                    "state": ["scheduled"],
                    "levelOfDetail": "medium",
                    "count": 5,
                },
                False,
            ),
            (
                "recordingFolderItemSearch (My Shows top-level, first 5)",
                "recordingFolderItemSearch",
                {
                    "bodyId": body_id,
                    "flatten": False,
                    "levelOfDetail": "medium",
                    "count": 5,
                },
                False,
            ),
        ]

        for label, req_type, payload, monitor in probes:
            t0 = time.monotonic()
            print(f"\n=== {label} ===")
            try:
                _, resp = await client.call(req_type, payload, monitor=monitor, wait_seconds=8.0)
                elapsed = time.monotonic() - t0
                rtype = resp.get("type")
                print(f"  [{elapsed:.2f}s] response type={rtype!r}")
                print(_preview(resp, mak, max_len=max_len))
            except Exception as err:
                elapsed = time.monotonic() - t0
                print(f"  [{elapsed:.2f}s] ERROR: {type(err).__name__}: {redact(str(err), mak)}")

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only TiVo Mind WebSocket (1502) probe")
    parser.add_argument("--host", help="TiVo IP/hostname (default: TIVO_HOST in .env)")
    parser.add_argument("--port", type=int, default=1502, help="Mind WS port (default: 1502)")
    parser.add_argument("--schema", type=int, default=17, help="Initial SchemaVersion (default: 17)")
    parser.add_argument(
        "--max-len",
        type=int,
        default=900,
        help="Max chars per response preview (0 = unlimited)",
    )
    parser.add_argument("--env-file", type=Path, default=DEFAULT_ENV_FILE)
    args = parser.parse_args()

    dotenv = load_dotenv(args.env_file)
    host = args.host or os.environ.get("TIVO_HOST") or dotenv.get("TIVO_HOST", "")
    mak = os.environ.get("TIVO_MAK") or dotenv.get("TIVO_MAK", "")

    if not host or not mak:
        print("Need TIVO_HOST and TIVO_MAK in .env or environment.", file=sys.stderr)
        return 2

    return asyncio.run(run_probe(host, args.port, mak, args.schema, max_len=args.max_len))


if __name__ == "__main__":
    raise SystemExit(main())
