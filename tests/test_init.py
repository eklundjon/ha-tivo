"""Tests for TiVo integration setup and unload."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.tivo import TivoRuntimeData
from custom_components.tivo.const import DEFAULT_NAME, DEFAULT_PORT, DOMAIN


async def test_setup_and_unload_entry(hass: HomeAssistant) -> None:
    """Config entry sets up runtime_data and unloads cleanly."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=DEFAULT_NAME,
        data={"host": "192.168.1.50", "port": DEFAULT_PORT},
    )
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert isinstance(entry.runtime_data, TivoRuntimeData)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.NOT_LOADED
