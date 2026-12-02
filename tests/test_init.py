"""Tests for TiVo integration setup, coordinator push, entity base, and unload."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from custom_components.tivo import TivoRuntimeData
from custom_components.tivo.client import TivoBusyError, TivoConnectionError, TivoState
from custom_components.tivo.const import DOMAIN
from custom_components.tivo.entity import TivoEntity

from .conftest import MOCK_MODEL, MOCK_NAME, MOCK_SW_VERSION, MOCK_TSN


async def test_setup_coordinator_device_and_unload(
    hass: HomeAssistant, setup_integration
) -> None:
    """Entry sets up runtime_data, registers device, propagates push state, and unloads."""
    entry, client = setup_integration

    assert entry.state is ConfigEntryState.LOADED
    assert isinstance(entry.runtime_data, TivoRuntimeData)
    assert entry.runtime_data.client is client
    assert entry.runtime_data.coordinator.data.channel == "7.1"

    registry = dr.async_get(hass)
    devices = dr.async_entries_for_config_entry(registry, entry.entry_id)
    assert len(devices) == 1
    device = devices[0]
    assert device.manufacturer == "TiVo"
    assert device.name == MOCK_NAME
    assert device.model == MOCK_MODEL
    assert device.sw_version == MOCK_SW_VERSION
    assert device.serial_number == MOCK_TSN
    assert (DOMAIN, MOCK_TSN) in device.identifiers

    # Base entity reflects coordinator push updates and availability.
    entity = TivoEntity(entry.runtime_data.coordinator, entry)
    assert entity.has_entity_name is True
    assert entity.available is True

    client._callback(TivoState(connected=False, channel="7.1", reason="LOCAL"))
    assert entry.runtime_data.coordinator.data.connected is False
    assert entity.available is False

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.NOT_LOADED
    client.stop.assert_awaited_once()


async def test_homeassistant_stop_closes_client(
    hass: HomeAssistant, setup_integration
) -> None:
    """Firing EVENT_HOMEASSISTANT_STOP cleanly stops the TCP client."""
    _entry, client = setup_integration

    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()

    client.stop.assert_awaited_once()


async def test_setup_entry_connection_error_retries(
    hass: HomeAssistant, config_entry, mock_tivo_client
) -> None:
    """TivoConnectionError puts entry in SETUP_RETRY with rendered translated reason."""
    mock_tivo_client.start = AsyncMock(side_effect=TivoConnectionError("refused"))

    with patch("custom_components.tivo.TivoClient", return_value=mock_tivo_client):
        assert not await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert config_entry.reason == "Could not connect to TiVo at 192.168.42.83:31339"


async def test_setup_entry_busy_error_retries(
    hass: HomeAssistant, config_entry, mock_tivo_client
) -> None:
    """TivoBusyError puts entry in SETUP_RETRY with rendered translated busy reason."""
    mock_tivo_client.start = AsyncMock(side_effect=TivoBusyError("busy"))

    with patch("custom_components.tivo.TivoClient", return_value=mock_tivo_client):
        assert not await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert (
        config_entry.reason
        == "TiVo at 192.168.42.83:31339 closed the connection immediately; "
        "another client may be connected"
    )
