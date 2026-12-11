"""Persistent async WebSocket client for TiVo's local Mind RPC (port 1502).

Speaks MRPC/2 over plain LAN WebSocket (`Sec-WebSocket-Protocol: com.tivo.mindrpc.2`)
using only the 10-digit Media Access Key (MAK) via `bodyAuthenticate`, with no
client certificate. Designed as a fail-open enrichment layer alongside port 31339.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import aiohttp

from .channel import normalize_channel
from .const import DEFAULT_MIND_PORT

_LOGGER = logging.getLogger(__name__)

MIND_WS_SUBPROTOCOL = "com.tivo.mindrpc.2"
MIND_SCHEMA_DEFAULT = 17
MIND_SCHEMA_FALLBACK = 14
# bodyConfig carries maxMindVersion only when asked at schema 19 or later (17 and 18
# leave it out); a Series 4 Premiere answers 25 there, and refuses 26 and up.
MIND_SCHEMA_VERSION_QUERY = 19

type MindStateCallback = Callable[[MindState], None]


class TivoMindError(Exception):
    """Base error for TiVo Mind WebSocket operations."""


class TivoMindAuthError(TivoMindError):
    """Raised when bodyAuthenticate rejects the MAK."""


class TivoMindConnectionError(TivoMindError):
    """Raised when connecting to or communicating over port 1502 fails."""


class TivoMindUnsupportedError(TivoMindConnectionError):
    """Raised when port 1502 refuses the connection or isn't a Mind WebSocket.

    Only meaningful when the box is otherwise reachable (e.g. port 31339 just
    answered): then it means the box doesn't offer the Mind service.
    """


class TivoMindCommandError(TivoMindError):
    """Raised when the TiVo returns an MRPC/2 error response."""

    def __init__(self, code: str, text: str) -> None:
        super().__init__(text or code)
        self.code = code
        self.text = text


@dataclass(frozen=True)
class MindChannel:
    """OTA/cable channel returned by channelSearch or gridRowSearch."""

    channel: str
    raw_channel: str
    call_sign: str
    affiliate: str | None = None
    station_id: str | None = None
    channel_id: str | None = None
    is_digital: bool = True
    is_hdtv: bool = False
    is_favorite: bool = False
    is_hidden: bool = False
    logo_index: int | None = None


@dataclass(frozen=True)
class MindProgram:
    """Program metadata from a live tuner offer, grid row, or recording."""

    title: str
    subtitle: str | None = None
    description: str | None = None
    start_time: str | None = None
    duration: int | None = None
    channel: str | None = None
    call_sign: str | None = None
    offer_id: str | None = None
    collection_id: str | None = None
    content_id: str | None = None
    image_url: str | None = None


@dataclass(frozen=True)
class MindTunerState:
    """Single tuner snapshot from tunerStateEvent."""

    tuner_id: str
    channel: str | None = None
    call_sign: str | None = None
    program: MindProgram | None = None


@dataclass(frozen=True)
class MindRecording:
    """In-progress, scheduled, or completed recording metadata."""

    recording_id: str
    title: str
    subtitle: str | None = None
    description: str | None = None
    channel: str | None = None
    call_sign: str | None = None
    state: str | None = None
    start_time: str | None = None
    end_time: str | None = None
    duration: int | None = None
    percent_watched: int | None = None
    collection_id: str | None = None
    image_url: str | None = None


@dataclass(frozen=True)
class MindFolderItem:
    """Folder or single-recording entry from recordingFolderItemSearch."""

    folder_item_id: str
    title: str
    child_recording_id: str | None = None
    folder_type: str | None = None
    item_count: int = 0
    new_items: int = 0
    percent_watched: int | None = None
    start_time: str | None = None
    collection_id: str | None = None
    is_suggestion: bool = False

    @property
    def is_folder(self) -> bool:
        """Return True when this entry represents a folder with child items."""
        return self.folder_type is not None and self.item_count > 0


@dataclass(frozen=True)
class MindPlaybackInfo:
    """Playback transport cursor and speed from videoPlaybackInfoEvent."""

    begin_ms: int
    end_ms: int
    position_ms: int
    speed: int
    updated_at: datetime


def mind_error_kind(err: BaseException) -> str:
    """Classify a Mind connection failure for diagnostics (never includes the host)."""
    if isinstance(err, TivoMindAuthError):
        return "auth_rejected"
    if isinstance(err, TivoMindUnsupportedError):
        return "unsupported"
    if isinstance(err, aiohttp.WSServerHandshakeError):
        return "handshake_failed"
    if isinstance(err, ConnectionRefusedError) or (
        isinstance(err, aiohttp.ClientConnectorError)
        and isinstance(err.os_error, ConnectionRefusedError)
    ):
        return "refused"
    if isinstance(err, TimeoutError):
        return "timeout"
    if isinstance(err, TivoMindCommandError):
        return "command_error"
    if err.__cause__ is not None and err.__cause__ is not err:
        return mind_error_kind(err.__cause__)
    return "connection_error"


@dataclass(frozen=True)
class MindState:
    """Snapshot of all Mind WebSocket enrichment state for a TiVo DVR."""

    connected: bool = False
    body_id: str | None = None
    software_version: str | None = None
    disk_used_kb: int | None = None
    disk_size_kb: int | None = None
    playback_type: str | None = None
    playing_recording_id: str | None = None
    playing_recording: MindRecording | None = None
    playing_channel: str | None = None
    tuners: tuple[MindTunerState, ...] = ()
    playback: MindPlaybackInfo | None = None
    in_progress: tuple[MindRecording, ...] = ()
    scheduled: tuple[MindRecording, ...] = ()
    schema_version: int | None = None
    max_mind_version: int | None = None
    last_error: str | None = None

    @property
    def disk_usage_percent(self) -> float | None:
        """Return rounded disk usage percentage, or None when unknown."""
        if (
            self.disk_used_kb is None
            or self.disk_size_kb is None
            or self.disk_size_kb <= 0
        ):
            return None
        return round((self.disk_used_kb * 100.0) / self.disk_size_kb, 1)

    @property
    def foreground_tuner(self) -> MindTunerState | None:
        """Return the foreground tuner snapshot if present."""
        for tuner in self.tuners:
            if tuner.tuner_id == "foreground":
                return tuner
        return self.tuners[0] if self.tuners else None

    @property
    def current_program(self) -> MindProgram | None:
        """Return the currently playing program (recording or live TV offer)."""
        if self.playback_type == "recording" and self.playing_recording is not None:
            rec = self.playing_recording
            return MindProgram(
                title=rec.title,
                subtitle=rec.subtitle,
                description=rec.description,
                start_time=rec.start_time,
                duration=rec.duration,
                channel=rec.channel,
                call_sign=rec.call_sign,
                collection_id=rec.collection_id,
                image_url=rec.image_url,
            )
        if self.playback_type == "liveCache":
            if self.playing_channel is not None:
                for tuner in self.tuners:
                    if tuner.channel == self.playing_channel and tuner.program is not None:
                        return tuner.program
            fg = self.foreground_tuner
            if fg is not None:
                return fg.program
        return None


def encode_mrpc_frame(
    rpc_id: int,
    request_type: str,
    payload: dict[str, Any],
    *,
    schema: int = MIND_SCHEMA_DEFAULT,
    session_id: int = 0x27DC20,
    monitor: bool = False,
) -> str:
    """Encode an MRPC/2 request frame for TiVo's port 1502 WebSocket."""
    body_id = str(payload.get("bodyId", ""))
    response_count = "multiple" if monitor else "single"
    eol = "\r\n"
    headers = (
        f"Type: request{eol}"
        f"RpcId: {rpc_id}{eol}"
        f"SchemaVersion: {schema}{eol}"
        f"Content-Type: application/json{eol}"
        f"RequestType: {request_type}{eol}"
        f"ResponseCount: {response_count}{eol}"
        f"BodyId: {body_id}{eol}"
        f"X-ApplicationName: Quicksilver{eol}"
        f"X-ApplicationVersion: 1.2{eol}"
        f"X-ApplicationSessionId: 0x{session_id:x}{eol}"
    )
    body_obj = dict(payload)
    body_obj["type"] = request_type
    body = json.dumps(body_obj, separators=(",", ":"))
    header_bytes = len(headers.encode("utf-8")) + 2
    body_bytes = len(body.encode("utf-8"))
    return f"MRPC/2 {header_bytes} {body_bytes}{eol}{headers}{eol}{body}"


