"""Unit tests for the TiVo port-1502 Mind WebSocket client."""

from __future__ import annotations

import asyncio
import gc
import json
import logging
from typing import Any
from unittest.mock import MagicMock

import aiohttp
import pytest

from custom_components.tivo.mind_client import (
    MIND_SCHEMA_FALLBACK,
    MIND_SCHEMA_VERSION_QUERY,
    MindPlaybackInfo,
    MindProgram,
    MindRecording,
    MindState,
    MindTunerState,
    TivoMindAuthError,
    TivoMindClient,
    TivoMindCommandError,
    TivoMindConnectionError,
    TivoMindUnsupportedError,
    _extract_image_url,
    _parse_folder_item,
    _parse_program,
    _parse_recording,
    _parse_tuner_states,
    _safe_int,
    _select_best_tivo_image,
    decode_mrpc_frame,
    encode_mrpc_frame,
    mind_error_kind,
    probe_mind_port,
    validate_mind_connection,
)


def _make_response_frame(
    rpc_id: int | str, body: dict[str, Any], *, is_final: bool = True
) -> str:
    eol = "\r\n"
    headers = (
        f"Type: response{eol}"
        f"RpcId: {rpc_id}{eol}"
        f"Content-Type: application/json{eol}"
        f"IsFinal: {'true' if is_final else 'false'}{eol}"
    )
    body_str = json.dumps(body, separators=(",", ":"))
    return f"MRPC/2 {len(headers) + 2} {len(body_str)}{eol}{headers}{eol}{body_str}"


class FakeWSMessage:
    def __init__(self, msg_type: aiohttp.WSMsgType, data: Any) -> None:
        self.type = msg_type
        self.data = data


class FakeWebSocket:
    """In-memory aiohttp.ClientWebSocketResponse stand-in for MRPC/2 testing."""

    def __init__(self, handler: Any | None = None) -> None:
        self._handler = handler
        self._incoming: asyncio.Queue[FakeWSMessage] = asyncio.Queue()
        self.sent: list[tuple[dict[str, str], dict[str, Any]]] = []
        self.closed = False
        self.close_code: int | None = None
        self._exception: Exception | None = None

    def push_text(self, text: str) -> None:
        self._incoming.put_nowait(FakeWSMessage(aiohttp.WSMsgType.TEXT, text))

    def push_response(
        self, rpc_id: int | str, body: dict[str, Any], *, is_final: bool = True
    ) -> None:
        self.push_text(_make_response_frame(rpc_id, body, is_final=is_final))

    def push_close(self) -> None:
        self.closed = True
        self._incoming.put_nowait(FakeWSMessage(aiohttp.WSMsgType.CLOSED, None))

    async def send_str(self, data: str) -> None:
        if self.closed:
            raise aiohttp.ClientConnectionError("socket closed")
        headers, body = decode_mrpc_frame(data)
        self.sent.append((headers, body))
        if self._handler is not None:
            reply = self._handler(headers, body, self)
            if reply is not None:
                self.push_response(
                    headers["RpcId"],
                    reply,
                    is_final=headers.get("ResponseCount") != "multiple",
                )

    async def receive(self) -> FakeWSMessage:
        return await self._incoming.get()

    async def close(self) -> None:
        if not self.closed:
            self.push_close()

    def exception(self) -> Exception | None:
        return self._exception

    def __aiter__(self) -> FakeWebSocket:
        return self

    async def __anext__(self) -> FakeWSMessage:
        # As aiohttp does: a close frame ends the iteration, never reaches the loop.
        msg = await self._incoming.get()
        if msg.type in (
            aiohttp.WSMsgType.CLOSE,
            aiohttp.WSMsgType.CLOSING,
            aiohttp.WSMsgType.CLOSED,
        ):
            raise StopAsyncIteration
        return msg


class FakeSession:
    """Fake aiohttp.ClientSession yielding scripted FakeWebSocket instances."""

    def __init__(self, sockets: list[FakeWebSocket | Exception]) -> None:
        self._sockets = list(sockets)
        self.connect_calls: list[dict[str, Any]] = []

    def ws_connect(self, url: str, **kwargs: Any) -> Any:
        self.connect_calls.append({"url": url, **kwargs})
        if not self._sockets:
            raise aiohttp.ClientConnectionError("no scripted sockets left")
        nxt = self._sockets.pop(0)

        class _WSContext:
            def __await__(self):
                async def _open() -> FakeWebSocket:
                    if isinstance(nxt, Exception):
                        raise nxt
                    return nxt

                return _open().__await__()

            async def __aenter__(self) -> FakeWebSocket:
                if isinstance(nxt, Exception):
                    raise nxt
                return nxt

            async def __aexit__(self, *_exc: Any) -> None:
                if isinstance(nxt, FakeWebSocket):
                    await nxt.close()

        return _WSContext()


