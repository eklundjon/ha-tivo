"""Persistent async TCP client for TiVo's port 31339 Network Remote Control protocol."""

from __future__ import annotations

import asyncio
import logging
import socket
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, replace

from .channel import ChannelStatus, format_wire_channel, normalize_channel, parse_ch_status
from .const import DEFAULT_PORT

_LOGGER = logging.getLogger(__name__)

TELEPORT_SCREENS = frozenset({"TIVO", "LIVETV", "GUIDE", "NOWPLAYING"})

_ERROR_CODES = frozenset(
    {
        "INVALID_COMMAND",
        "INVALID_KEY",
        "MISSING_TELEPORT_NAME",
        "MISSING_CHANNEL",
        "MALFORMED_CHANNEL",
        "INVALID_CHANNEL",
        "NO_LIVE",
    }
)

type OpenConnectionFunc = Callable[
    [str, int], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]
]
type StateCallback = Callable[[TivoState], None]
type ConnectResultCallback = Callable[[TivoConnectionError | None], None]


class TivoError(Exception):
    """Base error for TiVo client operations."""


class TivoConnectionError(TivoError):
    """Raised when connecting to or communicating with the TiVo fails.

    `refused` is set when the box actively refused port 31339, which it does
    when Network Remote Control is off. An unreachable box, and closed ports
    other than 31339, time out instead (bench-tested on a TE4 box).
    """

    def __init__(self, message: str, *, refused: bool = False) -> None:
        super().__init__(message)
        self.refused = refused


class TivoBusyError(TivoConnectionError):
    """Raised when port 31339 closes immediately (another client holds the slot)."""


class TivoCommandError(TivoError):
    """Raised when the TiVo rejects a command or a command times out."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class TivoState:
    """Snapshot of the TiVo's current connection and tuner state."""

    connected: bool = False
    channel: str | None = None
    reason: str | None = None
    recording: bool = False
    last_raw_status: str | None = None
    status_seq: int = 0


def _parse_error_line(line: str) -> tuple[str, str] | None:
    """Return (code, detail) if `line` is a TiVo protocol error reply, else None."""
    if line.startswith("CH_FAILED"):
        parts = line.split(None, 2)
        code = parts[1] if len(parts) >= 2 else "CH_FAILED"
        return code, line
    if line in _ERROR_CODES:
        return line, line
    return None


# Port 31339 has no ping, and the TiVo sends nothing while the channel doesn't
# change, so a connection the box has forgotten (e.g. after the HA host's network
# reset) looks healthy until TCP keepalive probes it. The OS default waits 2 h before
# the first probe; probe after 60 s idle instead. A box that has forgotten the
# connection answers the first probe with a reset; one that's gone silent is given
# up on after 4 unanswered probes 15 s apart, about 2 minutes in all.
_KEEPALIVE_IDLE = 60
_KEEPALIVE_INTERVAL = 15
_KEEPALIVE_COUNT = 4


def _enable_tcp_keepalive(writer: asyncio.StreamWriter) -> None:
    """Enable TCP keepalive with short timers so a dead connection is noticed."""
    sock = writer.get_extra_info("socket")
    if sock is None:
        return
    with suppress(OSError):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    # Linux calls the idle time TCP_KEEPIDLE; macOS calls it TCP_KEEPALIVE.
    idle_option = getattr(socket, "TCP_KEEPIDLE", None)
    if idle_option is None:
        idle_option = getattr(socket, "TCP_KEEPALIVE", None)
    for option, value in (
        (idle_option, _KEEPALIVE_IDLE),
        (getattr(socket, "TCP_KEEPINTVL", None), _KEEPALIVE_INTERVAL),
        (getattr(socket, "TCP_KEEPCNT", None), _KEEPALIVE_COUNT),
    ):
        if option is not None:
            with suppress(OSError):
                sock.setsockopt(socket.IPPROTO_TCP, option, value)


