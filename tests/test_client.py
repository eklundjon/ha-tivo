"""Unit tests for TivoClient and validate_connection using fake asyncio streams."""

from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import Callable
from unittest.mock import MagicMock

import pytest

from custom_components.tivo.channel import ChannelStatus
from custom_components.tivo.client import (
    TivoBusyError,
    TivoClient,
    TivoCommandError,
    TivoConnectionError,
    TivoState,
    _enable_tcp_keepalive,
    validate_connection,
)


class FakeWriter:
    """Minimal asyncio.StreamWriter double backed by a write callback."""

    def __init__(
        self,
        *,
        on_write: Callable[[bytes], None] | None = None,
        sock: object | None = None,
        fail_drain: bool = False,
    ) -> None:
        self.written: list[bytes] = []
        self.closed = False
        self._on_write = on_write
        self._sock = sock
        self._fail_drain = fail_drain

    def get_extra_info(self, name: str, default: object = None) -> object:
        if name == "socket":
            return self._sock
        return default

    def write(self, data: bytes) -> None:
        self.written.append(data)
        if self._on_write is not None:
            self._on_write(data)

    async def drain(self) -> None:
        if self._fail_drain:
            raise OSError("broken pipe")

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None


def make_stream_pair(
    *,
    initial: bytes | None = None,
    eof_immediately: bool = False,
    on_write: Callable[[asyncio.StreamReader, bytes], None] | None = None,
    sock: object | None = None,
    fail_drain: bool = False,
) -> tuple[asyncio.StreamReader, FakeWriter]:
    """Build a StreamReader + FakeWriter pair for deterministic protocol tests."""
    reader = asyncio.StreamReader()
    if initial:
        reader.feed_data(initial)
    if eof_immediately:
        reader.feed_eof()

    writer = FakeWriter(
        on_write=(lambda data: on_write(reader, data)) if on_write else None,
        sock=sock,
        fail_drain=fail_drain,
    )
    return reader, writer


def make_client(open_connection, **kwargs) -> TivoClient:
    """Create a TivoClient with short test timeouts."""
    defaults = {
        "connect_timeout": 0.2,
        "busy_probe_window": 0.03,
        "start_busy_retries": 0,
        "start_busy_retry_delay": 0.01,
        "command_error_window": 0.03,
        "response_timeout": 0.2,
        "livetv_wake_timeout": 0.15,
        "livetv_wake_retry_interval": 0.01,
        "reconnect_base_delay": 0.02,
        "reconnect_max_delay": 0.05,
        "open_connection": open_connection,
    }
    defaults.update(kwargs)
    return TivoClient("192.168.42.83", **defaults)


# ── validate_connection ────────────────────────────────────────────────────────


async def test_validate_connection_live_tv() -> None:
    """Live TV returns the initial CH_STATUS and closes the socket."""
    reader, writer = make_stream_pair(initial=b"CH_STATUS 0007 0001 LOCAL\r")

    async def _open(host: str, port: int):
        assert (host, port) == ("192.168.42.83", 31339)
        return reader, writer

    status = await validate_connection("192.168.42.83", probe_window=0.05, open_connection=_open)
    assert status == ChannelStatus(
        channel="7.1", reason="LOCAL", raw="CH_STATUS 0007 0001 LOCAL"
    )
    assert writer.closed is True


async def test_validate_connection_non_live_tv_silent() -> None:
    """Open socket with silence (TiVo Central / Standby) succeeds with None."""
    reader, writer = make_stream_pair()

    async def _open(host: str, port: int):
        return reader, writer

    status = await validate_connection("192.168.42.83", probe_window=0.02, open_connection=_open)
    assert status is None
    assert writer.closed is True


async def test_validate_connection_busy_immediate_eof() -> None:
    """Immediate EOF after TCP accept raises TivoBusyError."""
    reader, writer = make_stream_pair(eof_immediately=True)

    async def _open(host: str, port: int):
        return reader, writer

    with pytest.raises(TivoBusyError):
        await validate_connection("192.168.42.83", probe_window=0.05, open_connection=_open)
    assert writer.closed is True


async def test_validate_connection_os_error() -> None:
    """Connection refused / unreachable raises TivoConnectionError."""

    async def _open(host: str, port: int):
        raise ConnectionRefusedError("refused")

    with pytest.raises(TivoConnectionError):
        await validate_connection("192.168.42.83", open_connection=_open)


