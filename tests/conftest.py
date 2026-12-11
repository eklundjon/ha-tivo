"""Shared fixtures for TiVo integration tests."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState

from .ha_compat import MockConfigEntry

# Make custom_components importable from the repo root.
sys.path.insert(0, str(Path(__file__).parent.parent))

from datetime import UTC, datetime

from custom_components.tivo.client import TivoClient, TivoState
from custom_components.tivo.const import (
    CONF_MAK,
    CONF_MODEL,
    CONF_SW_VERSION,
    CONF_TSN,
    DEFAULT_MIND_PORT,
    DEFAULT_PORT,
    DOMAIN,
)
from custom_components.tivo.mind_client import (
    MindPlaybackInfo,
    MindProgram,
    MindState,
    MindTunerState,
    TivoMindClient,
)

MOCK_HOST = "192.168.42.83"
MOCK_PORT = DEFAULT_PORT
MOCK_NAME = "Hypnotoad"
MOCK_TSN = "7460000000000A0"
MOCK_MAK = "1234567890"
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


@pytest.fixture
def hass_config_dir(tmp_path: Path) -> str:
    """Give each test's Home Assistant an empty config directory of its own.

    pytest-homeassistant otherwise uses tests/testing_config, so the logo cache
    directory async_setup creates would land in the repo and carry over between
    tests. PHACC, in the minimum job, has no such fixture: there this goes
    unused and Home Assistant gets a directory inside that package.
    """
    return str(tmp_path)


@pytest.fixture(autouse=True)
async def unload_entries_before_teardown(hass):
    """Unload TiVo entries with async_unload_entry stubbed, before hass stops.

    Tests that patch async_setup_entry leave entries LOADED with no (or stale)
    runtime_data and no platforms, so the real unload fails during hass
    teardown. A failed unload can leave a storage save timer pending, which the
    harness then reports as a lingering timer on slower CI runners. Clients in
    tests are mocks, so nothing needs the real unload here.
    """
    yield
    loaded = [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED
    ]
    if loaded:
        with patch("custom_components.tivo.async_unload_entry", return_value=True):
            for entry in loaded:
                await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()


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
    """Return a MagicMock standing in for TivoClient.

    Specced, so code calling a method the real client doesn't have fails.
    """
    client = MagicMock(spec=TivoClient)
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


@pytest.fixture
def mock_mind_client():
    """Return a MagicMock standing in for TivoMindClient.

    Specced, so code calling a method the real client doesn't have fails.
    """
    client = MagicMock(spec=TivoMindClient)
    client.host = MOCK_HOST
    client.port = DEFAULT_MIND_PORT
    client.state = MindState(
        connected=True,
        body_id=f"tsn:{MOCK_TSN}",
        software_version=MOCK_SW_VERSION,
        disk_used_kb=267909120,
        disk_size_kb=1922744016,
        playback_type="liveCache",
        playing_channel="7.1",
        tuners=(
            MindTunerState(
                tuner_id="foreground",
                channel="7.1",
                call_sign="KTBCDT",
                program=MindProgram(
                    title="Good Day Austin",
                    description="Local morning news",
                    duration=3600,
                    channel="7.1",
                    call_sign="KTBCDT",
                ),
            ),
            MindTunerState(
                tuner_id="background",
                channel="7.2",
                call_sign="KTBCDT2",
                program=MindProgram(
                    title="Classic Movie",
                    duration=7200,
                    channel="7.2",
                    call_sign="KTBCDT2",
                ),
            ),
        ),
        playback=MindPlaybackInfo(
            begin_ms=0,
            end_ms=1800000,
            position_ms=1800000,
            speed=100,
            updated_at=datetime(2026, 12, 2, 14, 30, 0, tzinfo=UTC),
        ),
    )
    client.connected = True
    client.start = AsyncMock()
    client.stop = AsyncMock()
    client.async_get_channels = AsyncMock(return_value=[])
    client.async_get_grid_now = AsyncMock(return_value=[])
    client.async_get_folder_items = AsyncMock(return_value=[])
    client.async_get_collection_image = AsyncMock(return_value=None)
    client.async_play_recording = AsyncMock()
    client.async_seek = AsyncMock()
    client.async_refresh_periodic = AsyncMock()
    client._callback = None

    def _set_callback(cb):
        client._callback = cb

    client.set_state_callback = MagicMock(side_effect=_set_callback)
    return client


@pytest.fixture
def config_entry_with_mak(hass) -> MockConfigEntry:
    """Return a MockConfigEntry configured with an optional MAK."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=MOCK_NAME,
        data={**MOCK_ENTRY_DATA, CONF_MAK: MOCK_MAK},
        options={},
        unique_id=MOCK_TSN,
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
async def setup_integration_with_mak(
    hass, config_entry_with_mak, mock_tivo_client, mock_mind_client
):
    """Set up the TiVo integration with both TivoClient and TivoMindClient patched."""
    with (
        patch("custom_components.tivo.TivoClient", return_value=mock_tivo_client),
        patch("custom_components.tivo.TivoMindClient", return_value=mock_mind_client),
    ):
        assert await hass.config_entries.async_setup(config_entry_with_mak.entry_id)
        await hass.async_block_till_done()
        yield config_entry_with_mak, mock_tivo_client, mock_mind_client