def _validate_single_token(value: str, label: str) -> str:
    """Validate and uppercase a single ASCII protocol token (no spaces or CR/LF)."""
    cleaned = value.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned) or not cleaned.isascii():
        raise TivoCommandError("INVALID_KEY", f"Invalid {label}: {value!r}")
    return cleaned.upper()


async def validate_connection(
    host: str,
    port: int = DEFAULT_PORT,
    *,
    connect_timeout: float = 5.0,
    probe_window: float = 0.25,
    open_connection: OpenConnectionFunc = asyncio.open_connection,
) -> ChannelStatus | None:
    """Verify a TiVo is reachable and free on port 31339, then close immediately.

    Returns the initial ChannelStatus if the box is in Live TV, or None if it is
    connected and silent (menu / standby / recording playback). Raises
    TivoBusyError on immediate EOF (another client holds the single TCP slot)
    and TivoConnectionError on network failure.
    """
    try:
        reader, writer = await asyncio.wait_for(
            open_connection(host, port), timeout=connect_timeout
        )
    except (OSError, TimeoutError) as err:
        raise TivoConnectionError(f"Cannot connect to {host}:{port}: {err}") from err

    try:
        buf = bytearray()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + probe_window
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return None
            try:
                chunk = await asyncio.wait_for(reader.read(4096), timeout=remaining)
            except TimeoutError:
                return None
            except OSError as err:
                # e.g. a reset straight after the handshake
                raise TivoConnectionError(f"Cannot connect to {host}:{port}: {err}") from err
            if not chunk:
                raise TivoBusyError(
                    f"{host}:{port} closed immediately; another client may be connected"
                )
            buf.extend(chunk)
            if b"\r" in buf:
                raw_line = bytes(buf).split(b"\r", 1)[0].strip(b"\n")
                text = raw_line.decode("ascii", errors="replace").strip()
                return parse_ch_status(text)
    finally:
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()


