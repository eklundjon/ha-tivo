"""Tests for the Network Remote Control repair issue."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.tivo.client import TivoBusyError, TivoConnectionError
from custom_components.tivo.const import DOMAIN
from custom_components.tivo.issues import REFUSED_GRACE_SECONDS

from .conftest import MOCK_NAME

REFUSED = TivoConnectionError("refused", refused=True)


class _Clock:
    """Stands in for time.monotonic in the issues module."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock():
    clock = _Clock()
    with patch("custom_components.tivo.issues.time.monotonic", clock):
        yield clock


def _issue(hass: HomeAssistant, entry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(
        DOMAIN, f"network_remote_control_off_{entry.entry_id}"
    )


async def _setup(hass: HomeAssistant, entry, client, *, reload: bool = False) -> None:
    with patch("custom_components.tivo.TivoClient", return_value=client):
        if reload:
            await hass.config_entries.async_reload(entry.entry_id)
        else:
            await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()


async def test_issue_raised_after_setup_keeps_being_refused(
    hass: HomeAssistant, config_entry, mock_tivo_client, clock
) -> None:
    """Refusals during setup retries raise the issue after the grace period; success clears it."""
    mock_tivo_client.start = AsyncMock(side_effect=REFUSED)
    await _setup(hass, config_entry, mock_tivo_client)

    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert config_entry.reason == (
        "TiVo at 192.168.42.83:31339 refused the connection; "
        "Network Remote Control may be turned off on the box"
    )
    assert _issue(hass, config_entry) is None

    clock.now += REFUSED_GRACE_SECONDS
    await _setup(hass, config_entry, mock_tivo_client, reload=True)
    issue = _issue(hass, config_entry)
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.ERROR
    assert issue.is_fixable is False
    assert issue.translation_key == "network_remote_control_off"
    assert issue.translation_placeholders == {
        "name": MOCK_NAME,
        "host": "192.168.42.83",
        "port": "31339",
    }

    mock_tivo_client.start = AsyncMock()
    await _setup(hass, config_entry, mock_tivo_client, reload=True)
    assert config_entry.state is ConfigEntryState.LOADED
    assert _issue(hass, config_entry) is None


async def test_busy_or_unreachable_box_gets_no_issue(
    hass: HomeAssistant, config_entry, mock_tivo_client, clock
) -> None:
    """Busy and timed-out connects reset the refusal clock instead of raising the issue."""
    mock_tivo_client.start = AsyncMock(side_effect=REFUSED)
    await _setup(hass, config_entry, mock_tivo_client)

    for err in (TivoBusyError("busy"), TivoConnectionError("timed out")):
        clock.now += REFUSED_GRACE_SECONDS
        mock_tivo_client.start = AsyncMock(side_effect=err)
        await _setup(hass, config_entry, mock_tivo_client, reload=True)
        assert config_entry.state is ConfigEntryState.SETUP_RETRY
        assert _issue(hass, config_entry) is None

    # The clock restarted, so one more refusal is not yet enough.
    mock_tivo_client.start = AsyncMock(side_effect=REFUSED)
    await _setup(hass, config_entry, mock_tivo_client, reload=True)
    assert _issue(hass, config_entry) is None


async def test_issue_follows_reconnect_attempts_while_loaded(
    hass: HomeAssistant, config_entry, mock_tivo_client, clock
) -> None:
    """While loaded, the client's reconnect results raise and clear the issue."""
    mock_tivo_client.set_connect_result_callback = MagicMock()
    await _setup(hass, config_entry, mock_tivo_client)
    assert config_entry.state is ConfigEntryState.LOADED
    report = mock_tivo_client.set_connect_result_callback.call_args.args[0]

    report(REFUSED)
    assert _issue(hass, config_entry) is None
    clock.now += REFUSED_GRACE_SECONDS
    report(REFUSED)
    assert _issue(hass, config_entry) is not None

    report(None)
    assert _issue(hass, config_entry) is None

    # Unloading (e.g. disabling the entry) removes an open issue.
    report(REFUSED)
    clock.now += REFUSED_GRACE_SECONDS
    report(REFUSED)
    assert _issue(hass, config_entry) is not None
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    assert _issue(hass, config_entry) is None


async def test_removing_entry_in_setup_retry_clears_issue(
    hass: HomeAssistant, config_entry, mock_tivo_client, clock
) -> None:
    """An entry deleted while retrying setup is never unloaded, so removal clears the issue."""
    mock_tivo_client.start = AsyncMock(side_effect=REFUSED)
    await _setup(hass, config_entry, mock_tivo_client)
    clock.now += REFUSED_GRACE_SECONDS
    await _setup(hass, config_entry, mock_tivo_client, reload=True)
    assert _issue(hass, config_entry) is not None

    await hass.config_entries.async_remove(config_entry.entry_id)
    await hass.async_block_till_done()
    assert _issue(hass, config_entry) is None