def decode_mrpc_frame(raw: str | bytes) -> tuple[dict[str, str], dict[str, Any]]:
    """Decode an MRPC/2 WebSocket frame into (headers, json_body)."""
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
    head_raw, _, body_raw = text.partition("\r\n\r\n")
    headers: dict[str, str] = {}
    lines = head_raw.splitlines()
    for line in lines[1:]:
        if ":" in line:
            key, val = line.split(":", 1)
            headers[key.strip()] = val.strip()
    if not body_raw.strip():
        return headers, {}
    try:
        parsed = json.loads(body_raw)
    except json.JSONDecodeError as err:
        raise TivoMindConnectionError(f"Invalid MRPC JSON payload: {err}") from err
    if not isinstance(parsed, dict):
        return headers, {}
    return headers, parsed


def _safe_channel(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return normalize_channel(raw)
    except ValueError:
        return None


def _safe_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _safe_bool(value: Any, default: bool) -> bool:
    """Return a JSON boolean as is, and `default` for anything else.

    Mind's flags are real booleans. A null or a string ("false" is truthy) would
    otherwise flip filters like isHidden and isDigital.
    """
    return value if isinstance(value, bool) else default


def _dict_items(value: Any) -> list[dict[str, Any]]:
    """Return the objects in a Mind array, or [] when it isn't one (e.g. null)."""
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


_TIVO_IMAGE_PREFIXES = (
    "http://i.tivo.com/images-production/",
    "https://i.tivo.com/images-production/",
)
_COLLECTION_IMAGE_CACHE_MAX = 256


def _select_best_tivo_image(images: Any) -> str | None:
    """Pick the highest-resolution TiVo CDN artwork URL (skipping 1x1 third-party VOD banners)."""
    if not isinstance(images, list):
        return None
    best_url: str | None = None
    best_area = -1
    for img in images:
        if not isinstance(img, dict):
            continue
        url = img.get("imageUrl")
        if not isinstance(url, str) or not url.startswith(_TIVO_IMAGE_PREFIXES):
            continue
        width = _safe_int(img.get("width")) or 0
        height = _safe_int(img.get("height")) or 0
        if width < 100 or height < 75:
            continue
        area = width * height
        if area > best_area:
            best_area = area
            best_url = url
    if best_url is not None and best_url.startswith("http://i.tivo.com/"):
        return "https://" + best_url[len("http://") :]
    return best_url


def _extract_image_url(obj: dict[str, Any]) -> str | None:
    images = obj.get("image")
    if not isinstance(images, list):
        return None
    tivo_url = _select_best_tivo_image(images)
    if tivo_url is not None:
        return tivo_url
    for img in images:
        if not isinstance(img, dict):
            continue
        url = img.get("imageUrl")
        if not isinstance(url, str):
            continue
        width = _safe_int(img.get("width"))
        if width is not None and width < 100:
            continue
        return url
    return None


def _parse_channel(obj: dict[str, Any]) -> MindChannel | None:
    raw = obj.get("channelNumber")
    canonical = _safe_channel(raw)
    if canonical is None:
        return None
    call_sign = str(obj.get("callSign") or obj.get("name") or canonical)
    affiliate = obj.get("affiliate")
    return MindChannel(
        channel=canonical,
        raw_channel=str(raw),
        call_sign=call_sign,
        affiliate=str(affiliate) if affiliate else None,
        station_id=str(obj["stationId"]) if obj.get("stationId") else None,
        channel_id=str(obj["channelId"]) if obj.get("channelId") else None,
        is_digital=_safe_bool(obj.get("isDigital"), True),
        is_hdtv=_safe_bool(obj.get("isHdtv"), False),
        is_favorite=_safe_bool(obj.get("isFavorite"), False),
        is_hidden=_safe_bool(obj.get("isHidden"), False),
        logo_index=_safe_int(obj.get("logoIndex")),
    )


def _parse_program(
    offer: dict[str, Any],
    fallback_channel: str | None = None,
    fallback_call_sign: str | None = None,
) -> MindProgram | None:
    title = offer.get("title")
    if not isinstance(title, str) or not title.strip():
        return None
    ch_obj = offer.get("channel") if isinstance(offer.get("channel"), dict) else {}
    channel = _safe_channel(ch_obj.get("channelNumber")) or fallback_channel
    call_sign = ch_obj.get("callSign") or fallback_call_sign
    subtitle = offer.get("subtitle")
    description = offer.get("description")
    return MindProgram(
        title=title.strip(),
        subtitle=subtitle.strip() if isinstance(subtitle, str) and subtitle.strip() else None,
        description=(
            description.strip()
            if isinstance(description, str) and description.strip()
            else None
        ),
        start_time=str(offer["startTime"]) if offer.get("startTime") else None,
        duration=_safe_int(offer.get("duration")),
        channel=channel,
        call_sign=str(call_sign) if call_sign else None,
        offer_id=str(offer["offerId"]) if offer.get("offerId") else None,
        collection_id=str(offer["collectionId"]) if offer.get("collectionId") else None,
        content_id=str(offer["contentId"]) if offer.get("contentId") else None,
        image_url=_extract_image_url(offer),
    )


def _parse_recording(obj: dict[str, Any]) -> MindRecording | None:
    rec_id = obj.get("recordingId")
    if not isinstance(rec_id, str) or not rec_id:
        return None
    title = str(obj.get("title") or rec_id)
    ch_obj = obj.get("channel") if isinstance(obj.get("channel"), dict) else {}
    subtitle = obj.get("subtitle")
    description = obj.get("description")
    return MindRecording(
        recording_id=rec_id,
        title=title.strip(),
        subtitle=subtitle.strip() if isinstance(subtitle, str) and subtitle.strip() else None,
        description=(
            description.strip()
            if isinstance(description, str) and description.strip()
            else None
        ),
        channel=_safe_channel(ch_obj.get("channelNumber")),
        call_sign=str(ch_obj["callSign"]) if ch_obj.get("callSign") else None,
        state=str(obj["state"]) if obj.get("state") else None,
        start_time=str(obj.get("actualStartTime") or obj.get("startTime") or "") or None,
        end_time=str(obj.get("actualEndTime") or obj.get("scheduledEndTime") or "") or None,
        duration=_safe_int(obj.get("duration")),
        percent_watched=_safe_int(obj.get("percentWatched")),
        collection_id=str(obj["collectionId"]) if obj.get("collectionId") else None,
        image_url=_extract_image_url(obj),
    )


def _parse_folder_item(obj: dict[str, Any]) -> MindFolderItem | None:
    item_id = obj.get("recordingFolderItemId")
    title = obj.get("title")
    if not isinstance(item_id, str) or not isinstance(title, str):
        return None
    folder_type = str(obj["folderType"]) if obj.get("folderType") else None
    is_suggestion = (
        folder_type == "suggestion"
        or obj.get("recordingStatusType") == "suggestion"
    )
    return MindFolderItem(
        folder_item_id=item_id,
        title=title.strip(),
        child_recording_id=(
            str(obj["childRecordingId"]) if obj.get("childRecordingId") else None
        ),
        folder_type=folder_type,
        item_count=_safe_int(obj.get("folderItemCount")) or 0,
        new_items=_safe_int(obj.get("newItems")) or 0,
        percent_watched=_safe_int(obj.get("percentWatched")),
        start_time=str(obj["startTime"]) if obj.get("startTime") else None,
        collection_id=str(obj["collectionId"]) if obj.get("collectionId") else None,
        is_suggestion=is_suggestion,
    )


def _parse_tuner_states(body: dict[str, Any]) -> tuple[MindTunerState, ...]:
    result: list[MindTunerState] = []
    for entry in _dict_items(body.get("state")):
        tuner_id = str(entry.get("tunerId") or "unknown")
        ch_obj = entry.get("channel") if isinstance(entry.get("channel"), dict) else {}
        channel = _safe_channel(ch_obj.get("channelNumber"))
        call_sign = str(ch_obj["callSign"]) if ch_obj.get("callSign") else None
        offer = entry.get("offer") if isinstance(entry.get("offer"), dict) else {}
        program = _parse_program(offer, fallback_channel=channel, fallback_call_sign=call_sign)
        result.append(
            MindTunerState(
                tuner_id=tuner_id,
                channel=channel,
                call_sign=call_sign,
                program=program,
            )
        )
    return tuple(result)


def _is_unsupported_schema(resp: dict[str, Any]) -> bool:
    return (
        resp.get("type") == "error"
        and "schema" in str(resp.get("text", "")).lower()
    )


async def _ws_single_call(
    ws: aiohttp.ClientWebSocketResponse,
    rpc_id: int,
    request_type: str,
    payload: dict[str, Any],
    *,
    schema: int,
    session_id: int,
    wait_seconds: float,
) -> dict[str, Any]:
    frame = encode_mrpc_frame(
        rpc_id, request_type, payload, schema=schema, session_id=session_id
    )
    await ws.send_str(frame)
    async with asyncio.timeout(wait_seconds):
        while True:
            msg = await ws.receive()
            if msg.type in (
                aiohttp.WSMsgType.CLOSED,
                aiohttp.WSMsgType.CLOSING,
                aiohttp.WSMsgType.ERROR,
            ):
                raise TivoMindConnectionError("Mind WebSocket closed during request")
            if msg.type not in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                continue
            headers, body = decode_mrpc_frame(msg.data)
            if headers.get("RpcId") == str(rpc_id):
                return body


async def validate_mind_connection(
    session: aiohttp.ClientSession,
    host: str,
    mak: str,
    port: int = DEFAULT_MIND_PORT,
    *,
    wait_seconds: float = 5.0,
) -> str | None:
    """Verify port 1502 reachability and MAK authentication, returning bodyId.

    Raises TivoMindAuthError if the MAK is rejected, or TivoMindConnectionError
    if the box cannot be reached on port 1502. Never logs the MAK.
    """
    cleaned_mak = mak.strip()
    if not cleaned_mak:
        raise TivoMindAuthError("MAK cannot be empty")

    url = f"ws://{host}:{port}/"
    session_id = random.randint(0x100000, 0x7FFFFFFF)
    try:
        async with (
            asyncio.timeout(wait_seconds),
            session.ws_connect(url, protocols=(MIND_WS_SUBPROTOCOL,)) as ws,
        ):
            auth_resp = await _ws_single_call(
                ws,
                1,
                "bodyAuthenticate",
                {"credential": {"type": "makCredential", "key": cleaned_mak}},
                schema=MIND_SCHEMA_DEFAULT,
                session_id=session_id,
                wait_seconds=wait_seconds,
            )
            if auth_resp.get("status") != "success":
                raise TivoMindAuthError("TiVo rejected the Media Access Key")

            schema = MIND_SCHEMA_DEFAULT
            cfg_resp = await _ws_single_call(
                ws,
                2,
                "bodyConfigSearch",
                {"bodyId": "-"},
                schema=schema,
                session_id=session_id,
                wait_seconds=wait_seconds,
            )
            if _is_unsupported_schema(cfg_resp):
                cfg_resp = await _ws_single_call(
                    ws,
                    3,
                    "bodyConfigSearch",
                    {"bodyId": "-"},
                    schema=MIND_SCHEMA_FALLBACK,
                    session_id=session_id,
                    wait_seconds=wait_seconds,
                )
            configs = cfg_resp.get("bodyConfig")
            if isinstance(configs, list) and configs and isinstance(configs[0], dict):
                body_id = configs[0].get("bodyId")
                return str(body_id) if body_id else None
            return None
    except TivoMindAuthError:
        raise
    except (aiohttp.ClientError, TimeoutError, OSError, TivoMindConnectionError) as err:
        if mind_error_kind(err) in ("refused", "handshake_failed"):
            raise TivoMindUnsupportedError(
                f"TiVo at {host}:{port} doesn't offer the Mind WebSocket: {err}"
            ) from err
        raise TivoMindConnectionError(
            f"Could not connect to TiVo Mind WebSocket at {host}:{port}: {err}"
        ) from err


async def probe_mind_port(
    session: aiohttp.ClientSession,
    host: str,
    port: int = DEFAULT_MIND_PORT,
    *,
    wait_seconds: float = 3.0,
) -> str:
    """Open and close a Mind WebSocket without authenticating; return what happened.

    "open" means the box completed the WebSocket handshake on port 1502; anything
    else is a mind_error_kind() value. Sends no MAK.
    """
    try:
        async with (
            asyncio.timeout(wait_seconds),
            session.ws_connect(f"ws://{host}:{port}/", protocols=(MIND_WS_SUBPROTOCOL,)),
        ):
            return "open"
    except (aiohttp.ClientError, TimeoutError, OSError) as err:
        return mind_error_kind(err)


class TivoMindClient:
    """Persistent async Mind WebSocket client with live push monitors and reconnect.

    Runs independently of port 31339 and fails open: connection failures never
    block port-31339 remote or favorite-channel control.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        mak: str,
        port: int = DEFAULT_MIND_PORT,
        *,
        on_state_change: MindStateCallback | None = None,
        on_auth_error: Callable[[], None] | None = None,
        connect_timeout: float = 8.0,
        request_timeout: float = 10.0,
        heartbeat: float = 30.0,
        reconnect_base_delay: float = 5.0,
        reconnect_max_delay: float = 120.0,
        periodic_refresh_interval: float = 300.0,
        playback_notify_interval: float = 300.0,
    ) -> None:
        self._session = session
        self._host = host
        self._mak = mak.strip()
        self._port = port
        self._on_state_change = on_state_change
        self._on_auth_error = on_auth_error
        self._connect_timeout = connect_timeout
        self._request_timeout = request_timeout
        self._heartbeat = heartbeat
        self._reconnect_base_delay = reconnect_base_delay
        self._reconnect_max_delay = reconnect_max_delay
        self._periodic_refresh_interval = periodic_refresh_interval
        self._playback_notify_interval = playback_notify_interval

        self._schema = MIND_SCHEMA_DEFAULT
        self._max_version_queried = False
        self._session_id = random.randint(0x100000, 0x7FFFFFFF)
        self._rpc_id = 0
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._waiters: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._monitors: dict[int, str] = {}
        self._runner_task: asyncio.Task[None] | None = None
        self._refresh_task: asyncio.Task[None] | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._stopping = False
        self._unavailable_logged = False
        self._last_playback_notify = 0.0
        self._collection_images: dict[str, str | None] = {}
        self._collection_image_inflight: dict[str, asyncio.Future[str | None]] = {}
        self._state = MindState()

    @property
    def host(self) -> str:
        """Configured TiVo host."""
        return self._host

    @property
    def port(self) -> int:
        """Configured Mind WebSocket port."""
        return self._port

    @property
    def state(self) -> MindState:
        """Latest Mind enrichment state snapshot."""
        return self._state

    @property
    def connected(self) -> bool:
        """Return True while the Mind WebSocket session is authenticated and active."""
        return self._state.connected

    def set_state_callback(self, callback: MindStateCallback | None) -> None:
        """Register or replace the state-change callback."""
        self._on_state_change = callback

    async def start(self) -> None:
        """Start the background Mind WebSocket session loop (fail-open)."""
        if self._runner_task is not None and not self._runner_task.done():
            return
        self._stopping = False
        self._runner_task = asyncio.create_task(
            self._run_loop(), name=f"tivo_mind_{self._host}_{self._port}"
        )

    async def stop(self) -> None:
        """Stop the background loop, close the WebSocket, and fail pending calls."""
        self._stopping = True
        for task in list(self._bg_tasks):
            task.cancel()
        if self._refresh_task is not None:
            self._refresh_task.cancel()
        if self._runner_task is not None:
            self._runner_task.cancel()
        await self._close_ws()
        for task in [self._refresh_task, self._runner_task, *self._bg_tasks]:
            if task is not None:
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    _LOGGER.debug(
                        "Suppressing prior task error while stopping Mind client %s:%s",
                        self._host,
                        self._port,
                        exc_info=True,
                    )
        self._refresh_task = None
        self._runner_task = None
        self._bg_tasks.clear()
        self._fail_all_waiters(TivoMindConnectionError("Mind client stopped"))
        if self._state.connected:
            self._update_state(connected=False)

    def _spawn_bg(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._on_bg_task_done)

    def _on_bg_task_done(self, task: asyncio.Task[Any]) -> None:
        self._bg_tasks.discard(task)
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                _LOGGER.debug(
                    "Background TiVo Mind task failed on %s:%s: %s",
                    self._host,
                    self._port,
                    exc,
                )

    def _update_state(self, *, notify: bool = True, **changes: Any) -> None:
        new_state = replace(self._state, **changes)
        if new_state == self._state:
            return
        self._state = new_state
        if notify and self._on_state_change is not None:
            try:
                self._on_state_change(new_state)
            except Exception:
                _LOGGER.exception(
                    "Error in TiVo Mind state callback for %s:%s",
                    self._host,
                    self._port,
                )

    def _fail_all_waiters(self, err: Exception) -> None:
        for fut in self._waiters.values():
            if not fut.done():
                fut.set_exception(err)
        self._waiters.clear()

    async def _close_ws(self) -> None:
        ws = self._ws
        self._ws = None
        self._monitors.clear()
        if ws is not None and not ws.closed:
            with suppress(Exception):
                await ws.close()

    async def _run_loop(self) -> None:
        delay = self._reconnect_base_delay
        while not self._stopping:
            try:
                await self._connect_and_serve()
                delay = self._reconnect_base_delay
            except asyncio.CancelledError:
                raise
            except TivoMindAuthError as err:
                _LOGGER.error(
                    "TiVo Mind WebSocket authentication failed at %s:%s (%s); "
                    "pausing enrichment until reconfigured",
                    self._host,
                    self._port,
                    err,
                )
                self._update_state(connected=False, last_error=mind_error_kind(err))
                if self._on_auth_error is not None:
                    try:
                        self._on_auth_error()
                    except Exception:
                        _LOGGER.exception(
                            "Error in TiVo Mind auth-error callback for %s:%s",
                            self._host,
                            self._port,
                        )
                return
            except (
                aiohttp.ClientError,
                TimeoutError,
                OSError,
                TivoMindConnectionError,
                TivoMindCommandError,
            ) as err:
                self._update_state(notify=False, last_error=mind_error_kind(err))
                if not self._unavailable_logged:
                    _LOGGER.warning(
                        "TiVo Mind WebSocket unavailable at %s:%s: %s",
                        self._host,
                        self._port,
                        err,
                    )
                    self._unavailable_logged = True
                else:
                    _LOGGER.debug(
                        "TiVo Mind WebSocket reconnect failed at %s:%s: %s",
                        self._host,
                        self._port,
                        err,
                    )
            except Exception:
                _LOGGER.exception(
                    "Unexpected error in TiVo Mind WebSocket loop at %s:%s; reconnecting",
                    self._host,
                    self._port,
                )
            finally:
                if self._refresh_task is not None:
                    self._refresh_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await self._refresh_task
                    self._refresh_task = None
                await self._close_ws()
                self._fail_all_waiters(
                    TivoMindConnectionError("Mind WebSocket disconnected")
                )
                if self._state.connected:
                    self._update_state(connected=False)

            if self._stopping:
                break
            await asyncio.sleep(delay)
            delay = min(delay * 2, self._reconnect_max_delay)

    async def _connect_and_serve(self) -> None:
        url = f"ws://{self._host}:{self._port}/"
        self._session_id = random.randint(0x100000, 0x7FFFFFFF)
        self._rpc_id = 0
        self._monitors.clear()

        async with asyncio.timeout(self._connect_timeout):
            ws = await self._session.ws_connect(
                url,
                protocols=(MIND_WS_SUBPROTOCOL,),
                heartbeat=self._heartbeat,
            )
        self._ws = ws

        reader_task = asyncio.create_task(self._reader_loop(ws))
        try:
            # Authenticate (never log raw response — TiVo echoes MAK in mediaAccessKey)
            auth_resp = await self._call_raw(
                "bodyAuthenticate",
                {"credential": {"type": "makCredential", "key": self._mak}},
            )
            if auth_resp.get("status") != "success":
                raise TivoMindAuthError("TiVo rejected the Media Access Key")

            # Fetch initial bodyConfig (with schema 17 -> 14 fallback)
            cfg_resp = await self._call_raw("bodyConfigSearch", {"bodyId": "-"})
            if _is_unsupported_schema(cfg_resp):
                self._schema = MIND_SCHEMA_FALLBACK
                cfg_resp = await self._call_raw("bodyConfigSearch", {"bodyId": "-"})
            self._update_state(
                notify=False, schema_version=self._schema, last_error=None
            )
            self._apply_body_config(cfg_resp, connected=True)
            await self._query_max_mind_version()

            if self._unavailable_logged:
                _LOGGER.info(
                    "TiVo Mind WebSocket reconnected at %s:%s", self._host, self._port
                )
                self._unavailable_logged = False

            # Register the four live push subscriptions
            body_id = self._state.body_id or "-"
            await self._register_monitor("tunerStateEventRegister", {"bodyId": body_id})
            await self._register_monitor("whatsOnSearch", {"bodyId": body_id})
            await self._register_monitor(
                "videoPlaybackInfoEventRegister", {"throttleDelay": 1000}
            )
            await self._register_monitor(
                "recordingSearch",
                {
                    "bodyId": body_id,
                    "state": ["inProgress"],
                    "count": 10,
                    "levelOfDetail": "medium",
                },
            )

            # Initial To-Do fetch + periodic refresh loop (fail-open so a transient
            # or unsupported scheduled search does not tear down the live session)
            try:
                await self._refresh_scheduled()
            except TivoMindError as err:
                _LOGGER.debug(
                    "Initial TiVo Mind scheduled-recordings fetch failed at %s:%s: %s",
                    self._host,
                    self._port,
                    err,
                )
            if self._periodic_refresh_interval > 0:
                self._refresh_task = asyncio.create_task(self._periodic_refresh_loop())

            await reader_task
        finally:
            if not reader_task.done():
                reader_task.cancel()
                with suppress(asyncio.CancelledError):
                    await reader_task
            elif not reader_task.cancelled() and (err := reader_task.exception()):
                # The reader died while startup was still waiting on a reply.
                # Retrieving it here keeps asyncio from logging it as never
                # retrieved; whatever startup raised is the error that counts.
                _LOGGER.debug(
                    "TiVo Mind reader at %s:%s ended: %r", self._host, self._port, err
                )

    async def _query_max_mind_version(self) -> None:
        """Ask once for the newest schema the box accepts, for diagnostics.

        Skipped on a box that needed the schema 14 fallback, since it won't take 19.
        Fail-open: a refusal or timeout just leaves max_mind_version unset.
        """
        if self._max_version_queried or self._schema < MIND_SCHEMA_DEFAULT:
            return
        self._max_version_queried = True
        try:
            resp = await self._call_raw(
                "bodyConfigSearch", {"bodyId": "-"}, schema=MIND_SCHEMA_VERSION_QUERY
            )
        except TivoMindError as err:
            _LOGGER.debug("TiVo Mind maxMindVersion query failed: %s", err)
            return
        configs = resp.get("bodyConfig")
        if isinstance(configs, list) and configs and isinstance(configs[0], dict):
            version = _safe_int(configs[0].get("maxMindVersion"))
            if version is not None:
                self._update_state(max_mind_version=version)

    async def _reader_loop(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        async for msg in ws:
            if msg.type is aiohttp.WSMsgType.ERROR:
                _LOGGER.debug(
                    "TiVo Mind WebSocket error at %s:%s: %s",
                    self._host,
                    self._port,
                    msg.data,
                )
                break
            if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING):
                break
            if msg.type not in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                continue
            try:
                headers, body = decode_mrpc_frame(msg.data)
            except TivoMindConnectionError as err:
                _LOGGER.debug("Ignoring malformed MRPC frame: %s", err)
                continue

            rpc_id = _safe_int(headers.get("RpcId"))
            if rpc_id is None:
                continue

            fut = self._waiters.pop(rpc_id, None)
            if fut is not None and not fut.done():
                fut.set_result(body)

            monitor_name = self._monitors.get(rpc_id)
            if monitor_name is not None:
                try:
                    self._handle_monitor_event(monitor_name, body)
                except Exception:
                    _LOGGER.exception(
                        "Error handling TiVo Mind monitor %s event from %s:%s",
                        monitor_name,
                        self._host,
                        self._port,
                    )

        # aiohttp ends the iteration on a close frame or a missed heartbeat without
        # raising, so the session would otherwise end (and reconnect) unlogged.
        _LOGGER.debug(
            "TiVo Mind WebSocket at %s:%s closed (code %s, %s); reconnecting",
            self._host,
            self._port,
            ws.close_code,
            ws.exception() or "no error",
        )

    async def _periodic_refresh_loop(self) -> None:
        while not self._stopping and self.connected:
            await asyncio.sleep(self._periodic_refresh_interval)
            if self._stopping or not self.connected:
                break
            with suppress(TivoMindError):
                await self.async_refresh_periodic()

    async def _call_raw(
        self,
        request_type: str,
        payload: dict[str, Any],
        *,
        monitor: bool = False,
        schema: int | None = None,
    ) -> dict[str, Any]:
        ws = self._ws
        if ws is None or ws.closed:
            raise TivoMindConnectionError("Mind WebSocket is not connected")

        self._rpc_id += 1
        rpc_id = self._rpc_id
        if monitor:
            self._monitors[rpc_id] = request_type

        fut: asyncio.Future[dict[str, Any]] = (
            asyncio.get_running_loop().create_future()
        )
        self._waiters[rpc_id] = fut

        frame = encode_mrpc_frame(
            rpc_id,
            request_type,
            payload,
            schema=self._schema if schema is None else schema,
            session_id=self._session_id,
            monitor=monitor,
        )
        try:
            await ws.send_str(frame)
            async with asyncio.timeout(self._request_timeout):
                return await fut
        except (aiohttp.ClientError, TimeoutError, OSError) as err:
            self._waiters.pop(rpc_id, None)
            if monitor:
                self._monitors.pop(rpc_id, None)
            raise TivoMindConnectionError(
                f"Mind RPC {request_type} failed: {err}"
            ) from err

    async def _call_checked(
        self, request_type: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        resp = await self._call_raw(request_type, payload)
        if resp.get("type") == "error":
            raise TivoMindCommandError(
                str(resp.get("code", "error")), str(resp.get("text", ""))
            )
        return resp

    async def _register_monitor(
        self, request_type: str, payload: dict[str, Any]
    ) -> None:
        try:
            resp = await self._call_raw(request_type, payload, monitor=True)
            if resp.get("type") == "error":
                _LOGGER.debug(
                    "TiVo Mind monitor %s returned error: %s",
                    request_type,
                    resp.get("text"),
                )
        except TivoMindConnectionError as err:
            _LOGGER.debug("TiVo Mind monitor %s registration failed: %s", request_type, err)

    def _apply_body_config(
        self, resp: dict[str, Any], *, connected: bool | None = None
    ) -> None:
        configs = resp.get("bodyConfig")
        if not isinstance(configs, list) or not configs or not isinstance(configs[0], dict):
            if connected is not None:
                self._update_state(connected=connected)
            return
        bc = configs[0]
        changes: dict[str, Any] = {
            "body_id": str(bc["bodyId"]) if bc.get("bodyId") else self._state.body_id,
            "software_version": (
                str(bc["softwareVersion"])
                if bc.get("softwareVersion")
                else self._state.software_version
            ),
            "disk_used_kb": _safe_int(bc.get("userDiskUsed")),
            "disk_size_kb": _safe_int(bc.get("userDiskSize")),
        }
        if connected is not None:
            changes["connected"] = connected
        self._update_state(**changes)

    def _handle_monitor_event(self, monitor_name: str, body: dict[str, Any]) -> None:
        if body.get("type") == "error":
            return
        if monitor_name == "tunerStateEventRegister":
            self._handle_tuner_event(body)
        elif monitor_name == "whatsOnSearch":
            self._handle_whatson_event(body)
        elif monitor_name == "videoPlaybackInfoEventRegister":
            self._handle_playback_event(body)
        elif monitor_name == "recordingSearch":
            self._handle_in_progress_event(body)

    def _handle_tuner_event(self, body: dict[str, Any]) -> None:
        tuners = _parse_tuner_states(body)
        if not tuners:
            return
        enriched: list[MindTunerState] = []
        for tuner in tuners:
            prog = tuner.program
            if prog is not None and prog.image_url is None and prog.collection_id:
                cached = self._collection_images.get(prog.collection_id)
                if cached:
                    prog = replace(prog, image_url=cached)
                    tuner = replace(tuner, program=prog)
            enriched.append(tuner)
        self._update_state(tuners=tuple(enriched))
        self._maybe_spawn_current_program_image()

    def _handle_whatson_event(self, body: dict[str, Any]) -> None:
        items = body.get("whatsOn")
        if not isinstance(items, list) or not items or not isinstance(items[0], dict):
            return
        entry = items[0]
        playback_type = str(entry.get("playbackType") or "idle")
        rec_id = str(entry["recordingId"]) if entry.get("recordingId") else None
        ch_ident = (
            entry.get("channelIdentifier")
            if isinstance(entry.get("channelIdentifier"), dict)
            else {}
        )
        playing_channel = _safe_channel(ch_ident.get("channelNumber"))

        # Clear cached recording metadata if we left recording playback or switched recordings.
        playing_rec = self._state.playing_recording
        if (
            playback_type != "recording"
            or rec_id is None
            or (playing_rec is not None and playing_rec.recording_id != rec_id)
        ):
            playing_rec = None

        self._update_state(
            playback_type=playback_type,
            playing_recording_id=rec_id,
            playing_recording=playing_rec,
            playing_channel=playing_channel,
        )

        if playback_type == "recording" and rec_id is not None and playing_rec is None:
            self._spawn_bg(self._fetch_playing_recording(rec_id))
        elif playback_type == "liveCache":
            self._maybe_spawn_current_program_image()

    def _maybe_spawn_current_program_image(self) -> None:
        prog = self._state.current_program
        if (
            prog is not None
            and prog.image_url is None
            and prog.collection_id
            and prog.collection_id not in self._collection_images
            and self.connected
        ):
            self._spawn_bg(self._resolve_now_playing_image(prog.collection_id))

    async def _resolve_now_playing_image(self, collection_id: str) -> None:
        image_url = await self.async_get_collection_image(collection_id)
        if not image_url:
            return
        updated_tuners = list(self._state.tuners)
        tuners_changed = False
        for idx, tuner in enumerate(updated_tuners):
            prog = tuner.program
            if (
                prog is not None
                and prog.collection_id == collection_id
                and prog.image_url != image_url
            ):
                updated_tuners[idx] = replace(
                    tuner, program=replace(prog, image_url=image_url)
                )
                tuners_changed = True
        changes: dict[str, Any] = {}
        if tuners_changed:
            changes["tuners"] = tuple(updated_tuners)
        rec = self._state.playing_recording
        if (
            rec is not None
            and rec.collection_id == collection_id
            and rec.image_url != image_url
        ):
            changes["playing_recording"] = replace(rec, image_url=image_url)
        if changes:
            self._update_state(**changes)

    async def _fetch_playing_recording(self, recording_id: str) -> None:
        if not self.connected or not self._state.body_id:
            return
        try:
            resp = await self._call_checked(
                "recordingSearch",
                {
                    "bodyId": self._state.body_id,
                    "recordingId": [recording_id],
                    "levelOfDetail": "medium",
                },
            )
        except TivoMindError:
            return
        recs = resp.get("recording")
        if not isinstance(recs, list) or not recs or not isinstance(recs[0], dict):
            return
        parsed = _parse_recording(recs[0])
        if parsed is None:
            return
        if parsed.image_url is None and parsed.collection_id:
            image_url = await self.async_get_collection_image(parsed.collection_id)
            if image_url:
                parsed = replace(parsed, image_url=image_url)
        if self._state.playing_recording_id == recording_id:
            self._update_state(playing_recording=parsed)

    async def async_get_collection_image(self, collection_id: str) -> str | None:
        """Resolve and cache the best TiVo CDN artwork URL for a collectionId."""
        if not collection_id:
            return None
        if collection_id in self._collection_images:
            return self._collection_images[collection_id]
        if not self.connected or not self._state.body_id:
            return None

        existing = self._collection_image_inflight.get(collection_id)
        if existing is not None:
            # Shield the shared future: a cancelled waiter must not cancel it for
            # the owner and every other waiter.
            return await asyncio.shield(existing)

        fut: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()
        self._collection_image_inflight[collection_id] = fut
        image_url: str | None = None
        try:
            resp = await self._call_checked(
                "collectionSearch",
                {
                    "bodyId": self._state.body_id,
                    "collectionId": collection_id,
                    "levelOfDetail": "high",
                },
            )
            cols = resp.get("collection")
            if isinstance(cols, list) and cols and isinstance(cols[0], dict):
                image_url = _select_best_tivo_image(cols[0].get("image"))
            self._cache_collection_image(collection_id, image_url)
        except TivoMindCommandError:
            # The box answered and said no; cache that so tuner and liveCache
            # events don't retry the same failing lookup over and over.
            self._cache_collection_image(collection_id, None)
        except TivoMindError:
            # Connection trouble is transient; leave it uncached so a later
            # caller can retry once reconnected.
            pass
        finally:
            # Always release waiters, including when this caller is cancelled
            # (e.g. stop() during a Media Browser thumbnail fetch).
            self._collection_image_inflight.pop(collection_id, None)
            if not fut.done():
                fut.set_result(image_url)
        return image_url

    def _cache_collection_image(self, collection_id: str, image_url: str | None) -> None:
        if len(self._collection_images) >= _COLLECTION_IMAGE_CACHE_MAX:
            self._collection_images.pop(next(iter(self._collection_images)))
        self._collection_images[collection_id] = image_url

    def _handle_playback_event(self, body: dict[str, Any]) -> None:
        if body.get("type") != "videoPlaybackInfoEvent":
            return
        begin_ms = _safe_int(body.get("begin")) or 0
        end_ms = _safe_int(body.get("end")) or 0
        position_ms = _safe_int(body.get("position")) or 0
        speed = _safe_int(body.get("speed"))
        if speed is None:
            return

        now_mono = time.monotonic()
        now_utc = datetime.now(UTC)
        new_info = MindPlaybackInfo(
            begin_ms=begin_ms,
            end_ms=end_ms,
            position_ms=position_ms,
            speed=speed,
            updated_at=now_utc,
        )

        prev = self._state.playback
        should_notify = prev is None
        if prev is not None:
            if (
                prev.speed != speed
                or abs(prev.end_ms - end_ms) > 5000
                or (now_mono - self._last_playback_notify) >= self._playback_notify_interval
            ):
                should_notify = True
            else:
                elapsed_ms = (now_utc - prev.updated_at).total_seconds() * 1000.0
                expected_pos = prev.position_ms + (elapsed_ms * (prev.speed / 100.0))
                if abs(position_ms - expected_pos) > 4000:
                    should_notify = True

        if should_notify:
            self._last_playback_notify = now_mono
        self._update_state(notify=should_notify, playback=new_info)

    def _handle_in_progress_event(self, body: dict[str, Any]) -> None:
        parsed = [
            item
            for rec in _dict_items(body.get("recording"))
            if (item := _parse_recording(rec)) is not None
        ]
        new_in_progress = tuple(parsed)
        changed = new_in_progress != self._state.in_progress
        self._update_state(in_progress=new_in_progress)
        if changed and self.connected:
            self._spawn_bg(self._safe_refresh_after_recording_change())

    async def _safe_refresh_after_recording_change(self) -> None:
        with suppress(TivoMindError):
            await self.async_refresh_periodic()

    async def _refresh_scheduled(self) -> None:
        if not self._state.body_id:
            return
        resp = await self._call_checked(
            "recordingSearch",
            {
                "bodyId": self._state.body_id,
                "state": ["scheduled"],
                "count": 25,
                "levelOfDetail": "medium",
            },
        )
        parsed = [
            item
            for rec in _dict_items(resp.get("recording"))
            if (item := _parse_recording(rec)) is not None
        ]
        self._update_state(scheduled=tuple(parsed))

    async def async_refresh_periodic(self) -> None:
        """Refresh disk usage (bodyConfigSearch) and scheduled To-Do recordings."""
        cfg = await self._call_checked("bodyConfigSearch", {"bodyId": "-"})
        self._apply_body_config(cfg)
        await self._refresh_scheduled()

    async def async_get_channels(self) -> list[MindChannel]:
        """Return received channels from channelSearch (sorted numerically)."""
        body_id = self._state.body_id or "-"
        resp = await self._call_checked(
            "channelSearch",
            {
                "bodyId": body_id,
                "isReceived": True,
                "noLimit": True,
                "levelOfDetail": "medium",
            },
        )
        channels: list[MindChannel] = []
        for raw in _dict_items(resp.get("channel")):
            parsed = _parse_channel(raw)
            if parsed is not None and not parsed.is_hidden:
                channels.append(parsed)
        return channels

    async def async_get_grid_now(
        self, anchor_channel: str | None = None, row_count: int = 100
    ) -> list[tuple[MindChannel, MindProgram | None]]:
        """Return current EPG guide rows from gridRowSearch (paginated at 50 rows/page)."""
        body_id = self._state.body_id or "-"
        now = datetime.now(UTC)
        min_end = now.strftime("%Y-%m-%d %H:%M:%S")
        max_start = (now + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")

        rows: list[tuple[MindChannel, MindProgram | None]] = []
        offset = 0
        remaining = max(1, row_count)
        while remaining > 0:
            page_size = min(remaining, 50)
            payload: dict[str, Any] = {
                "bodyId": body_id,
                "minEndTime": min_end,
                "maxStartTime": max_start,
                "orderBy": ["channelNumber"],
                "count": page_size,
                "levelOfDetail": "medium",
            }
            if offset > 0:
                payload["offset"] = offset
            if anchor_channel and offset == 0:
                payload["anchorChannel"] = anchor_channel.replace(".", "-")
            resp = await self._call_checked("gridRowSearch", payload)
            batch = resp.get("gridRow", [])
            if not isinstance(batch, list) or not batch:
                break
            for row in batch:
                if not isinstance(row, dict):
                    continue
                ch_raw = row.get("channel")
                if not isinstance(ch_raw, dict):
                    continue
                ch = _parse_channel(ch_raw)
                if ch is None:
                    continue
                offers = row.get("offer")
                prog: MindProgram | None = None
                if isinstance(offers, list) and offers and isinstance(offers[0], dict):
                    prog = _parse_program(
                        offers[0],
                        fallback_channel=ch.channel,
                        fallback_call_sign=ch.call_sign,
                    )
                rows.append((ch, prog))
            if _safe_bool(resp.get("isBottom"), False) or len(batch) < page_size:
                break
            offset += len(batch)
            remaining -= len(batch)
        return rows

    async def async_get_folder_items(
        self, parent_folder_id: str | None = None, count: int = 50
    ) -> list[MindFolderItem]:
        """Return My Shows folders/recordings at root or inside `parent_folder_id`."""
        body_id = self._state.body_id or "-"
        payload: dict[str, Any] = {
            "bodyId": body_id,
            "count": max(1, min(count, 50)),
            "levelOfDetail": "medium",
        }
        if parent_folder_id is None:
            payload["flatten"] = False
        else:
            payload["parentRecordingFolderItemId"] = parent_folder_id
        resp = await self._call_checked("recordingFolderItemSearch", payload)
        items: list[MindFolderItem] = []
        for raw in _dict_items(resp.get("recordingFolderItem")):
            parsed = _parse_folder_item(raw)
            if parsed is not None:
                items.append(parsed)
        return items

    async def async_play_recording(self, recording_id: str) -> None:
        """Launch playback of a recorded show on the TiVo via uiNavigate."""
        await self._call_checked(
            "uiNavigate",
            {
                "uri": "x-tivo:classicui:playback",
                "parameters": {
                    "fUseTrioId": "true",
                    "recordingId": recording_id,
                    "fHideBannerOnEnter": "true",
                },
            },
        )

    async def async_seek(self, position_ms: int) -> None:
        """Seek the active video playback cursor to `position_ms` milliseconds."""
        await self._call_checked(
            "videoPlaybackPositionSet",
            {"offset": max(0, int(position_ms))},
        )