async def test_validate_connection_reset_during_probe() -> None:
    """A reset straight after the handshake is a connection error, not "unknown"."""
    reader, writer = make_stream_pair()
    reader.set_exception(ConnectionResetError(54, "Connection reset by peer"))

    async def _open(host: str, port: int):
        return reader, writer

    with pytest.raises(TivoConnectionError, match="reset"):
        await validate_connection("192.168.42.83", probe_window=0.05, open_connection=_open)
    assert writer.closed is True


# ── TivoClient lifecycle & framing ─────────────────────────────────────────────


async def test_client_start_live_tv_and_unsolicited_updates() -> None:
    """Initial CH_STATUS, fragmented CR-only reads, CRLF, and stop()."""
    sock = MagicMock()
    reader, writer = make_stream_pair(
        initial=b"CH_STATUS 0007 0001 LOCAL\r",
        sock=sock,
    )
    states: list[TivoState] = []

    async def _open(host: str, port: int):
        return reader, writer

    client = make_client(_open, on_state_change=states.append)
    assert client.host == "192.168.42.83"
    assert client.port == 31339

    await client.start()
    # Calling start() twice is a safe no-op.
    await client.start()

    assert client.connected is True
    assert client.state.channel == "7.1"
    assert client.state.reason == "LOCAL"
    assert client.state.recording is False
    sock.setsockopt.assert_any_call(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)

    # Feed fragmented CR-only chunk, COMMAND_TIMEOUT, and a CRLF RECORDING push.
    reader.feed_data(b"CH_STATUS 00")
    await asyncio.sleep(0.01)
    reader.feed_data(b"09 0001 LOCAL\rCOMMAND_TIMEOUT\rCH_STATUS 0613 RECORDING\r\n")
    await asyncio.sleep(0.02)

    assert client.connected is True
    assert client.state.channel == "613"
    assert client.state.reason == "RECORDING"
    assert client.state.recording is True
    assert "<<< CH_STATUS 0007 0001 LOCAL" in client.recent_traffic
    assert "<<< COMMAND_TIMEOUT" in client.recent_traffic

    await client.stop()
    assert client.connected is False
    assert writer.closed is True


async def test_client_start_non_live_tv_silence() -> None:
    """Starting while box is in TiVo Central succeeds with channel=None."""
    reader, writer = make_stream_pair()

    async def _open(host: str, port: int):
        return reader, writer

    client = make_client(_open)
    await client.start()
    try:
        assert client.connected is True
        assert client.state.channel is None
    finally:
        await client.stop()


async def test_client_start_busy_raises() -> None:
    """Persistent immediate EOF on start() raises TivoBusyError after retries."""
    attempts = 0
    writers: list[FakeWriter] = []

    async def _open(host: str, port: int):
        nonlocal attempts
        attempts += 1
        reader, writer = make_stream_pair(eof_immediately=True)
        writers.append(writer)
        return reader, writer

    client = make_client(_open, start_busy_retries=1)
    with pytest.raises(TivoBusyError):
        await client.start()
    assert attempts == 2
    assert client.connected is False
    assert all(w.closed for w in writers)


async def test_client_start_recovers_from_transient_busy() -> None:
    """Transient busy-EOF (e.g. right after validate_connection) succeeds on retry."""
    attempts = 0

    async def _open(host: str, port: int):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return make_stream_pair(eof_immediately=True)
        return make_stream_pair(initial=b"CH_STATUS 0007 0001 LOCAL\r")

    client = make_client(_open, start_busy_retries=2)
    await client.start()
    try:
        assert attempts == 2
        assert client.connected is True
        assert client.state.channel == "7.1"
    finally:
        await client.stop()


async def test_client_start_connection_error_raises() -> None:
    """Network error on start() raises TivoConnectionError."""

    async def _open(host: str, port: int):
        raise OSError("network unreachable")

    client = make_client(_open)
    with pytest.raises(TivoConnectionError):
        await client.start()
    assert client.connected is False