def _default_rpc_handler(
    *,
    mak: str = "1234567890",
    reject_schema_17: bool = False,
    scheduled: list[dict[str, Any]] | None = None,
) -> Any:
    """Script a realistic Series 4 Premiere Mind WS responder."""
    monitor_rpc_ids: dict[str, str] = {}

    def handler(
        headers: dict[str, str], body: dict[str, Any], ws: FakeWebSocket
    ) -> dict[str, Any] | None:
        req_type = headers["RequestType"]
        if headers.get("ResponseCount") == "multiple":
            monitor_rpc_ids[req_type] = headers["RpcId"]
        ws.monitor_rpc_ids = monitor_rpc_ids  # type: ignore[attr-defined]

        if req_type == "bodyAuthenticate":
            key = body.get("credential", {}).get("key")
            if key == mak:
                return {
                    "type": "bodyAuthenticateResponse",
                    "status": "success",
                    "mediaAccessKey": mak,
                }
            return {
                "type": "bodyAuthenticateResponse",
                "status": "failure",
                "message": "Authentication failed",
                "mediaAccessKey": "",
            }

        if req_type == "bodyConfigSearch":
            if reject_schema_17 and headers.get("SchemaVersion") == "17":
                return {
                    "type": "error",
                    "code": "routingError",
                    "text": "Unsupported schema version",
                }
            config: dict[str, Any] = {
                "bodyId": "tsn:7460000000000A0",
                "softwareVersion": "20.7.4d.RC15-746-2-746",
                "userDiskSize": "2000000000",
                "userDiskUsed": "500000000",
            }
            # Like the Premiere: maxMindVersion only from schema 19 on.
            if int(headers.get("SchemaVersion", "0")) >= MIND_SCHEMA_VERSION_QUERY:
                config["maxMindVersion"] = 25
            return {"type": "bodyConfigList", "bodyConfig": [config]}

        if req_type == "tunerStateEventRegister":
            return {
                "type": "tunerStateEvent",
                "state": [
                    {
                        "tunerId": "foreground",
                        "channel": {"channelNumber": "7-1", "callSign": "KTBCDT"},
                        "offer": {
                            "title": "Good Day Austin",
                            "description": "Morning news",
                            "duration": 3600,
                            "offerId": "tivo:of.1",
                            "channel": {"channelNumber": "7-1", "callSign": "KTBCDT"},
                        },
                    },
                    {
                        "tunerId": "background",
                        "channel": {"channelNumber": "7-2", "callSign": "KTBCDT2"},
                        "offer": {"title": "Classic Movie", "duration": 7200},
                    },
                ],
            }

        if req_type == "whatsOnSearch":
            return {
                "type": "whatsOnList",
                "whatsOn": [
                    {
                        "playbackType": "liveCache",
                        "channelIdentifier": {"channelNumber": "7-1"},
                    }
                ],
            }

        if req_type == "videoPlaybackInfoEventRegister":
            return {
                "type": "videoPlaybackInfoEvent",
                "begin": "0",
                "end": "1800000",
                "position": "1800000",
                "speed": 100,
            }

        if req_type == "recordingSearch":
            if body.get("state") == ["inProgress"]:
                return {"type": "recordingList", "isTop": True, "isBottom": True}
            if body.get("state") == ["scheduled"]:
                return {
                    "type": "recordingList",
                    "recording": scheduled or [],
                }
            if body.get("recordingId") == ["tivo:rc.42"]:
                return {
                    "type": "recordingList",
                    "recording": [
                        {
                            "recordingId": "tivo:rc.42",
                            "title": "Community",
                            "subtitle": "Intermediate Documentary Filmmaking",
                            "description": "Pierce fakes a crisis.",
                            "channel": {"channelNumber": "31-3", "callSign": "KGB"},
                            "duration": 1800,
                            "state": "complete",
                        }
                    ],
                }
            return {"type": "recordingList"}

        if req_type == "channelSearch":
            return {
                "type": "channelList",
                "channel": [
                    {
                        "channelNumber": "7-1",
                        "callSign": "KTBCDT",
                        "affiliate": "Fox Affiliate",
                        "stationId": "tivo:st.1",
                        "isDigital": True,
                        "isHdtv": True,
                        "isFavorite": True,
                        "isHidden": False,
                    },
                    {
                        "channelNumber": "99-1",
                        "callSign": "HIDDEN",
                        "isHidden": True,
                    },
                    {"channelNumber": "bad", "callSign": "BAD"},
                ],
            }

        if req_type == "gridRowSearch":
            return {
                "type": "gridRowList",
                "gridRow": [
                    {
                        "channel": {"channelNumber": "7-1", "callSign": "KTBCDT"},
                        "offer": [{"title": "Good Day Austin", "duration": 3600}],
                    }
                ],
            }

        if req_type == "recordingFolderItemSearch":
            if body.get("parentRecordingFolderItemId") == "tivo:rf.100":
                return {
                    "type": "recordingFolderItemList",
                    "recordingFolderItem": [
                        {
                            "recordingFolderItemId": "tivo:rf.101",
                            "childRecordingId": "tivo:rc.101",
                            "title": "Super Bowl LX",
                            "percentWatched": 15,
                        }
                    ],
                }
            return {
                "type": "recordingFolderItemList",
                "recordingFolderItem": [
                    {
                        "recordingFolderItemId": "tivo:rf.100",
                        "folderType": "series",
                        "folderItemCount": 3,
                        "newItems": 2,
                        "title": "NFL Playoff",
                    },
                    {
                        "recordingFolderItemId": "tivo:rf.0",
                        "folderType": "suggestion",
                        "folderItemCount": 942,
                        "title": "TiVo Suggestions",
                    },
                ],
            }

        if req_type in ("uiNavigate", "videoPlaybackPositionSet"):
            if body.get("offset") == 999999:
                return {"type": "error", "code": "badArgument", "text": "Out of range"}
            return {"type": "success"}

        return {"type": "error", "code": "routingError", "text": f"Unknown {req_type}"}

    return handler


def test_mrpc_encode_decode_roundtrip() -> None:
    """MRPC/2 frame encoding computes byte lengths (+2 for header separator) and decodes cleanly."""
    frame = encode_mrpc_frame(
        7,
        "bodyConfigSearch",
        {"bodyId": "tsn:ABC"},
        schema=17,
        session_id=0x1234,
        monitor=True,
    )
    start_line, rest = frame.split("\r\n", 1)
    hdr_block, body_str = rest.split("\r\n\r\n", 1)
    parts = start_line.split(" ")
    assert parts[0] == "MRPC/2"
    assert int(parts[1]) == len(hdr_block.encode("utf-8")) + 4  # trailing \r\n + separator \r\n
    assert int(parts[2]) == len(body_str.encode("utf-8"))

    headers, body = decode_mrpc_frame(frame.encode("utf-8"))
    assert headers["RpcId"] == "7"
    assert headers["ResponseCount"] == "multiple"
    assert headers["BodyId"] == "tsn:ABC"
    assert body == {"bodyId": "tsn:ABC", "type": "bodyConfigSearch"}


def test_decode_mrpc_invalid_json_raises() -> None:
    """Malformed JSON in an MRPC/2 frame raises TivoMindConnectionError."""
    with pytest.raises(TivoMindConnectionError):
        decode_mrpc_frame("MRPC/2 10 4\r\nRpcId: 1\r\n\r\n{bad")


def test_mind_state_helpers() -> None:
    """MindState computes disk percentage, foreground tuner, and current program."""
    empty = MindState()
    assert empty.disk_usage_percent is None
    assert empty.foreground_tuner is None
    assert empty.current_program is None

    live_prog = MindProgram(title="Live News", channel="7.1", call_sign="KTBCDT")
    bg_prog = MindProgram(title="Movie", channel="7.2", call_sign="KTBCDT2")
    rec = MindRecording(
        recording_id="tivo:rc.1",
        title="Recorded Show",
        subtitle="Pilot",
        channel="36.1",
        duration=3600,
    )

    state = MindState(
        connected=True,
        disk_used_kb=267909120,
        disk_size_kb=1922744016,
        playback_type="liveCache",
        playing_channel="7.2",
        tuners=(
            MindTunerState("background", "7.2", "KTBCDT2", bg_prog),
            MindTunerState("foreground", "7.1", "KTBCDT", live_prog),
        ),
    )
    assert state.disk_usage_percent == 13.9
    assert state.foreground_tuner is not None
    assert state.foreground_tuner.channel == "7.1"
    assert state.current_program == bg_prog

    # Recording playback overrides tuner offer
    rec_state = MindState(
        playback_type="recording",
        playing_recording_id="tivo:rc.1",
        playing_recording=rec,
    )
    assert rec_state.current_program is not None
    assert rec_state.current_program.title == "Recorded Show"
    assert rec_state.current_program.subtitle == "Pilot"


async def test_validate_mind_connection_success_and_schema_fallback() -> None:
    """validate_mind_connection returns bodyId and falls back to schema 14 when 17 is rejected."""
    ws = FakeWebSocket(_default_rpc_handler(reject_schema_17=True))
    session = FakeSession([ws])

    body_id = await validate_mind_connection(session, "192.168.42.83", "1234567890")
    assert body_id == "tsn:7460000000000A0"
    cfg_calls = [h for h, _ in ws.sent if h["RequestType"] == "bodyConfigSearch"]
    assert [c["SchemaVersion"] for c in cfg_calls] == ["17", str(MIND_SCHEMA_FALLBACK)]