class TivoClient:
    """Persistent async client for a single TiVo DVR on port 31339."""

    def __init__(
        self,
        host: str,
        port: int = DEFAULT_PORT,
        *,
        on_state_change: StateCallback | None = None,
        connect_timeout: float = 5.0,
        busy_probe_window: float = 0.25,
        start_busy_retries: int = 2,
        start_busy_retry_delay: float = 0.25,
        command_error_window: float = 0.15,
        response_timeout: float = 5.0,
        livetv_wake_timeout: float = 4.0,
        livetv_wake_retry_interval: float = 0.5,
        reconnect_base_delay: float = 2.0,
        reconnect_max_delay: float = 60.0,
        traffic_log_size: int = 50,
        open_connection: OpenConnectionFunc = asyncio.open_connection,
    ) -> None:
        self._host = host
        self._port = port
        self._on_state_change = on_state_change
        self._connect_timeout = connect_timeout
        self._busy_probe_window = busy_probe_window
        self._start_busy_retries = start_busy_retries
        self._start_busy_retry_delay = start_busy_retry_delay
        self._command_error_window = command_error_window
        self._response_timeout = response_timeout
        self._livetv_wake_timeout = livetv_wake_timeout
        self._livetv_wake_retry_interval = livetv_wake_retry_interval
        self._reconnect_base_delay = reconnect_base_delay
        self._reconnect_max_delay = reconnect_max_delay
        self._open_connection = open_connection

        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._buffer = bytearray()
        self._reader_task: asyncio.Task[None] | None = None
        self._command_lock = asyncio.Lock()
        self._reply_queue: asyncio.Queue[str | None] | None = None
        self._stopping = False
        self._unavailable_logged = False
        self._on_connect_result: ConnectResultCallback | None = None
        self._traffic: deque[str] = deque(maxlen=traffic_log_size)
        self._state = TivoState()

    @property
    def host(self) -> str:
        """Configured TiVo host."""
        return self._host

    @property
    def port(self) -> int:
        """Configured TiVo port."""
        return self._port

    @property
    def state(self) -> TivoState:
        """Latest connection and tuner state snapshot."""
        return self._state

    @property
    def connected(self) -> bool:
        """Return True while the TCP session is active."""
        return self._state.connected

    @property
    def recent_traffic(self) -> list[str]:
        """Recent raw protocol lines (for diagnostics)."""
        return list(self._traffic)

    def set_state_callback(self, callback: StateCallback | None) -> None:
        """Register or replace the state-change callback."""
        self._on_state_change = callback

    def set_connect_result_callback(self, callback: ConnectResultCallback | None) -> None:
        """Register a callback for each reconnect attempt: None on success, else the error."""
        self._on_connect_result = callback

    async def start(self) -> None:
        """Connect to the TiVo and start the background reader/reconnect loop.

        Retries briefly on TivoBusyError because the Premiere needs ~100 ms after
        a previous socket closes (e.g. config-flow validation or entry reload)
        before freeing its single client slot. Raises TivoBusyError or
        TivoConnectionError if connecting still fails.
        """
        if self._reader_task is not None and not self._reader_task.done():
            return
        self._stopping = False
        for attempt in range(self._start_busy_retries + 1):
            try:
                await self._connect_once()
                break
            except TivoBusyError:
                if attempt >= self._start_busy_retries:
                    raise
                await asyncio.sleep(self._start_busy_retry_delay)
        self._reader_task = asyncio.create_task(
            self._run_loop(), name=f"tivo-reader-{self._host}:{self._port}"
        )

    async def stop(self) -> None:
        """Stop the background reader/reconnect loop and close the TCP socket."""
        self._stopping = True
        task = self._reader_task
        self._reader_task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                _LOGGER.debug(
                    "Suppressing prior reader task error while stopping %s:%s",
                    self._host,
                    self._port,
                    exc_info=True,
                )
        await self._close_transport()
        self._update_state(replace(self._state, connected=False))

    async def _connect_once(self) -> None:
        """Open a TCP connection and check for immediate busy-EOF or initial CH_STATUS."""
        try:
            reader, writer = await asyncio.wait_for(
                self._open_connection(self._host, self._port),
                timeout=self._connect_timeout,
            )
        except ConnectionRefusedError as err:
            raise TivoConnectionError(
                f"{self._host}:{self._port} refused the connection; "
                "is Network Remote Control turned on?",
                refused=True,
            ) from err
        except (OSError, TimeoutError) as err:
            raise TivoConnectionError(
                f"Cannot connect to {self._host}:{self._port}: {err}"
            ) from err

        _enable_tcp_keepalive(writer)
        buf = bytearray()
        initial_lines: list[str] = []

        # Distinguish Live TV (immediate CH_STATUS), non-Live-TV (open and silent),
        # and busy single-client rejection (immediate EOF).
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._busy_probe_window
        try:
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                try:
                    chunk = await asyncio.wait_for(reader.read(4096), timeout=remaining)
                except TimeoutError:
                    break
                except OSError as err:
                    # e.g. a reset straight after the handshake
                    raise TivoConnectionError(
                        f"Cannot connect to {self._host}:{self._port}: {err}"
                    ) from err
                if not chunk:
                    raise TivoBusyError(
                        f"{self._host}:{self._port} closed immediately; "
                        "another client may be connected"
                    )
                buf.extend(chunk)
                if b"\r" in buf:
                    initial_lines.extend(self._extract_lines(buf))
                    break
        except BaseException:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()
            raise

        self._reader = reader
        self._writer = writer
        self._buffer = buf
        self._update_state(replace(self._state, connected=True))
        for line in initial_lines:
            self._handle_line(line)

    async def _close_transport(self) -> None:
        """Close the active StreamWriter if present and wake any waiting command."""
        writer = self._writer
        self._reader = None
        self._writer = None
        self._buffer.clear()
        if self._reply_queue is not None:
            self._reply_queue.put_nowait(None)
        if writer is not None:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    async def _run_loop(self) -> None:
        """Read lines continuously and reconnect with backoff on drop."""
        delay = self._reconnect_base_delay
        try:
            while not self._stopping:
                if self._reader is None:
                    try:
                        await self._connect_once()
                    except TivoConnectionError as err:
                        if self._on_connect_result is not None:
                            self._on_connect_result(err)
                        if not self._unavailable_logged:
                            _LOGGER.warning(
                                "TiVo at %s:%s unavailable: %s",
                                self._host,
                                self._port,
                                err,
                            )
                            self._unavailable_logged = True
                        else:
                            _LOGGER.debug(
                                "TiVo reconnect to %s:%s failed: %s",
                                self._host,
                                self._port,
                                err,
                            )
                        await asyncio.sleep(delay)
                        delay = min(delay * 2, self._reconnect_max_delay)
                        continue
                    except Exception:
                        _LOGGER.exception(
                            "Unexpected error connecting to TiVo at %s:%s; retrying",
                            self._host,
                            self._port,
                        )
                        await self._close_transport()
                        self._update_state(replace(self._state, connected=False))
                        await asyncio.sleep(delay)
                        delay = min(delay * 2, self._reconnect_max_delay)
                        continue

                    if self._on_connect_result is not None:
                        self._on_connect_result(None)
                    if self._unavailable_logged:
                        _LOGGER.info(
                            "Reconnected to TiVo at %s:%s", self._host, self._port
                        )
                        self._unavailable_logged = False
                    delay = self._reconnect_base_delay

                try:
                    await self._read_until_eof()
                except OSError as err:
                    _LOGGER.debug(
                        "TiVo socket error on %s:%s: %s", self._host, self._port, err
                    )
                except Exception:
                    _LOGGER.exception(
                        "Unexpected error reading from TiVo at %s:%s; reconnecting",
                        self._host,
                        self._port,
                    )

                await self._close_transport()
                if self._stopping:
                    break
                self._update_state(replace(self._state, connected=False))
                if not self._unavailable_logged:
                    _LOGGER.warning(
                        "Lost connection to TiVo at %s:%s; reconnecting",
                        self._host,
                        self._port,
                    )
                    self._unavailable_logged = True
                await asyncio.sleep(delay)
                delay = min(delay * 2, self._reconnect_max_delay)
        except asyncio.CancelledError:
            raise

    async def _read_until_eof(self) -> None:
        """Drain CR-terminated lines from the active StreamReader until EOF."""
        assert self._reader is not None
        # Process any complete lines already buffered before awaiting more bytes.
        for line in self._extract_lines(self._buffer):
            self._handle_line(line)

        while not self._stopping:
            chunk = await self._reader.read(4096)
            if not chunk:
                return
            self._buffer.extend(chunk)
            for line in self._extract_lines(self._buffer):
                self._handle_line(line)

    @staticmethod
    def _extract_lines(buf: bytearray) -> list[str]:
        """Pop all CR-terminated lines from `buf`, stripping optional LF."""
        lines: list[str] = []
        while (idx := buf.find(b"\r")) != -1:
            raw = bytes(buf[:idx]).strip(b"\n")
            del buf[: idx + 1]
            # Also drop an immediately trailing LF if a peer sends CRLF.
            if buf.startswith(b"\n"):
                del buf[:1]
            text = raw.decode("ascii", errors="replace").strip()
            if text:
                lines.append(text)
        return lines

    def _handle_line(self, line: str) -> None:
        """Process one incoming protocol line from the TiVo."""
        _LOGGER.debug("Received from %s:%s: %s", self._host, self._port, line)
        self._traffic.append(f"<<< {line}")

        if line == "COMMAND_TIMEOUT":
            # Non-fatal per protocol spec; ignore and keep the session open.
            return

        status = parse_ch_status(line)
        if status is not None:
            self._update_state(
                TivoState(
                    connected=True,
                    channel=status.channel,
                    reason=status.reason,
                    recording=status.is_recording,
                    last_raw_status=status.raw,
                    status_seq=self._state.status_seq + 1,
                )
            )

        if self._reply_queue is not None:
            self._reply_queue.put_nowait(line)

    def _update_state(self, new_state: TivoState) -> None:
        """Store new state and fire the state callback when something changed."""
        if new_state == self._state:
            return
        self._state = new_state
        if self._on_state_change is not None:
            try:
                self._on_state_change(new_state)
            except Exception:
                _LOGGER.exception(
                    "Error in TiVo state callback for %s:%s", self._host, self._port
                )

    async def _write_line_locked(self, line: str) -> None:
        """Write one CR-terminated command line while holding `_command_lock`."""
        writer = self._writer
        if writer is None or not self._state.connected:
            raise TivoConnectionError(f"Not connected to TiVo at {self._host}:{self._port}")
        _LOGGER.debug("Sending to %s:%s: %s", self._host, self._port, line)
        self._traffic.append(f">>> {line}")
        try:
            writer.write(line.encode("ascii") + b"\r")
            await writer.drain()
        except OSError as err:
            raise TivoConnectionError(
                f"Failed sending {line!r} to {self._host}:{self._port}: {err}"
            ) from err

    async def _send_fire_and_forget_locked(self, line: str) -> None:
        """Send a command that is silent on success, checking briefly for an error reply."""
        queue: asyncio.Queue[str | None] = asyncio.Queue()
        self._reply_queue = queue
        try:
            await self._write_line_locked(line)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self._command_error_window
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return
                try:
                    reply = await asyncio.wait_for(queue.get(), timeout=remaining)
                except TimeoutError:
                    return
                if reply is None:
                    raise TivoConnectionError("Connection closed during command")
                err = _parse_error_line(reply)
                if err is not None:
                    raise TivoCommandError(err[0], err[1])
        finally:
            self._reply_queue = None

    async def _teleport_livetv_locked(self) -> None:
        """Send TELEPORT LIVETV and wait for LIVETV_READY."""
        queue: asyncio.Queue[str | None] = asyncio.Queue()
        self._reply_queue = queue
        try:
            await self._write_line_locked("TELEPORT LIVETV")
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self._response_timeout
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise TivoCommandError("TIMEOUT", "Timed out waiting for LIVETV_READY")
                try:
                    reply = await asyncio.wait_for(queue.get(), timeout=remaining)
                except TimeoutError as err:
                    raise TivoCommandError(
                        "TIMEOUT", "Timed out waiting for LIVETV_READY"
                    ) from err
                if reply is None:
                    raise TivoConnectionError("Connection closed waiting for LIVETV_READY")
                if reply == "LIVETV_READY":
                    return
                err = _parse_error_line(reply)
                if err is not None:
                    raise TivoCommandError(err[0], err[1])
        finally:
            self._reply_queue = None

    async def _send_tune_locked(
        self, verb: str, wire_channel: str, target_channel: str
    ) -> ChannelStatus:
        """Send SETCH/FORCECH and wait for matching CH_STATUS or CH_FAILED."""
        queue: asyncio.Queue[str | None] = asyncio.Queue()
        self._reply_queue = queue
        try:
            await self._write_line_locked(f"{verb} {wire_channel}")
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self._response_timeout
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise TivoCommandError(
                        "TIMEOUT", f"Timed out waiting for channel status after {verb}"
                    )
                try:
                    reply = await asyncio.wait_for(queue.get(), timeout=remaining)
                except TimeoutError as err:
                    raise TivoCommandError(
                        "TIMEOUT", f"Timed out waiting for channel status after {verb}"
                    ) from err
                if reply is None:
                    raise TivoConnectionError(f"Connection closed after {verb}")
                status = parse_ch_status(reply)
                if status is not None and status.channel == target_channel:
                    return status
                err = _parse_error_line(reply)
                if err is not None:
                    raise TivoCommandError(err[0], err[1])
        finally:
            self._reply_queue = None

    async def send_ircode(self, code: str) -> None:
        """Send an IRCODE keypress (e.g. 'PLAY', 'UP', 'CHANNELUP')."""
        token = _validate_single_token(code, "IRCODE")
        async with self._command_lock:
            await self._send_fire_and_forget_locked(f"IRCODE {token}")

    async def send_keyboard(self, key: str) -> None:
        """Send a KEYBOARD key event."""
        token = _validate_single_token(key, "KEYBOARD key")
        async with self._command_lock:
            await self._send_fire_and_forget_locked(f"KEYBOARD {token}")

    async def teleport(self, screen: str) -> None:
        """Jump to a TiVo screen ('TIVO', 'LIVETV', 'GUIDE', or 'NOWPLAYING')."""
        target = screen.strip().upper()
        if target not in TELEPORT_SCREENS:
            raise TivoCommandError(
                "INVALID_TELEPORT",
                f"Unknown TELEPORT screen {screen!r}; expected one of {sorted(TELEPORT_SCREENS)}",
            )
        async with self._command_lock:
            if target == "LIVETV":
                await self._teleport_livetv_locked()
            else:
                await self._send_fire_and_forget_locked(f"TELEPORT {target}")

    async def tune_channel(
        self,
        channel: str,
        *,
        force: bool = False,
        auto_livetv: bool = True,
    ) -> ChannelStatus:
        """Tune to a channel (e.g. '7.1' or '613'), switching to Live TV if needed."""
        try:
            target_channel = normalize_channel(channel)
            wire_channel = format_wire_channel(target_channel)
        except ValueError as err:
            raise TivoCommandError("MALFORMED_CHANNEL", str(err)) from err

        verb = "FORCECH" if force else "SETCH"
        async with self._command_lock:
            try:
                return await self._send_tune_locked(verb, wire_channel, target_channel)
            except TivoCommandError as err:
                if err.code != "NO_LIVE" or not auto_livetv:
                    raise
                return await self._wake_and_retry_tune_locked(
                    verb, wire_channel, target_channel, err
                )

    async def _wake_and_retry_tune_locked(
        self,
        verb: str,
        wire_channel: str,
        target_channel: str,
        last_err: TivoCommandError,
    ) -> ChannelStatus:
        """Wake/switch to Live TV via IRCODE LIVETV and retry tuning until live.

        Using IRCODE LIVETV instead of TELEPORT LIVETV works from standby (where
        TELEPORT LIVETV never answers and stays queued until the next wake) as
        well as menus. Because we only enter this path after CH_FAILED NO_LIVE,
        the tuner-swap side effect of IRCODE LIVETV on Live TV cannot trigger.
        """
        await self._send_fire_and_forget_locked("IRCODE LIVETV")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._livetv_wake_timeout
        err = last_err
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise err
            await asyncio.sleep(min(self._livetv_wake_retry_interval, remaining))
            try:
                return await self._send_tune_locked(verb, wire_channel, target_channel)
            except TivoCommandError as retry_err:
                if retry_err.code != "NO_LIVE":
                    raise
                err = retry_err

    async def send_command(self, command: str) -> None:
        """Dispatch a protocol command ('IRCODE ...', 'KEYBOARD ...', 'TELEPORT ...',
        'SETCH ...', or 'FORCECH ...')."""
        parts = command.strip().split(None, 1)
        if len(parts) != 2:
            raise TivoCommandError("INVALID_COMMAND", f"Invalid command: {command!r}")

        verb, arg = parts[0].upper(), parts[1].strip()
        if verb == "IRCODE":
            await self.send_ircode(arg)
        elif verb == "KEYBOARD":
            await self.send_keyboard(arg)
        elif verb == "TELEPORT":
            await self.teleport(arg)
        elif verb == "SETCH":
            await self.tune_channel(arg, force=False)
        elif verb == "FORCECH":
            await self.tune_channel(arg, force=True)
        else:
            raise TivoCommandError("INVALID_COMMAND", f"Unsupported command verb: {verb!r}")
