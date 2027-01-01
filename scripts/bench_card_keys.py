"""Bench the card's TIVO, LIVETV, GUIDE and NOWSHOWING keys, awake and in standby.

Presses each key, logs what ports 31339 and 1502 report, then puts the box back
how it was. Stops without pressing anything if the box is playing or recording,
or if something else holds port 31339. Results are in docs/LOCAL_APIS.md.

Usage (TIVO_HOST and TIVO_MAK from the environment or .env, as in bench_power.py):
    .venv/bin/python scripts/bench_card_keys.py            # every key
    .venv/bin/python scripts/bench_card_keys.py standby    # NOWSHOWING and TIVO from standby
"""

from __future__ import annotations

import asyncio
import sys
from typing import Any

import aiohttp
from bench_power import CENTRAL, LIVE, STANDBY, Bench, _env, is_awake


async def press(b: Bench, key: str, secs: float = 4.0) -> dict[str, Any]:
    """Send a key and collect what both ports report over the next few seconds."""
    n_lines, n_transitions = len(b.lines), len(b.transitions)
    sent = await b.send(key)
    await asyncio.sleep(secs)
    return {
        "end": b.playback,
        "ch": b.mind.state.playing_channel,
        "mind": [(round(t - sent, 2), p) for t, p in b.transitions[n_transitions:]],
        "port31339": [line for _, line in b.lines[n_lines:]],
    }


async def go_central(b: Bench, settle: float) -> None:
    if b.playback != CENTRAL:
        await b.send("IRCODE TIVO")
        if await b.wait_for(CENTRAL, 8) is None:
            raise RuntimeError(f"never reached TiVo Central (now {b.playback})")
    await asyncio.sleep(settle)


async def go_standby(b: Bench, settle: float) -> None:
    await go_central(b, settle)
    await b.send("IRCODE STANDBY")
    if await b.wait_for(STANDBY, 12) is None:
        raise RuntimeError(f"never reached standby (now {b.playback})")
    await asyncio.sleep(2)


async def press_in_standby(b: Bench, key: str, settle: float) -> None:
    """Press a key we expect standby to ignore, and check whether it woke the box."""
    await go_standby(b, settle)
    result = await press(b, key, 5)
    awake = await is_awake(b)
    print(f"RESULT standby {key}", result, "awake after =", awake)
    if not awake:
        await press(b, "IRCODE LIVETV", 5)  # wake, and flush the queued teleport


async def bench_standby_only(b: Bench, settle: float) -> None:
    awake = await is_awake(b)
    print("RESULT awake at start =", awake)
    if not awake:
        await press(b, "IRCODE LIVETV", 5)
    await press_in_standby(b, "IRCODE NOWSHOWING", settle)
    await go_standby(b, settle)
    print("RESULT standby IRCODE TIVO", await press(b, "IRCODE TIVO", 5))


async def bench_all(b: Bench, settle: float) -> None:
    print("RESULT awake: at live =", await is_awake(b))
    await asyncio.sleep(1)
    print("RESULT awake live LIVETV", await press(b, "IRCODE LIVETV"))
    print("RESULT awake live LIVETV again", await press(b, "IRCODE LIVETV"))
    print("RESULT awake live TIVO", await press(b, "IRCODE TIVO"))
    for key in ("IRCODE GUIDE", "IRCODE NOWSHOWING", "TELEPORT NOWPLAYING"):
        await go_central(b, settle)
        print(f"RESULT awake central {key}", await press(b, key))
    for key in ("IRCODE GUIDE", "IRCODE NOWSHOWING"):
        await press_in_standby(b, key, settle)
    for key in ("IRCODE TIVO", "IRCODE LIVETV"):
        await go_standby(b, settle)
        print(f"RESULT standby {key}", await press(b, key))


async def run(b: Bench, *, standby_only: bool) -> None:
    state = b.mind.state
    if b._read_task.done():
        print("ABORT: port 31339 is held by another client")
        return
    if not b.mind.connected or not b.playback:
        print("ABORT: no Mind state")
        return
    print("START", b.playback, "tuners", [t.channel for t in state.tuners])
    if b.playback == "recording" or state.in_progress:
        print("ABORT: the box is playing or recording something")
        return

    settle = 4.0 if standby_only else 1.5
    began = b.playback
    if began == STANDBY:
        awake = await is_awake(b)
        print("RESULT initial loopset, awake =", awake)
        began = "menu" if awake else "standby"
        if not awake:
            print("RESULT standby IRCODE LIVETV", await press(b, "IRCODE LIVETV", 6))
    try:
        if standby_only:
            await bench_standby_only(b, settle)
        else:
            await bench_all(b, settle)
    finally:
        if began == "standby":
            await go_standby(b, settle)
        elif began == LIVE:
            await is_awake(b)  # TELEPORT LIVETV, so this also returns to Live TV
        else:
            await go_central(b, settle)
        await asyncio.sleep(1)
        print("RESTORED to", began, "| now", b.playback)


async def main() -> None:
    host, mak = _env()
    async with aiohttp.ClientSession() as session:
        b = Bench(host, mak, session)
        try:
            await b.start()
        except OSError as err:
            print("ABORT: cannot connect to port 31339:", err)
            await b.mind.stop()
            return
        try:
            await run(b, standby_only="standby" in sys.argv[1:])
        finally:
            await b.stop()


if __name__ == "__main__":
    asyncio.run(main())