async def test_reset_during_probe_is_a_connection_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A reset during the busy probe takes the connection-error path.

    On start() it raises TivoConnectionError. While reconnecting it is reported
    to the connect-result callback, which drives the repair issue, instead of
    being logged as an unexpected error with a traceback on every retry.
    """
    reset, reset_writer = make_stream_pair()
    reset.set_exception(ConnectionResetError(54, "Connection reset by peer"))

    async def _open_reset(host: str, port: int):
        return reset, reset_writer

    with pytest.raises(TivoConnectionError, match="reset"):
        await make_client(_open_reset).start()
    assert reset_writer.closed is True

    r1, w1 = make_stream_pair(initial=b"CH_STATUS 0007 0001 LOCAL\r")
    r2, w2 = make_stream_pair()
    r2.set_exception(ConnectionResetError(54, "Connection reset by peer"))
    r3, w3 = make_stream_pair(initial=b"CH_STATUS 0011 0001 LOCAL\r")
    streams = iter([(r1, w1), (r2, w2), (r3, w3)])

    async def _open(host: str, port: int):
        return next(streams)

    client = make_client(_open)
    results: list[TivoConnectionError | None] = []
    client.set_connect_result_callback(results.append)
    with caplog.at_level(logging.DEBUG, logger="custom_components.tivo.client"):
        await client.start()
        try:
            r1.feed_eof()  # the box drops the first connection
            for _ in range(100):
                if client.state.channel == "11.1":
                    break
                await asyncio.sleep(0.01)
            assert client.state.channel == "11.1"
        finally:
            await client.stop()

    errors = [r for r in results if r is not None]
    assert len(errors) == 1
    assert "reset" in str(errors[0])
    assert "Unexpected error connecting" not in caplog.text


async def test_client_reconnect_and_log_once(caplog: pytest.LogCaptureFixture) -> None:
    """Client reconnects with backoff after EOF and logs disconnect/recovery once."""
    r1, w1 = make_stream_pair(initial=b"CH_STATUS 0007 0001 LOCAL\r")
    r2, w2 = make_stream_pair(initial=b"CH_STATUS 0009 0001 LOCAL\r")
    attempts = 0
    reconnected = asyncio.Event()

    async def _open(host: str, port: int):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return r1, w1
        if attempts in (2, 3):
            raise OSError("still rebooting")
        return r2, w2

    def _on_state(state: TivoState) -> None:
        if state.connected and state.channel == "9.1":
            reconnected.set()

    client = make_client(_open)
    client.set_state_callback(_on_state)

    with caplog.at_level(logging.WARNING, logger="custom_components.tivo.client"):
        await client.start()
        try:
            r1.feed_eof()
            await asyncio.wait_for(reconnected.wait(), timeout=1.0)
            assert client.connected is True
            assert client.state.channel == "9.1"
        finally:
            await client.stop()

    warnings = [rec for rec in caplog.records if rec.levelno == logging.WARNING]
    assert len(warnings) == 1


# ── Commands ───────────────────────────────────────────────────────────────────


async def test_ircode_and_keyboard_commands() -> None:
    """IRCODE/KEYBOARD send CR-terminated lines and surface INVALID_KEY errors."""

    def _respond(reader: asyncio.StreamReader, data: bytes) -> None:
        if data == b"IRCODE BOGUS\r" or data == b"KEYBOARD BAD\r":
            reader.feed_data(b"INVALID_KEY\r")

    reader, writer = make_stream_pair(
        initial=b"CH_STATUS 0007 0001 LOCAL\r", on_write=_respond
    )

    async def _open(host: str, port: int):
        return reader, writer

    client = make_client(_open)
    await client.start()
    try:
        await client.send_ircode("play")
        await client.send_keyboard("a")
        assert writer.written == [b"IRCODE PLAY\r", b"KEYBOARD A\r"]

        with pytest.raises(TivoCommandError) as err:
            await client.send_ircode("bogus")
        assert err.value.code == "INVALID_KEY"

        with pytest.raises(TivoCommandError) as err:
            await client.send_keyboard("bad")
        assert err.value.code == "INVALID_KEY"

        with pytest.raises(TivoCommandError):
            await client.send_ircode("bad space")
    finally:
        await client.stop()


async def test_teleport_screens_and_validation() -> None:
    """TELEPORT LIVETV awaits LIVETV_READY; other screens are silent; invalid rejected."""

    def _respond(reader: asyncio.StreamReader, data: bytes) -> None:
        if data == b"TELEPORT LIVETV\r":
            reader.feed_data(b"LIVETV_READY\r")

    reader, writer = make_stream_pair(on_write=_respond)

    async def _open(host: str, port: int):
        return reader, writer

    client = make_client(_open)
    await client.start()
    try:
        await client.teleport("tivo")
        await client.teleport("livetv")
        assert writer.written == [b"TELEPORT TIVO\r", b"TELEPORT LIVETV\r"]

        with pytest.raises(TivoCommandError) as err:
            await client.teleport("bogus")
        assert err.value.code == "INVALID_TELEPORT"
    finally:
        await client.stop()


async def test_teleport_livetv_timeout() -> None:
    """TELEPORT LIVETV raises TIMEOUT if LIVETV_READY never arrives."""
    reader, writer = make_stream_pair()

    async def _open(host: str, port: int):
        return reader, writer

    client = make_client(_open, response_timeout=0.04)
    await client.start()
    try:
        with pytest.raises(TivoCommandError) as err:
            await client.teleport("LIVETV")
        assert err.value.code == "TIMEOUT"
    finally:
        await client.stop()


async def test_tune_channel_direct_and_force() -> None:
    """SETCH/FORCECH format OTA subchannels with space and return matching CH_STATUS."""

    def _respond(reader: asyncio.StreamReader, data: bytes) -> None:
        if data == b"SETCH 7 1\r":
            reader.feed_data(b"CH_STATUS 0007 0001 REMOTE\r")
        elif data == b"FORCECH 613\r":
            reader.feed_data(b"CH_STATUS 0613 REMOTE\r")

    reader, writer = make_stream_pair(on_write=_respond)

    async def _open(host: str, port: int):
        return reader, writer

    client = make_client(_open)
    await client.start()
    try:
        status = await client.tune_channel("7.1")
        assert status.channel == "7.1"
        assert status.reason == "REMOTE"

        forced = await client.tune_channel("0613", force=True)
        assert forced.channel == "613"
        assert writer.written == [b"SETCH 7 1\r", b"FORCECH 613\r"]
    finally:
        await client.stop()


async def test_tune_channel_auto_livetv_ignores_stale_status() -> None:
    """On CH_FAILED NO_LIVE, client sends IRCODE LIVETV, retries SETCH, and ignores stale status."""
    attempts = 0
    woke = False

    def _respond(reader: asyncio.StreamReader, data: bytes) -> None:
        nonlocal attempts, woke
        if data == b"IRCODE LIVETV\r":
            woke = True
        elif data == b"SETCH 9 1\r":
            attempts += 1
            if not woke or attempts == 2:
                # First call is in standby; second call arrives while still waking.
                reader.feed_data(b"CH_FAILED NO_LIVE\r")
            else:
                # Simulate a stale CH_STATUS from waking to Live TV before 9.1 REMOTE.
                reader.feed_data(b"CH_STATUS 0007 0001 LOCAL\rCH_STATUS 0009 0001 REMOTE\r")

    reader, writer = make_stream_pair(on_write=_respond)

    async def _open(host: str, port: int):
        return reader, writer

    client = make_client(_open)
    await client.start()
    try:
        status = await client.tune_channel("9.1")
        assert status.channel == "9.1"
        assert client.state.channel == "9.1"
        assert writer.written == [
            b"SETCH 9 1\r",
            b"IRCODE LIVETV\r",
            b"SETCH 9 1\r",
            b"SETCH 9 1\r",
        ]
    finally:
        await client.stop()


async def test_tune_channel_auto_livetv_timeout_and_non_nolive_bailout() -> None:
    """Wake retry stops on deadline (re-raising NO_LIVE) and bails immediately on other errors."""

    def _always_no_live(reader: asyncio.StreamReader, data: bytes) -> None:
        if data == b"SETCH 9 1\r":
            reader.feed_data(b"CH_FAILED NO_LIVE\r")

    reader, writer = make_stream_pair(on_write=_always_no_live)

    async def _open(host: str, port: int):
        return reader, writer

    client = make_client(_open, livetv_wake_timeout=0.04, livetv_wake_retry_interval=0.01)
    await client.start()
    try:
        with pytest.raises(TivoCommandError) as err:
            await client.tune_channel("9.1")
        assert err.value.code == "NO_LIVE"
        assert b"IRCODE LIVETV\r" in writer.written
    finally:
        await client.stop()

    # Non-NO_LIVE error during retry raises immediately without waiting out the deadline.
    woke = False

    def _invalid_after_wake(reader: asyncio.StreamReader, data: bytes) -> None:
        nonlocal woke
        if data == b"IRCODE LIVETV\r":
            woke = True
        elif data == b"SETCH 9999\r":
            if not woke:
                reader.feed_data(b"CH_FAILED NO_LIVE\r")
            else:
                reader.feed_data(b"CH_FAILED INVALID_CHANNEL\r")

    reader2, writer2 = make_stream_pair(on_write=_invalid_after_wake)

    async def _open2(host: str, port: int):
        return reader2, writer2

    client2 = make_client(_open2, livetv_wake_timeout=1.0, livetv_wake_retry_interval=0.01)
    await client2.start()
    try:
        with pytest.raises(TivoCommandError) as err:
            await client2.tune_channel("9999")
        assert err.value.code == "INVALID_CHANNEL"
        assert writer2.written == [b"SETCH 9999\r", b"IRCODE LIVETV\r", b"SETCH 9999\r"]
    finally:
        await client2.stop()


async def test_tune_channel_errors() -> None:
    """Surface CH_FAILED errors (NO_LIVE with auto_livetv=False, INVALID_CHANNEL, RECORDING)."""

    def _respond(reader: asyncio.StreamReader, data: bytes) -> None:
        if data == b"SETCH 7 1\r":
            reader.feed_data(b"CH_FAILED NO_LIVE\r")
        elif data == b"SETCH 9999\r":
            reader.feed_data(b"CH_FAILED INVALID_CHANNEL\r")
        elif data == b"SETCH 5 1\r":
            reader.feed_data(b"CH_FAILED RECORDING Evening News\r")

    reader, writer = make_stream_pair(on_write=_respond)

    async def _open(host: str, port: int):
        return reader, writer

    client = make_client(_open)
    await client.start()
    try:
        with pytest.raises(TivoCommandError) as err:
            await client.tune_channel("7.1", auto_livetv=False)
        assert err.value.code == "NO_LIVE"

        with pytest.raises(TivoCommandError) as err:
            await client.tune_channel("9999")
        assert err.value.code == "INVALID_CHANNEL"

        with pytest.raises(TivoCommandError) as err:
            await client.tune_channel("5.1")
        assert err.value.code == "RECORDING"
        assert "Evening News" in err.value.detail

        with pytest.raises(TivoCommandError) as err:
            await client.tune_channel("not-a-channel")
        assert err.value.code == "MALFORMED_CHANNEL"
    finally:
        await client.stop()


async def test_send_command_dispatcher() -> None:
    """send_command routes all supported verbs and rejects malformed commands."""

    def _respond(reader: asyncio.StreamReader, data: bytes) -> None:
        if data == b"TELEPORT LIVETV\r":
            reader.feed_data(b"LIVETV_READY\r")
        elif data in (b"SETCH 7 1\r", b"FORCECH 7 1\r"):
            reader.feed_data(b"CH_STATUS 0007 0001 REMOTE\r")

    reader, writer = make_stream_pair(on_write=_respond)

    async def _open(host: str, port: int):
        return reader, writer

    client = make_client(_open)
    await client.start()
    try:
        await client.send_command("IRCODE PAUSE")
        await client.send_command("KEYBOARD ENTER")
        await client.send_command("TELEPORT LIVETV")
        await client.send_command("SETCH 7.1")
        await client.send_command("FORCECH 7 1")

        assert writer.written == [
            b"IRCODE PAUSE\r",
            b"KEYBOARD ENTER\r",
            b"TELEPORT LIVETV\r",
            b"SETCH 7 1\r",
            b"FORCECH 7 1\r",
        ]

        with pytest.raises(TivoCommandError) as err:
            await client.send_command("BOGUS")
        assert err.value.code == "INVALID_COMMAND"

        with pytest.raises(TivoCommandError) as err:
            await client.send_command("FOO BAR")
        assert err.value.code == "INVALID_COMMAND"
    finally:
        await client.stop()


async def test_command_when_disconnected_or_closed_mid_flight() -> None:
    """Commands fail immediately with TivoConnectionError when disconnected or EOF hits."""

    def _drop_on_write(reader: asyncio.StreamReader, data: bytes) -> None:
        reader.feed_eof()

    reader, writer = make_stream_pair(on_write=_drop_on_write)

    async def _open(host: str, port: int):
        return reader, writer

    client = make_client(_open)
    # Not started yet -> disconnected.
    with pytest.raises(TivoConnectionError):
        await client.send_ircode("PLAY")

    await client.start()
    try:
        with pytest.raises(TivoConnectionError):
            await client.tune_channel("7.1")
    finally:
        await client.stop()


async def test_client_callback_exception_does_not_kill_reader(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A raising state callback must not kill the reader loop or fail stop()."""
    reader, writer = make_stream_pair()

    async def _open(host: str, port: int):
        return reader, writer

    seen: list[str | None] = []

    def _boom_callback(state: TivoState) -> None:
        seen.append(state.channel)
        raise RuntimeError("callback boom")

    client = make_client(_open)
    client.set_state_callback(_boom_callback)

    with caplog.at_level(logging.ERROR, logger="custom_components.tivo.client"):
        await client.start()
        reader.feed_data(b"CH_STATUS 0007 0001 LOCAL\r")
        for _ in range(50):
            if client.state.channel == "7.1":
                break
            await asyncio.sleep(0.01)

        assert client.state.channel == "7.1"
        assert client._reader_task is not None
        assert not client._reader_task.done()

        # Reader keeps processing subsequent status lines after the callback error.
        reader.feed_data(b"CH_STATUS 0009 0001 REMOTE\r")
        for _ in range(50):
            if client.state.channel == "9.1":
                break
            await asyncio.sleep(0.01)

        assert client.state.channel == "9.1"
        await client.stop()

    assert client.connected is False
    assert "Error in TiVo state callback" in caplog.text