async def test_validate_mind_connection_errors() -> None:
    """validate_mind_connection maps bad MAK to AuthError and WS failure to ConnectionError."""
    with pytest.raises(TivoMindAuthError):
        await validate_mind_connection(FakeSession([]), "192.168.42.83", "   ")

    ws_bad = FakeWebSocket(_default_rpc_handler(mak="9999999999"))
    with pytest.raises(TivoMindAuthError):
        await validate_mind_connection(FakeSession([ws_bad]), "192.168.42.83", "1234567890")

    session_err = FakeSession([aiohttp.ClientConnectionError("refused")])
    with pytest.raises(TivoMindConnectionError):
        await validate_mind_connection(session_err, "192.168.42.83", "1234567890")


async def test_mind_client_push_monitors_and_queries(caplog: pytest.LogCaptureFixture) -> None:
    """TivoMindClient subscribes to all 4 monitors, handles pushes, and runs on-demand queries."""
    caplog.set_level(logging.DEBUG)
    ws = FakeWebSocket(
        _default_rpc_handler(
            scheduled=[
                {
                    "recordingId": "tivo:rc.99",
                    "title": "Upcoming Show",
                    "channel": {"channelNumber": "36-1", "callSign": "KXANDT"},
                    "actualStartTime": "2026-12-02 18:00:00",
                    "state": "scheduled",
                }
            ]
        )
    )
    session = FakeSession([ws])
    updates: list[MindState] = []

    client = TivoMindClient(
        session,
        "192.168.42.83",
        "1234567890",
        on_state_change=updates.append,
        periodic_refresh_interval=0,
        playback_notify_interval=60.0,
    )
    await client.start()

    # Wait until initial monitors + scheduled refresh complete
    for _ in range(50):
        if client.connected and client.state.scheduled:
            break
        await asyncio.sleep(0.01)

    assert client.connected is True
    assert client.state.body_id == "tsn:7460000000000A0"
    assert client.state.disk_usage_percent == 25.0
    assert client.state.playback_type == "liveCache"
    assert client.state.current_program is not None
    assert client.state.current_program.title == "Good Day Austin"
    assert len(client.state.scheduled) == 1
    assert client.state.scheduled[0].channel == "36.1"

    # Never log the MAK
    assert "1234567890" not in caplog.text

    monitor_ids = ws.monitor_rpc_ids  # type: ignore[attr-defined]

    # Push recording playback -> auto-resolves recordingSearch metadata
    ws.push_response(
        monitor_ids["whatsOnSearch"],
        {
            "type": "whatsOnList",
            "whatsOn": [
                {
                    "playbackType": "recording",
                    "recordingId": "tivo:rc.42",
                    "channelIdentifier": {"channelNumber": "31-3"},
                }
            ],
        },
        is_final=False,
    )
    for _ in range(50):
        if client.state.playing_recording is not None:
            break
        await asyncio.sleep(0.01)
    assert client.state.playing_recording is not None
    assert client.state.playing_recording.title == "Community"
    assert client.state.current_program is not None
    assert client.state.current_program.subtitle == "Intermediate Documentary Filmmaking"

    # Playback coalescing: steady 1x tick suppressed; speed=0 notifies immediately
    before_count = len(updates)
    ws.push_response(
        monitor_ids["videoPlaybackInfoEventRegister"],
        {
            "type": "videoPlaybackInfoEvent",
            "begin": "0",
            "end": "1800000",
            "position": "1801000",
            "speed": 100,
        },
        is_final=False,
    )
    await asyncio.sleep(0.02)
    assert len(updates) == before_count  # coalesced!

    ws.push_response(
        monitor_ids["videoPlaybackInfoEventRegister"],
        {
            "type": "videoPlaybackInfoEvent",
            "begin": "0",
            "end": "1800000",
            "position": "1801000",
            "speed": 0,
        },
        is_final=False,
    )
    await asyncio.sleep(0.02)
    assert len(updates) == before_count + 1
    assert isinstance(client.state.playback, MindPlaybackInfo)
    assert client.state.playback.speed == 0

    # Push active recording start -> updates in_progress
    ws.push_response(
        monitor_ids["recordingSearch"],
        {
            "type": "recordingList",
            "recording": [
                {
                    "recordingId": "tivo:rc.55",
                    "title": "Live Recording",
                    "channel": {"channelNumber": "7-1", "callSign": "KTBCDT"},
                    "state": "inProgress",
                }
            ],
        },
        is_final=False,
    )
    for _ in range(50):
        if client.state.in_progress:
            break
        await asyncio.sleep(0.01)
    assert len(client.state.in_progress) == 1
    assert client.state.in_progress[0].title == "Live Recording"

    # On-demand queries & mutations
    channels = await client.async_get_channels()
    assert len(channels) == 1  # hidden & invalid filtered out
    assert channels[0].channel == "7.1"
    assert channels[0].is_favorite is True

    grid = await client.async_get_grid_now(anchor_channel="7.1", row_count=80)
    assert len(grid) == 1
    assert grid[0][0].channel == "7.1"
    assert grid[0][1] is not None
    assert grid[0][1].title == "Good Day Austin"
    grid_calls = [b for h, b in ws.sent if h["RequestType"] == "gridRowSearch"]
    assert grid_calls[-1]["count"] == 50

    root_items = await client.async_get_folder_items(count=100)
    assert len(root_items) == 2
    assert root_items[0].is_folder is True
    assert root_items[1].is_suggestion is True
    folder_calls = [b for h, b in ws.sent if h["RequestType"] == "recordingFolderItemSearch"]
    assert folder_calls[-1]["count"] == 50

    sub_items = await client.async_get_folder_items(parent_folder_id="tivo:rf.100")
    assert len(sub_items) == 1
    assert sub_items[0].child_recording_id == "tivo:rc.101"

    await client.async_play_recording("tivo:rc.101")
    await client.async_seek(120000)

    with pytest.raises(TivoMindCommandError) as exc_info:
        await client.async_seek(999999)
    assert exc_info.value.code == "badArgument"

    await client.stop()
    assert client.connected is False


