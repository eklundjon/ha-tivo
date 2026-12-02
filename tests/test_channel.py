"""Unit tests for TiVo channel normalization and CH_STATUS parsing."""

from __future__ import annotations

import pytest

from custom_components.tivo.channel import (
    ChannelStatus,
    format_wire_channel,
    normalize_channel,
    parse_ch_status,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("613", "613"),
        ("0613", "613"),
        (" 0007 ", "7"),
        ("7.1", "7.1"),
        ("0007.0001", "7.1"),
        ("0007 0001", "7.1"),
        ("7-1", "7.1"),
        ("0007 0000", "7"),
    ],
)
def test_normalize_channel_valid(raw: str, expected: str) -> None:
    """Valid channel strings normalize to canonical form without leading zeros."""
    assert normalize_channel(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["", "   ", "0", "0000", "0.1", "abc", "7.1.2", "-7", "7."],
)
def test_normalize_channel_invalid(raw: str) -> None:
    """Invalid channel strings raise ValueError."""
    with pytest.raises(ValueError):
        normalize_channel(raw)


@pytest.mark.parametrize(
    ("channel", "expected_wire"),
    [
        ("613", "613"),
        ("0613", "613"),
        ("7.1", "7 1"),
        ("0007 0001", "7 1"),
        ("7-2", "7 2"),
    ],
)
def test_format_wire_channel(channel: str, expected_wire: str) -> None:
    """Outbound wire formatting uses space-separated subchannels."""
    assert format_wire_channel(channel) == expected_wire


def test_format_wire_channel_invalid() -> None:
    """Invalid channels raise ValueError before sending."""
    with pytest.raises(ValueError):
        format_wire_channel("bad")


def test_parse_ch_status_three_token() -> None:
    """Parse 3-token cable/single-channel status."""
    status = parse_ch_status("CH_STATUS 0613 LOCAL")
    assert status == ChannelStatus(channel="613", reason="LOCAL", raw="CH_STATUS 0613 LOCAL")
    assert status.is_recording is False


def test_parse_ch_status_four_token_ota() -> None:
    """Parse 4-token Series 4 OTA subchannel status."""
    status = parse_ch_status("CH_STATUS 0007 0001 RECORDING")
    assert status == ChannelStatus(
        channel="7.1", reason="RECORDING", raw="CH_STATUS 0007 0001 RECORDING"
    )
    assert status.is_recording is True


def test_parse_ch_status_three_token_dotted() -> None:
    """Defensively accept 3-token dotted subchannel status."""
    status = parse_ch_status("CH_STATUS 0007.2 REMOTE")
    assert status == ChannelStatus(channel="7.2", reason="REMOTE", raw="CH_STATUS 0007.2 REMOTE")


@pytest.mark.parametrize(
    "line",
    [
        "",
        "LIVETV_READY",
        "CH_FAILED NO_LIVE",
        "CH_STATUS 0007",
        "CH_STATUS 0000 LOCAL",
        "CH_STATUS abc LOCAL",
    ],
)
def test_parse_ch_status_non_status(line: str) -> None:
    """Non-status or malformed CH_STATUS lines return None."""
    assert parse_ch_status(line) is None
