"""Bench the TiVo's wake, standby and Live TV behavior on ports 31339 and 1502.

Holds its own port-31339 connection (single client: stop anything else that
uses it first) and watches state through a Mind WebSocket client, logging
every 31339 line and every Mind playback change against one clock. Sends
only IRCODE TIVO/STANDBY/LIVETV, SETCH, and Mind's verified playback route.
Never uiNavigate standby (it can wedge network wake).

Usage (TIVO_HOST and TIVO_MAK from the environment or .env):
    .venv/bin/python scripts/bench_power.py wake       # does a wake push CH_STATUS?
    .venv/bin/python scripts/bench_power.py delay 0.5 1.0   # minimum TIVO -> STANDBY delay
    (BENCH_STARTS=standby,live,central and BENCH_REPEAT=3 widen the sweep)
    .venv/bin/python scripts/bench_power.py livetv     # does LIVETV leave a recording?
    .venv/bin/python scripts/bench_power.py confirm    # does Mind confirm STANDBY, and is a resend safe?
    .venv/bin/python scripts/bench_power.py restore 18.1
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from custom_components.tivo.mind_client import TivoMindClient

STANDBY = "loopset"  # what Mind reports in standby (also some menus)
CENTRAL = "idle"
LIVE = "liveCache"


def _env() -> tuple[str, str]:
    env = dict(os.environ)
    dotenv = Path(__file__).resolve().parent.parent / ".env"
    if dotenv.exists():
        for line in dotenv.read_text().splitlines():
            key, _, value = line.partition("=")
            env.setdefault(key.strip(), value.strip())
    return env["TIVO_HOST"], env["TIVO_MAK"]


class Bench:
    def __init__(self, host: str, mak: str, session: aiohttp.ClientSession) -> None:
        self.host = host
        self.t0 = time.monotonic()
        self.lines: list[tuple[float, str]] = []
        self.mind = TivoMindClient(session, host, mak, periodic_refresh_interval=0)
        self.mind.set_state_callback(self._on_mind)
        self._last: tuple | None = None
        self.transitions: list[tuple[float, str]] = []

    def now(self) -> float:
        return time.monotonic() - self.t0

    def log(self, msg: str) -> None:
        print(f"{self.now():8.2f}s  {msg}", flush=True)

    def _on_mind(self, state) -> None:
        key = (state.playback_type, state.playing_channel, state.playing_recording_id)
        if key != self._last:
            self._last = key
            self.transitions.append((self.now(), state.playback_type or "-"))
            self.log(f"1502  playback={state.playback_type} channel={state.playing_channel} recording={state.playing_recording_id}")

    @property
    def playback(self) -> str | None:
        return self.mind.state.playback_type

    async def start(self) -> None:
        await self.mind.start()
        for _ in range(100):
            if self.mind.connected and self.playback:
                break
            await asyncio.sleep(0.1)
        self.reader, self.writer = await asyncio.open_connection(self.host, 31339)
        self._read_task = asyncio.create_task(self._read())
        await asyncio.sleep(1.0)
        self.log(f"connected; box is {self.playback} on {self.mind.state.playing_channel}")

    async def _read(self) -> None:
        buf = b""
        while True:
            chunk = await self.reader.read(4096)
            if not chunk:
                self.log("31339 closed by the box")
                return
            buf += chunk
            while b"\r" in buf:
                raw, _, buf = buf.partition(b"\r")
                line = raw.decode(errors="replace").strip()
                if line:
                    self.lines.append((self.now(), line))
                    self.log(f"31339 <<< {line}")

    async def send(self, cmd: str) -> float:
        self.log(f"31339 >>> {cmd}")
        self.writer.write(f"{cmd}\r".encode())
        await self.writer.drain()
        return self.now()

    async def wait_for(self, want: str, within: float) -> float | None:
        start = self.now()
        while self.now() - start < within:
            if self.playback == want:
                return self.now() - start
            await asyncio.sleep(0.05)
        return None

    async def settle(self, seconds: float) -> str | None:
        await asyncio.sleep(seconds)
        return self.playback

    async def to_standby(self) -> None:
        """Put the box in standby the safe way (TIVO, wait for Central, STANDBY)."""
        if self.playback == STANDBY:
            return
        await self.send("IRCODE TIVO")
        await asyncio.sleep(2.5)
        if await self.wait_for(CENTRAL, 6) is None:
            raise RuntimeError(f"never reached TiVo Central (now {self.playback})")
        await asyncio.sleep(0.5)
        await self.send("IRCODE STANDBY")
        if await self.wait_for(STANDBY, 6) is None:
            raise RuntimeError(f"never reached standby (now {self.playback})")
        await asyncio.sleep(2.0)

    async def to_live(self) -> None:
        if self.playback == LIVE:
            return
        await self.send("IRCODE LIVETV")
        if await self.wait_for(LIVE, 8) is None:
            raise RuntimeError(f"never reached Live TV (now {self.playback})")
        await asyncio.sleep(1.5)

    async def stop(self) -> None:
        self._read_task.cancel()
        self.writer.close()
        await self.mind.stop()


async def bench_wake(b: Bench) -> None:
    print("\n== Does a wake push anything on 31339?")
    for wake, expect in (("IRCODE TIVO", CENTRAL), ("IRCODE LIVETV", LIVE), ("IRCODE STANDBY", LIVE)):
        await b.to_standby()
        n_before = len(b.lines)
        sent = await b.send(wake)
        took = await b.wait_for(expect, 10)
        await asyncio.sleep(6)
        pushed = [(round(t - sent, 2), line) for t, line in b.lines[n_before:]]
        print(f"   RESULT {wake} from standby: reached {expect} after {took}s; 31339 pushed {pushed or 'nothing'}")
    print("   (from TiVo Central)")
    await b.to_standby()
    await b.send("IRCODE TIVO")
    await b.wait_for(CENTRAL, 6)
    await asyncio.sleep(2)
    n_before = len(b.lines)
    sent = await b.send("IRCODE LIVETV")
    took = await b.wait_for(LIVE, 10)
    await asyncio.sleep(6)
    pushed = [(round(t - sent, 2), line) for t, line in b.lines[n_before:]]
    print(f"   RESULT IRCODE LIVETV from Central: reached Live TV after {took}s; 31339 pushed {pushed or 'nothing'}")


async def to_central(b: Bench) -> None:
    if b.playback != CENTRAL:
        await b.send("IRCODE TIVO")
        if await b.wait_for(CENTRAL, 8) is None:
            raise RuntimeError(f"never reached TiVo Central (now {b.playback})")
    await asyncio.sleep(2.0)


async def bench_delay(b: Bench, delays: list[float], starts: tuple[str, ...], repeat: int) -> None:
    print("\n== TIVO -> STANDBY: which delays end in standby?")
    start_with = {"standby": b.to_standby, "live": b.to_live, "central": lambda: to_central(b)}
    for start_state in starts:
        for delay in [d for d in delays for _ in range(repeat)]:
            await start_with[start_state]()
            await b.send("IRCODE TIVO")
            await asyncio.sleep(delay)
            await b.send("IRCODE STANDBY")
            final = await b.settle(6)
            verdict = {STANDBY: "standby (ok)", CENTRAL: "TiVo Central (STANDBY lost)", LIVE: "Live TV (STANDBY woke it)"}.get(final, final)
            print(f"   RESULT from {start_state:7} delay {delay:4.2f}s -> {verdict}")


async def bench_livetv(b: Bench) -> None:
    print("\n== Does IRCODE LIVETV leave recording playback?")
    await b.to_live()
    items = await b.mind.async_get_folder_items()
    rec = next((i for i in items if i.child_recording_id and not i.is_folder), None)
    if rec is None:
        for folder in (i for i in items if i.is_folder):
            sub = await b.mind.async_get_folder_items(parent_folder_id=folder.folder_item_id)
            rec = next((i for i in sub if i.child_recording_id), None)
            if rec:
                break
    if rec is None:
        print("   no recording to play; skipped")
        return
    print(f"   playing {rec.title!r}")
    await b.mind.async_play_recording(rec.child_recording_id)
    took = await b.wait_for("recording", 10)
    print(f"   RESULT recording playback started after {took}s")
    await asyncio.sleep(4)
    channel = (b.mind.state.tuners[0].channel if b.mind.state.tuners else "18.1") or "18.1"
    n_before = len(b.lines)
    await b.send(f"SETCH {channel.replace('.', ' ')}")
    await asyncio.sleep(3)
    print(f"   RESULT SETCH during playback: 31339 pushed {[line for _, line in b.lines[n_before:]] or 'nothing'}; playback={b.playback}")
    n_before = len(b.lines)
    sent = await b.send("IRCODE LIVETV")
    took = await b.wait_for(LIVE, 10)
    await asyncio.sleep(5)
    pushed = [(round(t - sent, 2), line) for t, line in b.lines[n_before:]]
    print(f"   RESULT IRCODE LIVETV during playback: playback={b.playback} (Live TV after {took}s); 31339 pushed {pushed or 'nothing'}")


async def is_awake(b: Bench) -> bool:
    """Tell standby from a loopset menu: only an awake box answers TELEPORT LIVETV."""
    n_before = len(b.lines)
    await b.send("TELEPORT LIVETV")
    for _ in range(80):
        if any(line == "LIVETV_READY" for _, line in b.lines[n_before:]):
            return True
        await asyncio.sleep(0.05)
    return False


async def bench_confirm(b: Bench, repeat: int) -> None:
    """Time STANDBY -> loopset, then lose presses on purpose and resend."""
    if b._read_task.done():
        print("   ABORT: port 31339 is held by another client")
        return
    if b.playback == "recording" or b.mind.state.in_progress:
        print("   ABORT: the box is playing or recording something")
        return
    began = b.playback
    if began == STANDBY:
        began = LIVE if await is_awake(b) else STANDBY
    took: list[float | None] = []

    async def standby_and_time(label: str) -> None:
        await b.send("IRCODE STANDBY")
        secs = await b.wait_for(STANDBY, 10)
        await asyncio.sleep(1.5)
        took.append(secs)
        print(f"   RESULT STANDBY from {label}: loopset after {secs and round(secs, 2)}s, then {b.playback}")

    try:
        print("\n== How long after STANDBY does Mind report loopset?")
        for i in range(repeat):
            if i % 2:
                await b.to_live()
            await b.send("IRCODE TIVO")
            if await b.wait_for(CENTRAL, 8) is None:
                raise RuntimeError(f"never reached TiVo Central (now {b.playback})")
            await standby_and_time("Central (via Live TV)" if i % 2 else "Central (via standby)")
        await to_central(b)
        await b.send("IRCODE NOWSHOWING")
        await asyncio.sleep(3)
        await standby_and_time(f"My Shows ({b.playback})")

        print("\n== After a lost STANDBY, does a resend work?")
        for _ in range(repeat):
            await b.to_live()
            await b.send("IRCODE TIVO")
            await asyncio.sleep(0.5)
            await b.send("IRCODE STANDBY")
            after = await b.settle(4)
            if after != CENTRAL:
                print(f"   RESULT press not lost (now {after})")
                continue
            await standby_and_time("Central, resent after a lost press")
        good = [t for t in took if t is not None]
        print(f"   SUMMARY {len(good)}/{len(took)} confirmed; slowest {max(good, default=0):.2f}s")
        print(f"   RESULT answers TELEPORT LIVETV at the end: {await is_awake(b)}")
    finally:
        # Wake to Live TV first: it also flushes a teleport queued in standby.
        await b.to_live()
        if began == STANDBY:
            await b.to_standby()
        elif began == CENTRAL:
            await to_central(b)
        print(f"   RESTORED to {began}; now {b.playback}")


async def restore(b: Bench, channel: str) -> None:
    print(f"\n== Restoring Live TV on {channel}")
    await b.to_live()
    await b.send(f"SETCH {channel.replace('.', ' ')}")
    await asyncio.sleep(4)
    print(f"   RESULT now {b.playback} on {b.mind.state.playing_channel}")


async def main() -> None:
    what = sys.argv[1]
    host, mak = _env()
    async with aiohttp.ClientSession() as session:
        b = Bench(host, mak, session)
        await b.start()
        try:
            if what == "wake":
                await bench_wake(b)
            elif what == "delay":
                starts = tuple(os.environ.get("BENCH_STARTS", "standby,live").split(","))
                repeat = int(os.environ.get("BENCH_REPEAT", "1"))
                delays = [float(x) for x in sys.argv[2:]] or [0.25, 0.5, 0.75, 1.0, 1.5, 2.0]
                await bench_delay(b, delays, starts, repeat)
            elif what == "livetv":
                await bench_livetv(b)
            elif what == "confirm":
                await bench_confirm(b, int(os.environ.get("BENCH_REPEAT", "6")))
            elif what == "restore":
                await restore(b, sys.argv[2])
        finally:
            await b.stop()


if __name__ == "__main__":
    asyncio.run(main())