async def test_client_unexpected_read_error_reconnects(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unexpected reader errors reset connected=False and recover on reconnect."""
    r1, w1 = make_stream_pair(initial=b"CH_STATUS 0007 0001 LOCAL\r")
    r2, w2 = make_stream_pair(initial=b"CH_STATUS 0011 0001 LOCAL\r")
    attempts = 0

    async def _open(host: str, port: int):
        nonlocal attempts
        attempts += 1
        return (r1, w1) if attempts == 1 else (r2, w2)

    client = make_client(_open)
    real_read = client._read_until_eof
    raised_once = False

    async def _flaky_read() -> None:
        nonlocal raised_once
        if not raised_once:
            raised_once = True
            raise ValueError("unexpected parse error")
        await real_read()

    client._read_until_eof = _flaky_read  # type: ignore[method-assign]

    with caplog.at_level(logging.ERROR, logger="custom_components.tivo.client"):
        await client.start()
        try:
            for _ in range(100):
                if client.state.channel == "11.1":
                    break
                await asyncio.sleep(0.01)
            assert client.connected is True
            assert client.state.channel == "11.1"
        finally:
            await client.stop()

    assert "Unexpected error reading from TiVo" in caplog.text


async def test_command_timeouts_and_replies_that_end_a_wait() -> None:
    """Tune and TELEPORT LIVETV time out without a reply, and surface error replies."""

    def _respond(reader: asyncio.StreamReader, data: bytes) -> None:
        if data == b"TELEPORT LIVETV\r":
            reader.feed_data(b"INVALID_COMMAND\r")
        elif data == b"SETCH 5 1\r":
            # An unrelated status line first, then nothing: still a timeout.
            reader.feed_data(b"CH_STATUS 0009 0001 LOCAL\r")

    reader, writer = make_stream_pair(on_write=_respond)

    async def _open(host: str, port: int):
        return reader, writer

    client = make_client(_open, response_timeout=0.05)
    await client.start()
    try:
        with pytest.raises(TivoCommandError) as err:
            await client.tune_channel("5.1", auto_livetv=False)
        assert err.value.code == "TIMEOUT"

        with pytest.raises(TivoCommandError) as err:
            await client.teleport("LIVETV")
        assert err.value.code == "INVALID_COMMAND"
    finally:
        await client.stop()


async def test_command_write_failure_raises_connection_error() -> None:
    """A socket error while writing a command becomes TivoConnectionError."""
    reader, writer = make_stream_pair(fail_drain=True)

    async def _open(host: str, port: int):
        return reader, writer

    client = make_client(_open)
    await client.start()
    try:
        with pytest.raises(TivoConnectionError, match="broken pipe"):
            await client.send_ircode("PLAY")
    finally:
        await client.stop()


async def test_client_recovers_from_socket_and_unexpected_connect_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An OSError while reading, then an unexpected error while reconnecting, both recover."""
    r1, w1 = make_stream_pair(initial=b"CH_STATUS 0007 0001 LOCAL\r")
    r2, w2 = make_stream_pair(initial=b"CH_STATUS 0011 0001 LOCAL\r")
    attempts = 0

    async def _open(host: str, port: int):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return r1, w1
        if attempts == 2:
            raise RuntimeError("driver bug")
        return r2, w2

    client = make_client(_open)
    real_read = client._read_until_eof
    raised = False

    async def _socket_error_once() -> None:
        nonlocal raised
        if not raised:
            raised = True
            raise ConnectionResetError("reset by peer")
        await real_read()

    client._read_until_eof = _socket_error_once  # type: ignore[method-assign]

    with caplog.at_level(logging.DEBUG, logger="custom_components.tivo.client"):
        await client.start()
        try:
            for _ in range(100):
                if client.state.channel == "11.1":
                    break
                await asyncio.sleep(0.01)
            assert client.connected is True
            assert client.state.channel == "11.1"
        finally:
            await client.stop()

    assert "TiVo socket error" in caplog.text
    assert "Unexpected error connecting to TiVo" in caplog.text


async def test_refused_connection_is_flagged_and_reported() -> None:
    """A refused 31339 (NRC off) is marked refused; each reconnect attempt is reported."""

    async def _refuse(host: str, port: int):
        raise ConnectionRefusedError(61, "Connect call failed")

    client = make_client(_refuse)
    with pytest.raises(TivoConnectionError, match="Network Remote Control") as err:
        await client.start()
    assert err.value.refused is True

    async def _timeout(host: str, port: int):
        raise TimeoutError

    with pytest.raises(TivoConnectionError) as err:
        await make_client(_timeout).start()
    assert err.value.refused is False

    r1, w1 = make_stream_pair(initial=b"CH_STATUS 0007 0001 LOCAL\r")
    r2, w2 = make_stream_pair(initial=b"CH_STATUS 0011 0001 LOCAL\r")
    attempts = 0

    async def _open(host: str, port: int):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return r1, w1
        if attempts == 2:
            raise ConnectionRefusedError(61, "Connect call failed")
        return r2, w2

    client = make_client(_open)
    results: list[TivoConnectionError | None] = []
    client.set_connect_result_callback(results.append)
    real_read = client._read_until_eof
    dropped = False

    async def _drop_once() -> None:
        nonlocal dropped
        if not dropped:
            dropped = True
            raise ConnectionResetError("NRC turned off")
        await real_read()

    client._read_until_eof = _drop_once  # type: ignore[method-assign]
    await client.start()
    try:
        for _ in range(100):
            if client.state.channel == "11.1":
                break
            await asyncio.sleep(0.01)
        assert client.state.channel == "11.1"
    finally:
        await client.stop()
    assert len(results) == 2
    assert isinstance(results[0], TivoConnectionError)
    assert results[0].refused is True
    assert results[1] is None


class _SocketWriter:
    def __init__(self, sock: object) -> None:
        self._sock = sock

    def get_extra_info(self, name: str) -> object:
        return self._sock if name == "socket" else None


def test_keepalive_platform_differences(monkeypatch: pytest.MonkeyPatch) -> None:
    """Linux's TCP_KEEPIDLE wins, missing options are skipped, and errors are ignored."""
    monkeypatch.setattr(socket, "TCP_KEEPIDLE", 4, raising=False)
    monkeypatch.setattr(socket, "TCP_KEEPALIVE", 16, raising=False)
    monkeypatch.delattr(socket, "TCP_KEEPCNT", raising=False)
    sock = MagicMock()
    _enable_tcp_keepalive(_SocketWriter(sock))  # type: ignore[arg-type]
    set_options = [c.args[1] for c in sock.setsockopt.call_args_list]
    assert set_options == [socket.SO_KEEPALIVE, 4, socket.TCP_KEEPINTVL]

    monkeypatch.delattr(socket, "TCP_KEEPIDLE")
    sock = MagicMock()
    _enable_tcp_keepalive(_SocketWriter(sock))  # type: ignore[arg-type]
    assert [c.args[1] for c in sock.setsockopt.call_args_list][1] == 16

    sock = MagicMock()
    sock.setsockopt.side_effect = OSError("not supported")
    _enable_tcp_keepalive(_SocketWriter(sock))  # type: ignore[arg-type]
    assert sock.setsockopt.call_count == 3

    _enable_tcp_keepalive(_SocketWriter(None))  # type: ignore[arg-type]
