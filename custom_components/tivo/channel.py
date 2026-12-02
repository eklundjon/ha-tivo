"""Channel normalization and CH_STATUS parsing for TiVo port 31339."""

from __future__ import annotations

import re
from dataclasses import dataclass

_CHANNEL_RE = re.compile(r"^\s*(\d+)(?:[.\-\s]+(\d+))?\s*$")


@dataclass(frozen=True)
class ChannelStatus:
    """Parsed CH_STATUS update pushed by a TiVo DVR."""

    channel: str
    reason: str
    raw: str

    @property
    def is_recording(self) -> bool:
        """Return True when the status indicates a tuner is recording."""
        return self.reason == "RECORDING"


def normalize_channel(value: str) -> str:
    """Normalize a TiVo channel string to canonical form ('613' or '7.1').

    Accepts zero-padded single channels ('0613'), dot/hyphen/space OTA subchannels
    ('7.1', '7-1', '0007 0001'), and strips leading zeros. Raises ValueError for
    empty, non-numeric, or zero major channels.
    """
    match = _CHANNEL_RE.match(value)
    if match is None:
        raise ValueError(f"Invalid TiVo channel: {value!r}")

    major = int(match.group(1))
    if major <= 0:
        raise ValueError(f"Channel major number must be positive: {value!r}")

    minor_str = match.group(2)
    if minor_str is None:
        return str(major)

    minor = int(minor_str)
    if minor == 0:
        return str(major)
    return f"{major}.{minor}"


def format_wire_channel(channel: str) -> str:
    """Format a channel for outbound SETCH/FORCECH ('7.1' -> '7 1', '613' -> '613').

    Series 4 rejects dot syntax ('SETCH 7.1' returns CH_FAILED MALFORMED_CHANNEL)
    and requires space-separated major and minor numbers.
    """
    canonical = normalize_channel(channel)
    if "." in canonical:
        major, minor = canonical.split(".", 1)
        return f"{major} {minor}"
    return canonical


def parse_ch_status(line: str) -> ChannelStatus | None:
    """Parse a CH_STATUS response line, or return None if not a valid status line.

    Supports both 3-token ('CH_STATUS 0613 LOCAL' / 'CH_STATUS 0007.1 LOCAL') and
    4-token OTA subchannel ('CH_STATUS 0007 0001 LOCAL') formats.
    """
    parts = line.strip().split()
    if len(parts) not in (3, 4) or parts[0] != "CH_STATUS":
        return None

    if len(parts) == 3:
        raw_channel, reason = parts[1], parts[2]
    else:
        raw_channel = f"{parts[1]} {parts[2]}"
        reason = parts[3]

    try:
        channel = normalize_channel(raw_channel)
    except ValueError:
        return None

    return ChannelStatus(channel=channel, reason=reason.upper(), raw=line.strip())
