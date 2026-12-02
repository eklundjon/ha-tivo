"""Tests for TiVo favorite channel button entities."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN
from homeassistant.components.button import SERVICE_PRESS
from homeassistant.const import ATTR_ENTITY_ID, CONF_NAME, STATE_UNAVAILABLE, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.tivo.client import TivoCommandError, TivoConnectionError, TivoState
from custom_components.tivo.const import CONF_FAVORITES, DOMAIN
from custom_components.tivo.favorites import favorite_button_unique_id

from .conftest import MOCK_ENTRY_DATA, MOCK_NAME, MOCK_TSN


async def test_favorite_buttons_created_with_logo_and_press(
    hass: HomeAssistant, mock_tivo_client
) -> None:
    """Each configured favorite creates a button entity with optional logo and tunes on press."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=MOCK_NAME,
        data=dict(MOCK_ENTRY_DATA),
        options={
            CONF_FAVORITES: [
                {
                    "id": "fav1",
                    "name": "ABC 7",
                    "channel": "7.1",
                    "logo": "https://example.com/abc7.png",
                },
                {
                    "id": "fav2",
                    "name": "WGN",
                    "channel": "9.1",
                },
            ]
        },
        unique_id=MOCK_TSN,
    )
    entry.add_to_hass(hass)

    with patch("custom_components.tivo.TivoClient", return_value=mock_tivo_client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        ent_reg = er.async_get(hass)
        abc_id = ent_reg.async_get_entity_id(
            Platform.BUTTON, DOMAIN, favorite_button_unique_id(MOCK_TSN, "fav1")
        )
        wgn_id = ent_reg.async_get_entity_id(
            Platform.BUTTON, DOMAIN, favorite_button_unique_id(MOCK_TSN, "fav2")
        )
        assert abc_id == "button.hypnotoad_abc_7"
        assert wgn_id == "button.hypnotoad_wgn"

        abc_state = hass.states.get(abc_id)
        assert abc_state is not None
        assert abc_state.attributes["entity_picture"] == "https://example.com/abc7.png"
        assert abc_state.attributes["channel"] == "7.1"
        assert "icon" not in abc_state.attributes

        wgn_state = hass.states.get(wgn_id)
        assert wgn_state is not None
        assert "entity_picture" not in wgn_state.attributes
        assert wgn_state.attributes["icon"] == "mdi:television-classic"
        assert wgn_state.attributes["channel"] == "9.1"

        # Pressing tunes via client.tune_channel().
        await hass.services.async_call(
            BUTTON_DOMAIN,
            SERVICE_PRESS,
            {ATTR_ENTITY_ID: abc_id},
            blocking=True,
        )
        mock_tivo_client.tune_channel.assert_awaited_once_with("7.1")

        # Availability tracks coordinator connection state.
        mock_tivo_client._callback(TivoState(connected=False, channel="7.1", reason="LOCAL"))
        await hass.async_block_till_done()
        assert hass.states.get(abc_id).state == STATE_UNAVAILABLE


async def test_favorite_button_press_errors(
    hass: HomeAssistant, mock_tivo_client
) -> None:
    """Command and connection failures on press raise translated HomeAssistantError."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=MOCK_NAME,
        data=dict(MOCK_ENTRY_DATA),
        options={CONF_FAVORITES: [{"id": "fav1", "name": "ABC 7", "channel": "7.1"}]},
        unique_id=MOCK_TSN,
    )
    entry.add_to_hass(hass)

    with patch("custom_components.tivo.TivoClient", return_value=mock_tivo_client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        mock_tivo_client.tune_channel = AsyncMock(
            side_effect=TivoCommandError("RECORDING", "CH_FAILED RECORDING News")
        )
        with pytest.raises(HomeAssistantError) as err:
            await hass.services.async_call(
                BUTTON_DOMAIN,
                SERVICE_PRESS,
                {ATTR_ENTITY_ID: "button.hypnotoad_abc_7"},
                blocking=True,
            )
        assert err.value.translation_key == "tune_failed"
        assert (
            str(err.value)
            == "Could not tune TiVo to channel 7.1: CH_FAILED RECORDING News"
        )

        mock_tivo_client.tune_channel = AsyncMock(
            side_effect=TivoConnectionError("Not connected")
        )
        with pytest.raises(HomeAssistantError) as err:
            await hass.services.async_call(
                BUTTON_DOMAIN,
                SERVICE_PRESS,
                {ATTR_ENTITY_ID: "button.hypnotoad_abc_7"},
                blocking=True,
            )
        assert err.value.translation_key == "tune_failed"
        assert str(err.value) == "Could not tune TiVo to channel 7.1: Not connected"


async def test_stale_favorite_button_swept_on_setup(
    hass: HomeAssistant, mock_tivo_client
) -> None:
    """Stale favorite button entities not present in options are removed during setup."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=MOCK_NAME,
        data=dict(MOCK_ENTRY_DATA),
        options={CONF_FAVORITES: [{"id": "keep", "name": "WGN", "channel": "9.1"}]},
        unique_id=MOCK_TSN,
    )
    entry.add_to_hass(hass)

    ent_reg = er.async_get(hass)
    stale = ent_reg.async_get_or_create(
        Platform.BUTTON,
        DOMAIN,
        favorite_button_unique_id(MOCK_TSN, "deleted"),
        config_entry=entry,
    )

    with patch("custom_components.tivo.TivoClient", return_value=mock_tivo_client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert ent_reg.async_get(stale.entity_id) is None
    assert hass.states.get("button.hypnotoad_wgn") is not None


async def test_options_flow_reloads_and_materializes_button(
    hass: HomeAssistant, setup_integration
) -> None:
    """Adding a favorite via options flow reloads the entry and creates its button."""
    entry, _client = setup_integration
    assert hass.states.get("button.hypnotoad_pbs") is None

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_NAME: "PBS",
            "channel": "11.1",
            "logo": "/local/tivo/wttw.png",
            "add_another": False,
        },
    )
    await hass.async_block_till_done()

    state = hass.states.get("button.hypnotoad_pbs")
    assert state is not None
    assert state.attributes["channel"] == "11.1"
    assert state.attributes["entity_picture"] == "/local/tivo/wttw.png"