async def test_mind_client_reconnects_and_stops_on_auth_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Transient disconnect reconnects and logs recovery; auth failure halts loop."""
    caplog.set_level(logging.INFO)
    ws1 = FakeWebSocket(_default_rpc_handler())
    ws2 = FakeWebSocket(_default_rpc_handler())
    session = FakeSession([aiohttp.ClientConnectionError("down"), ws1, ws2])

    client = TivoMindClient(
        session,
        "192.168.42.83",
        "1234567890",
        reconnect_base_delay=0.01,
        reconnect_max_delay=0.02,
        periodic_refresh_interval=0,
    )
    await client.start()

    for _ in range(100):
        if client.connected:
            break
        await asyncio.sleep(0.01)
    assert client.connected is True
    assert "unavailable" in caplog.text.lower()
    assert "reconnected" in caplog.text.lower()

    # Drop ws1 -> should reconnect on ws2
    ws1.push_close()
    for _ in range(100):
        if len(session.connect_calls) >= 3 and client.connected:
            break
        await asyncio.sleep(0.01)
    assert client.connected is True
    await client.stop()

    # Auth failure should halt without spinning forever and fire on_auth_error once
    ws_bad = FakeWebSocket(_default_rpc_handler(mak="9999999999"))
    bad_session = FakeSession([ws_bad])
    auth_errors = 0

    def _on_auth_err() -> None:
        nonlocal auth_errors
        auth_errors += 1

    bad_client = TivoMindClient(
        bad_session,
        "192.168.42.83",
        "1234567890",
        on_auth_error=_on_auth_err,
        reconnect_base_delay=0.01,
        periodic_refresh_interval=0,
    )
    await bad_client.start()
    for _ in range(50):
        if bad_client._runner_task is not None and bad_client._runner_task.done():
            break
        await asyncio.sleep(0.01)
    assert bad_client.connected is False
    assert len(bad_session.connect_calls) == 1
    assert auth_errors == 1
    await bad_client.stop()


async def test_mind_client_callback_and_malformed_frames_survive(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Raising callbacks, non-text WS messages, malformed frames, and bad push events survive."""
    ws = FakeWebSocket(_default_rpc_handler())
    session = FakeSession([ws])

    def _boom_callback(_state: MindState) -> None:
        raise RuntimeError("mind callback boom")

    client = TivoMindClient(
        session,
        "192.168.42.83",
        "1234567890",
        reconnect_base_delay=0.01,
        periodic_refresh_interval=0,
    )
    client.set_state_callback(_boom_callback)

    with caplog.at_level(logging.ERROR, logger="custom_components.tivo.mind_client"):
        await client.start()
        for _ in range(100):
            if client.connected:
                break
            await asyncio.sleep(0.01)
        assert client.connected is True

        # Non-text WS frame, malformed MRPC frame, and frame missing RpcId are ignored.
        ws._incoming.put_nowait(FakeWSMessage(aiohttp.WSMsgType.PING, b""))
        ws.push_text("NOT_MRPC garbage")
        ws.push_text("MRPC/2 16 2\r\nType: response\r\n\r\n{}")

        # A monitor handler exception does not tear down the session.
        monitor_ids = {
            h["RequestType"]: int(h["RpcId"])
            for h, _ in ws.sent
            if h.get("ResponseCount") == "multiple"
        }
        orig_handler = client._handle_monitor_event
        exploded = False

        def _flaky_monitor(name: str, body: dict[str, Any]) -> None:
            nonlocal exploded
            if not exploded:
                exploded = True
                raise ValueError("bad monitor payload")
            orig_handler(name, body)

        client._handle_monitor_event = _flaky_monitor  # type: ignore[method-assign]
        ws.push_response(
            monitor_ids["whatsOnSearch"],
            {"type": "whatsOnList", "whatsOn": [{"playbackType": "idle"}]},
            is_final=False,
        )
        for _ in range(50):
            if exploded:
                break
            await asyncio.sleep(0.01)
        assert exploded is True

        # Session is still alive and serves RPCs cleanly.
        channels = await client.async_get_channels()
        assert len(channels) == 1
        assert client._runner_task is not None
        assert not client._runner_task.done()

        await client.stop()

    assert client.connected is False
    assert "Error in TiVo Mind state callback" in caplog.text
    assert "Error handling TiVo Mind monitor" in caplog.text


