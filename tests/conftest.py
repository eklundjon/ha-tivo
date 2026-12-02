"""Shared fixtures for TiVo integration tests."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

# Make custom_components importable from the repo root.
sys.path.insert(0, str(Path(__file__).parent.parent))

from custom_components.tivo.client import TivoState
from custom_components.tivo.const import (
    CONF_MODEL,
    CONF_SW_VERSION,
    CONF_TSN,
    DEFAULT_PORT,
    DOMAIN,
)

MOCK_HOST = "192.168.42.83"
MOCK_PORT = DEFAULT_PORT
MOCK_NAME = "Hypnotoad"
MOCK_TSN = "7460000000000A0"
MOCK_MODEL = "Series 4 (Premiere)"
MOCK_SW_VERSION = "20.7.4d.RC15-746-2-746"

MOCK_ENTRY_DATA = {
    "host": MOCK_HOST,
    "port": MOCK_PORT,
    CONF_TSN: MOCK_TSN,
    CONF_MODEL: MOCK_MODEL,
    CONF_SW_VERSION: MOCK_SW_VERSION,
}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Enable loading custom_components/tivo during tests."""
    yield


@pytest.fixture(autouse=True)
def bypass_frontend_setup():
    """Stub frontend setup and extra-JS registration (PHACC lacks frontend wheel)."""
    with (
        patch("homeassistant.components.frontend.async_setup", return_value=True),
        patch("custom_components.tivo.add_extra_js_url"),
    ):
        yield


@pytest.fixture
def mock_tivo_client():
    """Return a MagicMock standing in for TivoClient."""
    client = MagicMock()
    client.host = MOCK_HOST
    client.port = MOCK_PORT
    client.state = TivoState(
        connected=True,
        channel="7.1",
        reason="LOCAL",
        recording=False,
        last_raw_status="CH_STATUS 0007 0001 LOCAL",
    )
    client.connected = True
    client.recent_traffic = ["<<< CH_STATUS 0007 0001 LOCAL"]
    client.start = AsyncMock()
    client.stop = AsyncMock()
    client.send_ircode = AsyncMock()
    client.send_keyboard = AsyncMock()
    client.teleport = AsyncMock()
    client.tune_channel = AsyncMock()
    client.send_command = AsyncMock()
    client._callback = None

    def _set_callback(cb):
        client._callback = cb

    client.set_state_callback = MagicMock(side_effect=_set_callback)
    return client


@pytest.fixture
def config_entry(hass) -> MockConfigEntry:
    """Return a MockConfigEntry added to hass."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=MOCK_NAME,
        data=dict(MOCK_ENTRY_DATA),
        options={},
        unique_id=MOCK_TSN,
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
async def setup_integration(hass, config_entry, mock_tivo_client):
    """Set up the TiVo integration with a patched TivoClient."""
    with patch("custom_components.tivo.TivoClient", return_value=mock_tivo_client):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
        yield config_entry, mock_tivo_client