async def test_mind_client_unexpected_loop_error_reconnects(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unexpected non-network error in _run_loop logs, backs off, and reconnects."""
    ws = FakeWebSocket(_default_rpc_handler())
    session = FakeSession([RuntimeError("unexpected ws bug"), ws])

    client = TivoMindClient(
        session,
        "192.168.42.83",
        "1234567890",
        reconnect_base_delay=0.01,
        reconnect_max_delay=0.02,
        periodic_refresh_interval=0,
    )

    with caplog.at_level(logging.ERROR, logger="custom_components.tivo.mind_client"):
        await client.start()
        try:
            for _ in range(100):
                if client.connected:
                    break
                await asyncio.sleep(0.01)
            assert client.connected is True
            assert len(session.connect_calls) == 2
        finally:
            await client.stop()

    assert "Unexpected error in TiVo Mind WebSocket loop" in caplog.text


async def test_mind_client_logs_why_a_session_ended(caplog: pytest.LogCaptureFixture) -> None:
    """Errors, closing frames and clean closes end the session with a debug line each."""
    caplog.set_level(logging.DEBUG, logger="custom_components.tivo.mind_client")
    sockets = [FakeWebSocket(_default_rpc_handler()) for _ in range(4)]
    session = FakeSession(list(sockets))
    client = TivoMindClient(
        session,
        "192.168.42.83",
        "1234567890",
        reconnect_base_delay=0.01,
        reconnect_max_delay=0.02,
        periodic_refresh_interval=0,
    )

    async def _connected_on(n: int) -> None:
        for _ in range(200):
            if len(session.connect_calls) >= n and client.connected:
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"never connected on socket {n}")

    await client.start()
    try:
        await _connected_on(1)
        sockets[0]._incoming.put_nowait(
            FakeWSMessage(aiohttp.WSMsgType.ERROR, ConnectionResetError("reset by peer"))
        )
        await _connected_on(2)
        assert "WebSocket error at 192.168.42.83:1502: reset by peer" in caplog.text

        sockets[1]._incoming.put_nowait(FakeWSMessage(aiohttp.WSMsgType.CLOSING, None))
        await _connected_on(3)

        sockets[2].close_code = 1006
        sockets[2].push_close()
        await _connected_on(4)
        assert "closed (code 1006, no error); reconnecting" in caplog.text
        assert caplog.text.count("; reconnecting") == 3
    finally:
        await client.stop()


def test_playback_event_coalescing_and_immediate_triggers() -> None:
    """Steady 1x playback ticks are coalesced while speed changes and seeks notify immediately."""
    client = TivoMindClient(FakeSession([]), "192.168.42.83", "1234567890")
    assert client._playback_notify_interval == 300.0

    notified: list[MindPlaybackInfo | None] = []
    client.set_state_callback(lambda state: notified.append(state.playback))

    # First playback event always notifies.
    client._handle_playback_event(
        {
            "type": "videoPlaybackInfoEvent",
            "begin": 0,
            "end": 1_800_000,
            "position": 100_000,
            "speed": 100,
        }
    )
    assert len(notified) == 1

    # Steady 1x progression 1 s later is coalesced (no recorder write).
    client._handle_playback_event(
        {
            "type": "videoPlaybackInfoEvent",
            "begin": 0,
            "end": 1_800_000,
            "position": 101_000,
            "speed": 100,
        }
    )
    assert len(notified) == 1
    assert client.state.playback is not None
    assert client.state.playback.position_ms == 101_000

    # Seek (> 4 s jump) notifies immediately.
    client._handle_playback_event(
        {
            "type": "videoPlaybackInfoEvent",
            "begin": 0,
            "end": 1_800_000,
            "position": 131_000,
            "speed": 100,
        }
    )
    assert len(notified) == 2

    # Pause (speed change) notifies immediately.
    client._handle_playback_event(
        {
            "type": "videoPlaybackInfoEvent",
            "begin": 0,
            "end": 1_800_000,
            "position": 131_000,
            "speed": 0,
        }
    )
    assert len(notified) == 3
    assert notified[-1] is not None
    assert notified[-1].speed == 0


async def test_initial_scheduled_refresh_error_keeps_session_connected() -> None:
    """An MRPC error from initial scheduled recordingSearch must not tear down the session."""
    base_handler = _default_rpc_handler()
    scheduled_calls = 0

    def _handler(
        headers: dict[str, str], body: dict[str, Any], ws: FakeWebSocket
    ) -> dict[str, Any] | None:
        nonlocal scheduled_calls
        if headers.get("RequestType") == "recordingSearch" and body.get("state") == ["scheduled"]:
            scheduled_calls += 1
            return {
                "type": "error",
                "code": "internalError",
                "text": "To-Do list busy",
            }
        return base_handler(headers, body, ws)

    ws = FakeWebSocket(_handler)
    session = FakeSession([ws])
    client = TivoMindClient(
        session,
        "192.168.42.83",
        "1234567890",
        reconnect_base_delay=0.01,
        periodic_refresh_interval=0.02,
    )
    await client.start()
    try:
        # Wait for initial connect + at least one periodic refresh cycle.
        for _ in range(100):
            if client.connected and scheduled_calls >= 2:
                break
            await asyncio.sleep(0.01)

        assert client.connected is True
        assert scheduled_calls >= 2
        assert len(session.connect_calls) == 1
        assert client.state.scheduled == ()
        # Live RPCs still work over the same WebSocket.
        channels = await client.async_get_channels()
        assert len(channels) == 1
    finally:
        await client.stop()


async def test_collection_image_resolution_filtering_and_caching() -> None:
    """collectionSearch filters out 1x1 third-party VOD banners, upgrades to HTTPS, and caches."""
    base_handler = _default_rpc_handler()
    collection_calls: list[str] = []

    def _handler(
        headers: dict[str, str], body: dict[str, Any], ws: FakeWebSocket
    ) -> dict[str, Any] | None:
        if headers.get("RequestType") == "collectionSearch":
            cid = str(body.get("collectionId", ""))
            collection_calls.append(cid)
            if cid == "tivo:cl.515":
                return {
                    "type": "collectionList",
                    "collection": [
                        {
                            "collectionId": cid,
                            "image": [
                                {
                                    "imageUrl": "http://atlanticbbpubfevip.pa.vod.atlanticbb.net:8080/bad.bmp",
                                    "width": 1,
                                    "height": 1,
                                },
                                {
                                    "imageUrl": "http://i.tivo.com/images-production/collection/515/small_100x75.jpg",
                                    "width": 100,
                                    "height": 75,
                                },
                                {
                                    "imageUrl": "http://i.tivo.com/images-production/collection/515/banner_360x270.jpg",
                                    "width": 360,
                                    "height": 270,
                                },
                            ],
                        }
                    ],
                }
            return {"type": "collectionList", "collection": [{"collectionId": cid, "image": []}]}
        if (
            headers.get("RequestType") == "recordingSearch"
            and body.get("recordingId") == ["tivo:rc.77"]
        ):
            return {
                "type": "recordingList",
                "recording": [
                    {
                        "recordingId": "tivo:rc.77",
                        "title": "Super Bowl",
                        "collectionId": "tivo:cl.515",
                        "channel": {"channelNumber": "7-1", "callSign": "KTBCDT"},
                        "duration": 3600,
                    }
                ],
            }
        return base_handler(headers, body, ws)

    ws = FakeWebSocket(_handler)
    session = FakeSession([ws])
    client = TivoMindClient(
        session,
        "192.168.42.83",
        "1234567890",
        reconnect_base_delay=0.01,
        periodic_refresh_interval=0,
    )
    await client.start()
    try:
        for _ in range(100):
            if client.connected:
                break
            await asyncio.sleep(0.01)
        assert client.connected is True

        # Concurrent lookups for the same collectionId deduplicate to a single RPC.
        url1, url2 = await asyncio.gather(
            client.async_get_collection_image("tivo:cl.515"),
            client.async_get_collection_image("tivo:cl.515"),
        )
        expected = "https://i.tivo.com/images-production/collection/515/banner_360x270.jpg"
        assert url1 == expected
        assert url2 == expected
        assert collection_calls == ["tivo:cl.515"]

        # Subsequent lookup hits cache (no extra RPC).
        assert await client.async_get_collection_image("tivo:cl.515") == expected
        assert collection_calls == ["tivo:cl.515"]

        # Empty collection caches None so it isn't queried again.
        assert await client.async_get_collection_image("tivo:cl.empty") is None
        assert await client.async_get_collection_image("tivo:cl.empty") is None
        assert collection_calls == ["tivo:cl.515", "tivo:cl.empty"]

        # Playing a recording with collectionId resolves artwork onto current_program.
        monitor_ids = {
            h["RequestType"]: int(h["RpcId"])
            for h, _ in ws.sent
            if h.get("ResponseCount") == "multiple"
        }
        ws.push_response(
            monitor_ids["whatsOnSearch"],
            {
                "type": "whatsOnList",
                "whatsOn": [{"playbackType": "recording", "recordingId": "tivo:rc.77"}],
            },
            is_final=False,
        )
        for _ in range(50):
            if (
                client.state.current_program is not None
                and client.state.current_program.image_url == expected
            ):
                break
            await asyncio.sleep(0.01)
        assert client.state.current_program is not None
        assert client.state.current_program.image_url == expected
    finally:
        await client.stop()


async def test_collection_image_cancel_and_error_paths() -> None:
    """A cancelled lookup releases its waiters and command errors are cached (review finding 17)."""
    base_handler = _default_rpc_handler()
    collection_calls: list[str] = []

    def _handler(
        headers: dict[str, str], body: dict[str, Any], ws: FakeWebSocket
    ) -> dict[str, Any] | None:
        if headers.get("RequestType") == "collectionSearch":
            cid = str(body.get("collectionId", ""))
            collection_calls.append(cid)
            if cid == "tivo:cl.slow":
                return None  # never answered
            return {"type": "error", "code": "notFound", "text": "no such collection"}
        return base_handler(headers, body, ws)

    ws = FakeWebSocket(_handler)
    session = FakeSession([ws])
    client = TivoMindClient(
        session,
        "192.168.42.83",
        "1234567890",
        reconnect_base_delay=0.01,
        periodic_refresh_interval=0,
    )
    await client.start()
    try:
        for _ in range(100):
            if client.connected:
                break
            await asyncio.sleep(0.01)
        assert client.connected is True

        # The owner of the in-flight lookup is cancelled; its waiter must still finish.
        owner = asyncio.create_task(client.async_get_collection_image("tivo:cl.slow"))
        await asyncio.sleep(0.01)
        waiter = asyncio.create_task(client.async_get_collection_image("tivo:cl.slow"))
        await asyncio.sleep(0.01)
        owner.cancel()
        assert await asyncio.wait_for(waiter, timeout=1) is None
        assert "tivo:cl.slow" not in client._collection_image_inflight

        # Cancellation isn't cached, so a later lookup retries.
        retry = asyncio.create_task(client.async_get_collection_image("tivo:cl.slow"))
        await asyncio.sleep(0.01)
        assert collection_calls == ["tivo:cl.slow", "tivo:cl.slow"]
        retry.cancel()

        # A cancelled waiter doesn't cancel the shared lookup for the owner.
        owner2 = asyncio.create_task(client.async_get_collection_image("tivo:cl.slow"))
        await asyncio.sleep(0.01)
        waiter2 = asyncio.create_task(client.async_get_collection_image("tivo:cl.slow"))
        await asyncio.sleep(0.01)
        waiter2.cancel()
        await asyncio.sleep(0.01)
        assert not owner2.done()
        owner2.cancel()

        # An error reply from the box is cached, so it isn't queried again.
        assert await client.async_get_collection_image("tivo:cl.err") is None
        assert await client.async_get_collection_image("tivo:cl.err") is None
        assert collection_calls.count("tivo:cl.err") == 1
    finally:
        await client.stop()


def test_parsers_reject_malformed_payloads() -> None:
    """Parsers and image pickers skip malformed Mind payloads instead of raising."""
    headers, body = decode_mrpc_frame(
        "MRPC/2 12 2\r\nRpcId: 1\r\n\r\n[]"
    )
    assert headers["RpcId"] == "1"
    assert body == {}

    assert _safe_int(True) is None
    assert _safe_int([1]) is None
    assert _safe_int("12") == 12

    assert _select_best_tivo_image("nope") is None
    assert _select_best_tivo_image(["junk", {"imageUrl": 5}]) is None

    # Non-TiVo artwork is a fallback: the first one at least 100 px wide.
    assert _extract_image_url({"image": "nope"}) is None
    assert (
        _extract_image_url(
            {
                "image": [
                    "junk",
                    {"imageUrl": None},
                    {"imageUrl": "http://vod.example/tiny.jpg", "width": 1},
                    {"imageUrl": "http://vod.example/poster.jpg", "width": 300},
                ]
            }
        )
        == "http://vod.example/poster.jpg"
    )
    tiny = {"imageUrl": "http://vod.example/x.jpg", "width": 2}
    assert _extract_image_url({"image": [tiny]}) is None

    assert _parse_program({"title": "  "}) is None
    assert _parse_recording({"title": "No id"}) is None
    assert _parse_folder_item({"recordingFolderItemId": "tivo:rf.1"}) is None
    assert _parse_tuner_states({"state": "nope"}) == ()
    assert _parse_tuner_states({"state": ["junk"]}) == ()


def test_current_program_falls_back_to_foreground_tuner() -> None:
    """With no tuner on the playing channel, the foreground tuner's program is current."""
    prog = MindProgram(title="Live News", channel="7.1")
    state = MindState(
        playback_type="liveCache",
        playing_channel="9.1",
        tuners=(MindTunerState("foreground", "7.1", "KTBCDT", prog),),
    )
    assert state.current_program == prog


async def _connected_client(handler: Any, **kwargs: Any) -> tuple[TivoMindClient, FakeWebSocket]:
    ws = FakeWebSocket(handler)
    client = TivoMindClient(
        FakeSession([ws]),
        "192.168.42.83",
        "1234567890",
        reconnect_base_delay=0.01,
        periodic_refresh_interval=0,
        **kwargs,
    )
    await client.start()
    for _ in range(100):
        if client.connected:
            break
        await asyncio.sleep(0.01)
    assert client.connected
    return client, ws


def _monitor_ids(ws: FakeWebSocket) -> dict[str, int]:
    return {
        h["RequestType"]: int(h["RpcId"])
        for h, _ in ws.sent
        if h.get("ResponseCount") == "multiple"
    }


async def _until(cond: Any) -> None:
    for _ in range(100):
        if cond():
            return
        await asyncio.sleep(0.01)
    assert cond()


async def test_live_tv_artwork_resolves_onto_tuners_and_recording() -> None:
    """A tuner offer's collectionId resolves to artwork on the tuner, then comes from the cache."""
    base = _default_rpc_handler()
    image = "https://i.tivo.com/images-production/collection/9/banner_360x270.jpg"
    searches: list[str] = []

    def _handler(headers: dict[str, str], body: dict[str, Any], ws: FakeWebSocket) -> Any:
        if headers["RequestType"] == "collectionSearch":
            searches.append(body["collectionId"])
            return {
                "type": "collectionList",
                "collection": [{"image": [{"imageUrl": image, "width": 360, "height": 270}]}],
            }
        return base(headers, body, ws)

    client, ws = await _connected_client(_handler)
    try:
        assert client.host == "192.168.42.83"
        assert client.port == 1502
        tuner_id = _monitor_ids(ws)["tunerStateEventRegister"]
        offer = {
            "title": "Evening News",
            "collectionId": "tivo:cl.9",
            "channel": {"channelNumber": "7-1", "callSign": "KTBCDT"},
        }
        event = {
            "type": "tunerStateEvent",
            "state": [
                {
                    "tunerId": "foreground",
                    "channel": {"channelNumber": "7-1", "callSign": "KTBCDT"},
                    "offer": offer,
                }
            ],
        }
        # Ignored: monitor errors and empty tuner events.
        ws.push_response(tuner_id, {"type": "error", "code": "x"}, is_final=False)
        ws.push_response(tuner_id, {"type": "tunerStateEvent", "state": []}, is_final=False)
        ws.push_response(tuner_id, event, is_final=False)
        await _until(
            lambda: client.state.tuners
            and client.state.tuners[0].program is not None
            and client.state.tuners[0].program.image_url == image
        )
        assert searches == ["tivo:cl.9"]

        # The next tuner event for the same show takes the artwork from the cache.
        ws.push_response(tuner_id, event, is_final=False)
        await asyncio.sleep(0.05)
        assert client.state.tuners[0].program.image_url == image
        assert searches == ["tivo:cl.9"]

        # A malformed whatsOn event changes nothing.
        ws.push_response(
            _monitor_ids(ws)["whatsOnSearch"],
            {"type": "whatsOnList", "whatsOn": []},
            is_final=False,
        )
        await asyncio.sleep(0.02)
        assert client.state.playback_type == "liveCache"
    finally:
        await client.stop()


async def test_resolve_now_playing_image_updates_playing_recording() -> None:
    """Artwork resolved for a collection also lands on the playing recording."""
    image = "https://i.tivo.com/images-production/collection/5/banner.jpg"
    client, _ws = await _connected_client(_default_rpc_handler())
    try:
        rec = MindRecording(recording_id="tivo:rc.5", title="Parade", collection_id="tivo:cl.5")
        client._update_state(playing_recording_id="tivo:rc.5", playing_recording=rec)
        client._cache_collection_image("tivo:cl.5", image)
        await client._resolve_now_playing_image("tivo:cl.5")
        assert client.state.playing_recording is not None
        assert client.state.playing_recording.image_url == image

        # Nothing to resolve: no-ops.
        client._cache_collection_image("tivo:cl.none", None)
        await client._resolve_now_playing_image("tivo:cl.none")
        assert await client.async_get_collection_image("") is None
    finally:
        await client.stop()
    # Disconnected: no lookup.
    assert await client.async_get_collection_image("tivo:cl.other") is None


async def test_fetch_playing_recording_tolerates_bad_replies() -> None:
    """recordingSearch errors, empty lists and unparsable entries leave state alone."""
    base = _default_rpc_handler()
    replies: dict[str, Any] = {
        "tivo:rc.err": {"type": "error", "code": "notFound", "text": "gone"},
        "tivo:rc.empty": {"type": "recordingList", "recording": []},
        "tivo:rc.bad": {"type": "recordingList", "recording": [{"title": "no id"}]},
    }

    def _handler(headers: dict[str, str], body: dict[str, Any], ws: FakeWebSocket) -> Any:
        rec_ids = body.get("recordingId")
        if headers["RequestType"] == "recordingSearch" and rec_ids and rec_ids[0] in replies:
            return replies[rec_ids[0]]
        return base(headers, body, ws)

    client, _ws = await _connected_client(_handler)
    try:
        for rec_id in replies:
            await client._fetch_playing_recording(rec_id)
        assert client.state.playing_recording is None
    finally:
        await client.stop()
    await client._fetch_playing_recording("tivo:rc.empty")  # disconnected: returns early


async def test_grid_now_pages_and_skips_bad_rows() -> None:
    """gridRowSearch pages 50 rows at a time, anchors the first page, and skips bad rows."""
    base = _default_rpc_handler()
    payloads: list[dict[str, Any]] = []

    def _row(n: int) -> dict[str, Any]:
        return {
            "channel": {"channelNumber": f"{n}-1", "callSign": f"K{n}"},
            "offer": [{"title": f"Show {n}"}],
        }

    def _handler(headers: dict[str, str], body: dict[str, Any], ws: FakeWebSocket) -> Any:
        if headers["RequestType"] == "gridRowSearch":
            payloads.append(body)
            if "offset" not in body:
                return {"type": "gridRowList", "gridRow": [_row(n) for n in range(1, 51)]}
            return {
                "type": "gridRowList",
                "gridRow": [
                    "junk",
                    {"channel": "nope"},
                    {"channel": {"channelNumber": "bad"}},
                    {"channel": {"channelNumber": "60-1", "callSign": "K60"}},
                ],
                "isBottom": True,
            }
        if headers["RequestType"] == "channelSearch":
            ktbc = {"channelNumber": "7-1", "callSign": "KTBCDT"}
            return {"type": "channelList", "channel": ["junk", ktbc]}
        return base(headers, body, ws)

    client, _ws = await _connected_client(_handler)
    try:
        rows = await client.async_get_grid_now(anchor_channel="7.1", row_count=120)
        assert len(rows) == 51
        assert rows[-1][0].channel == "60.1"
        assert rows[-1][1] is None
        assert payloads[0]["anchorChannel"] == "7-1"
        assert payloads[1]["offset"] == 50
        assert "anchorChannel" not in payloads[1]
        assert [c.channel for c in await client.async_get_channels()] == ["7.1"]
    finally:
        await client.stop()


async def test_wrongly_typed_replies_are_tolerated() -> None:
    """Nulls and strings where Mind should send arrays and booleans don't break queries.

    A null array used to raise TypeError out of async_get_channels and
    async_get_folder_items, and a null or string flag flipped isHidden and
    isDigital ("false" is truthy).
    """
    base = _default_rpc_handler()
    replies: dict[str, Any] = {}

    def _handler(headers: dict[str, str], body: dict[str, Any], ws: FakeWebSocket) -> Any:
        reply = replies.get(headers["RequestType"])
        return reply if reply is not None else base(headers, body, ws)

    client, _ws = await _connected_client(_handler)
    try:
        replies["channelSearch"] = {"type": "channelList", "channel": None}
        assert await client.async_get_channels() == []
        replies["recordingFolderItemSearch"] = {
            "type": "recordingFolderItemList",
            "recordingFolderItem": None,
        }
        assert await client.async_get_folder_items() == []

        replies["channelSearch"] = {
            "type": "channelList",
            "channel": [
                {"channelNumber": "7-1", "callSign": "KTBCDT", "isHidden": "false"},
                {"channelNumber": "9-1", "callSign": "WGN", "isDigital": None},
                {"channelNumber": "11-1", "callSign": "KXAN", "isHidden": True},
            ],
        }
        channels = await client.async_get_channels()
        assert [(c.channel, c.is_digital) for c in channels] == [("7.1", True), ("9.1", True)]

        def _row(n: int) -> dict[str, Any]:
            return {"channel": {"channelNumber": f"{n}-1", "callSign": f"K{n}"}}

        pages = [
            {"type": "gridRowList", "gridRow": [_row(n) for n in range(1, 51)],
             "isBottom": "false"},
            {"type": "gridRowList", "gridRow": [_row(60)], "isBottom": True},
        ]
        replies["gridRowSearch"] = None

        def _grid(headers: dict[str, str], body: dict[str, Any], ws: FakeWebSocket) -> Any:
            if headers["RequestType"] == "gridRowSearch":
                return pages.pop(0)
            return _handler(headers, body, ws)

        _ws._handler = _grid
        rows = await client.async_get_grid_now(row_count=100)
        assert len(rows) == 51  # a string isBottom doesn't stop paging early

        client._handle_monitor_event("recordingSearch", {"recording": None})
        assert client.state.in_progress == ()
    finally:
        await client.stop()


def test_reader_failure_during_startup_is_retrieved(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A reader that dies before startup finishes doesn't leave an unretrieved exception.

    asyncio only reports an unretrieved exception when the task is collected, so
    nothing may keep it alive: the scenario runs on a loop of its own, and the
    client's warning is silenced, since a captured log record holds the error,
    whose traceback holds the startup frame and with it the reader task.
    """
    caplog.set_level(logging.CRITICAL, logger="custom_components.tivo.mind_client")

    class _BrokenReader(FakeWebSocket):
        async def __anext__(self) -> FakeWSMessage:
            raise RuntimeError("reader broke")

    contexts: list[dict[str, Any]] = []

    async def _scenario() -> None:
        asyncio.get_running_loop().set_exception_handler(
            lambda _loop, ctx: contexts.append(ctx)
        )
        client = TivoMindClient(
            FakeSession([_BrokenReader()]),
            "192.168.42.83",
            "1234567890",
            request_timeout=0.05,
            reconnect_base_delay=1,
            periodic_refresh_interval=0,
        )
        await client.start()
        await _until(lambda: client.state.last_error is not None)
        await client.stop()
        gc.collect()
        await asyncio.sleep(0)

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(_scenario())
    finally:
        loop.close()
    assert not [c for c in contexts if "never retrieved" in c.get("message", "")]


async def test_small_artwork_cache_eviction_and_empty_replies() -> None:
    """Small TiVo images are skipped, the image cache is bounded, and empty replies end early."""
    big = "https://i.tivo.com/images-production/x/banner_360x270.jpg"
    small = {"imageUrl": "https://i.tivo.com/s.jpg", "width": 50, "height": 50}
    assert _select_best_tivo_image([small]) is None
    assert _extract_image_url({"image": [{"imageUrl": big, "width": 360, "height": 270}]}) == big

    base = _default_rpc_handler()

    def _handler(headers: dict[str, str], body: dict[str, Any], ws: FakeWebSocket) -> Any:
        if headers["RequestType"] == "gridRowSearch":
            return {"type": "gridRowList", "gridRow": []}
        return base(headers, body, ws)

    client, _ws = await _connected_client(_handler)
    try:
        for n in range(257):
            client._cache_collection_image(f"tivo:cl.{n}", None)
        assert "tivo:cl.0" not in client._collection_images
        assert len(client._collection_images) == 256

        assert await client.async_get_grid_now() == []

        sent = len(_ws.sent)
        client._update_state(body_id="")
        await client._refresh_scheduled()
        assert len(_ws.sent) == sent
    finally:
        await client.stop()


def _refused() -> aiohttp.ClientConnectorError:
    return aiohttp.ClientConnectorError(MagicMock(), ConnectionRefusedError(61, "refused"))


def _handshake_failed() -> aiohttp.WSServerHandshakeError:
    return aiohttp.WSServerHandshakeError(
        MagicMock(), (), status=200, message="Invalid response status"
    )


@pytest.mark.parametrize("monitor", [False, True])
async def test_cancelled_call_leaves_nothing_behind(monitor: bool) -> None:
    """Cancelling an unanswered request drops its waiter and monitor entries."""
    client = TivoMindClient(FakeSession([]), "192.168.42.83", "1234567890")
    client._ws = FakeWebSocket()

    task = asyncio.create_task(client._call_raw("whatsOnSearch", {}, monitor=monitor))
    await asyncio.sleep(0)
    assert client._waiters
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not client._waiters
    assert not client._monitors


def test_mind_error_kind_classifies_failures() -> None:
    """Connection failures map to short, host-free kinds for diagnostics."""
    assert mind_error_kind(TivoMindAuthError("bad")) == "auth_rejected"
    assert mind_error_kind(_handshake_failed()) == "handshake_failed"
    assert mind_error_kind(_refused()) == "refused"
    assert mind_error_kind(ConnectionRefusedError()) == "refused"
    assert mind_error_kind(TimeoutError()) == "timeout"
    assert mind_error_kind(aiohttp.ClientConnectionError("down")) == "connection_error"
    wrapped = TivoMindConnectionError("request failed")
    wrapped.__cause__ = TimeoutError()
    assert mind_error_kind(wrapped) == "timeout"


async def test_validate_mind_connection_reports_missing_mind_service() -> None:
    """A refused port or a non-Mind handshake means the box doesn't offer port 1502."""
    for err in (_refused(), _handshake_failed()):
        with pytest.raises(TivoMindUnsupportedError):
            await validate_mind_connection(FakeSession([err]), "192.168.42.83", "1234567890")

    # A timeout stays a plain connection error: the box may just be slow.
    with pytest.raises(TivoMindConnectionError) as exc_info:
        await validate_mind_connection(
            FakeSession([TimeoutError()]), "192.168.42.83", "1234567890"
        )
    assert not isinstance(exc_info.value, TivoMindUnsupportedError)


async def test_probe_mind_port() -> None:
    """The probe completes a bare handshake, sends nothing, and classifies failures."""
    ws = FakeWebSocket()
    session = FakeSession([ws])
    assert await probe_mind_port(session, "192.168.42.83") == "open"
    assert ws.sent == []
    assert session.connect_calls[0]["protocols"] == ("com.tivo.mindrpc.2",)
    assert await probe_mind_port(FakeSession([_refused()]), "192.168.42.83") == "refused"
    assert await probe_mind_port(FakeSession([TimeoutError()]), "h") == "timeout"


async def _wait_connected(client: TivoMindClient) -> None:
    for _ in range(100):
        if client.connected:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("Mind client never connected")


async def test_mind_client_records_capabilities() -> None:
    """The client records its schema, asks once for maxMindVersion, and clears errors."""
    ws1 = FakeWebSocket(_default_rpc_handler())
    ws2 = FakeWebSocket(_default_rpc_handler())
    session = FakeSession([_refused(), ws1, ws2])
    client = TivoMindClient(
        session,
        "192.168.42.83",
        "1234567890",
        reconnect_base_delay=0.01,
        reconnect_max_delay=0.02,
        periodic_refresh_interval=0,
    )
    await client.start()
    try:
        await _wait_connected(client)
        for _ in range(100):
            if client.state.max_mind_version is not None:
                break
            await asyncio.sleep(0.01)
        assert client.state.schema_version == 17
        assert client.state.max_mind_version == 25
        assert client.state.last_error is None
        version_queries = [
            h for h, _ in ws1.sent
            if h["RequestType"] == "bodyConfigSearch"
            and h["SchemaVersion"] == str(MIND_SCHEMA_VERSION_QUERY)
        ]
        assert len(version_queries) == 1

        # A reconnect doesn't ask again.
        ws1.push_close()
        for _ in range(100):
            if len(session.connect_calls) >= 3 and client.connected:
                break
            await asyncio.sleep(0.01)
        assert client.connected
        assert not any(
            h["SchemaVersion"] == str(MIND_SCHEMA_VERSION_QUERY) for h, _ in ws2.sent
        )
    finally:
        await client.stop()


async def test_mind_client_capabilities_on_fallback_and_failures() -> None:
    """No version query on schema 14; a failed query is harmless; auth errors are kept."""
    ws = FakeWebSocket(_default_rpc_handler(reject_schema_17=True))
    client = TivoMindClient(
        FakeSession([ws]), "192.168.42.83", "1234567890", periodic_refresh_interval=0
    )
    await client.start()
    try:
        await _wait_connected(client)
        assert client.state.schema_version == MIND_SCHEMA_FALLBACK
        assert client.state.max_mind_version is None
        assert not any(h["SchemaVersion"] == "19" for h, _ in ws.sent)
    finally:
        await client.stop()

    base = _default_rpc_handler()

    def _no_version(headers: dict[str, str], body: dict[str, Any], ws: FakeWebSocket) -> Any:
        if headers["RequestType"] == "bodyConfigSearch" and headers["SchemaVersion"] == "19":
            return {"type": "error", "code": "routingError", "text": "Unsupported schema version"}
        return base(headers, body, ws)

    client = TivoMindClient(
        FakeSession([FakeWebSocket(_no_version)]),
        "192.168.42.83",
        "1234567890",
        periodic_refresh_interval=0,
    )
    await client.start()
    try:
        await _wait_connected(client)
        await asyncio.sleep(0.05)
        assert client.connected
        assert client.state.max_mind_version is None
    finally:
        await client.stop()

    # The version query times out: logged at debug, session stays up.
    def _silent_version(
        headers: dict[str, str], body: dict[str, Any], ws: FakeWebSocket
    ) -> Any:
        if headers["RequestType"] == "bodyConfigSearch" and headers["SchemaVersion"] == "19":
            return None
        return base(headers, body, ws)

    client = TivoMindClient(
        FakeSession([FakeWebSocket(_silent_version)]),
        "192.168.42.83",
        "1234567890",
        request_timeout=0.05,
        periodic_refresh_interval=0,
    )
    await client.start()
    try:
        for _ in range(100):
            if client._max_version_queried and client.connected:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)
        assert client.connected
        assert client.state.max_mind_version is None
    finally:
        await client.stop()

    bad = TivoMindClient(
        FakeSession([FakeWebSocket(_default_rpc_handler(mak="9999999999"))]),
        "192.168.42.83",
        "1234567890",
        periodic_refresh_interval=0,
    )
    await bad.start()
    for _ in range(50):
        if bad._runner_task is not None and bad._runner_task.done():
            break
        await asyncio.sleep(0.01)
    assert bad.state.last_error == "auth_rejected"
    await bad.stop()
