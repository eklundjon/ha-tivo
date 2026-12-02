"""Tests for the TiVo media player entity."""

from __future__ import annotations

from unittest.mock import AsyncMock, call, patch

import pytest
from homeassistant.components.media_player import (
    ATTR_INPUT_SOURCE,
    ATTR_MEDIA_CONTENT_ID,
    ATTR_MEDIA_CONTENT_TYPE,
    SERVICE_PLAY_MEDIA,
    SERVICE_SELECT_SOURCE,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
)
from homeassistant.components.media_player import (
    DOMAIN as MP_DOMAIN,
)
from homeassistant.const import (
    ATTR_ENTITY_ID,
    SERVICE_MEDIA_NEXT_TRACK,
    SERVICE_MEDIA_PAUSE,
    SERVICE_MEDIA_PLAY,
    SERVICE_MEDIA_PREVIOUS_TRACK,
    STATE_UNAVAILABLE,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.tivo.client import TivoCommandError, TivoConnectionError, TivoState
from custom_components.tivo.const import CONF_FAVORITES, DOMAIN
from custom_components.tivo.media_player import TivoMediaPlayerEntity

from .conftest import MOCK_ENTRY_DATA, MOCK_NAME, MOCK_TSN

ENTITY_ID = "media_player.hypnotoad"


@pytest.fixture
def enable_media_player(monkeypatch):
    """Enable the disabled-by-default media_player entity for behavior tests."""
    monkeypatch.setattr(TivoMediaPlayerEntity, "_attr_entity_registry_enabled_default", True)


async def test_media_player_disabled_by_default(
    hass: HomeAssistant, setup_integration
) -> None:
    """Media player registers disabled by default so users opt in deliberately."""
    ent_reg = er.async_get(hass)
    reg_entry = ent_reg.async_get(ENTITY_ID)
    assert reg_entry is not None
    assert reg_entry.unique_id == f"{MOCK_TSN}_media_player"
    assert reg_entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert hass.states.get(ENTITY_ID) is None


async def test_media_player_state_artwork_and_features(
    hass: HomeAssistant, mock_tivo_client, enable_media_player
) -> None:
    """Media player exposes channel artwork, source list, and omits volume/power features."""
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
                    "logo": "/local/tivo/abc7.png",
                },
                {"id": "fav2", "name": "WGN", "channel": "9.1"},
            ]
        },
        unique_id=MOCK_TSN,
    )
    entry.add_to_hass(hass)

    with patch("custom_components.tivo.TivoClient", return_value=mock_tivo_client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        ent_reg = er.async_get(hass)
        assert ent_reg.async_get(ENTITY_ID).unique_id == f"{MOCK_TSN}_media_player"

        state = hass.states.get(ENTITY_ID)
        assert state is not None
        assert state.state == MediaPlayerState.PLAYING
        assert state.attributes["device_class"] == "tv"
        assert state.attributes["media_channel"] == "7.1"
        assert state.attributes["media_title"] == "ABC 7 (7.1)"
        assert state.attributes["media_content_type"] == MediaType.CHANNEL
        assert state.attributes["entity_picture"] == "/local/tivo/abc7.png"
        assert state.attributes["source"] == "Live TV"
        assert state.attributes["source_list"] == ["Live TV", "TiVo", "Guide", "My Shows"]

        features = state.attributes["supported_features"]
        assert not (features & MediaPlayerEntityFeature.VOLUME_SET)
        assert not (features & MediaPlayerEntityFeature.VOLUME_STEP)
        assert not (features & MediaPlayerEntityFeature.VOLUME_MUTE)
        assert not (features & MediaPlayerEntityFeature.TURN_ON)
        assert not (features & MediaPlayerEntityFeature.TURN_OFF)

        # Non-favorite channel falls back to 'Channel <num>' without artwork.
        mock_tivo_client._callback(
            TivoState(connected=True, channel="11.1", reason="LOCAL", recording=False)
        )
        await hass.async_block_till_done()
        state = hass.states.get(ENTITY_ID)
        assert state.state == MediaPlayerState.PLAYING
        assert state.attributes["media_title"] == "Channel 11.1"
        assert "entity_picture" not in state.attributes

        # Connected with no CH_STATUS (menu/standby) -> IDLE.
        mock_tivo_client._callback(TivoState(connected=True))
        await hass.async_block_till_done()
        state = hass.states.get(ENTITY_ID)
        assert state.state == MediaPlayerState.IDLE
        assert "media_title" not in state.attributes
        assert "source" not in state.attributes

        # Disconnected -> unavailable.
        mock_tivo_client._callback(TivoState(connected=False))
        await hass.async_block_till_done()
        assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE


async def test_media_player_transport_and_source(
    hass: HomeAssistant, enable_media_player, setup_integration
) -> None:
    """Transport actions send IRCODEs and select_source sends TELEPORT."""
    _entry, client = setup_integration

    for svc in (
        SERVICE_MEDIA_PLAY,
        SERVICE_MEDIA_PAUSE,
        SERVICE_MEDIA_NEXT_TRACK,
        SERVICE_MEDIA_PREVIOUS_TRACK,
    ):
        await hass.services.async_call(
            MP_DOMAIN, svc, {ATTR_ENTITY_ID: ENTITY_ID}, blocking=True
        )

    assert client.send_ircode.await_args_list == [
        call("PLAY"),
        call("PAUSE"),
        call("CHANNELUP"),
        call("CHANNELDOWN"),
    ]

    await hass.services.async_call(
        MP_DOMAIN,
        SERVICE_SELECT_SOURCE,
        {ATTR_ENTITY_ID: ENTITY_ID, ATTR_INPUT_SOURCE: "Guide"},
        blocking=True,
    )
    await hass.services.async_call(
        MP_DOMAIN,
        SERVICE_SELECT_SOURCE,
        {ATTR_ENTITY_ID: ENTITY_ID, ATTR_INPUT_SOURCE: "My Shows"},
        blocking=True,
    )
    assert client.teleport.await_args_list == [call("GUIDE"), call("NOWPLAYING")]

    # Unknown source -> translated ServiceValidationError.
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            MP_DOMAIN,
            SERVICE_SELECT_SOURCE,
            {ATTR_ENTITY_ID: ENTITY_ID, ATTR_INPUT_SOURCE: "Netflix"},
            blocking=True,
        )
    assert err.value.translation_key == "invalid_source"
    assert str(err.value) == "Unknown TiVo screen 'Netflix'"

    # Connection failure on transport or teleport -> translated HomeAssistantError.
    client.send_ircode = AsyncMock(side_effect=TivoConnectionError("disconnected"))
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            MP_DOMAIN, SERVICE_MEDIA_PLAY, {ATTR_ENTITY_ID: ENTITY_ID}, blocking=True
        )
    assert err.value.translation_key == "command_failed"

    client.teleport = AsyncMock(side_effect=TivoConnectionError("disconnected"))
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            MP_DOMAIN,
            SERVICE_SELECT_SOURCE,
            {ATTR_ENTITY_ID: ENTITY_ID, ATTR_INPUT_SOURCE: "TiVo"},
            blocking=True,
        )
    assert err.value.translation_key == "command_failed"


async def test_media_player_play_media_channel_and_errors(
    hass: HomeAssistant, mock_tivo_client, enable_media_player
) -> None:
    """play_media tunes by channel number or favorite name and translates errors."""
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

        await hass.services.async_call(
            MP_DOMAIN,
            SERVICE_PLAY_MEDIA,
            {
                ATTR_ENTITY_ID: ENTITY_ID,
                ATTR_MEDIA_CONTENT_TYPE: MediaType.CHANNEL,
                ATTR_MEDIA_CONTENT_ID: "9.1",
            },
            blocking=True,
        )
        await hass.services.async_call(
            MP_DOMAIN,
            SERVICE_PLAY_MEDIA,
            {
                ATTR_ENTITY_ID: ENTITY_ID,
                ATTR_MEDIA_CONTENT_TYPE: MediaType.CHANNEL,
                ATTR_MEDIA_CONTENT_ID: "abc 7",
            },
            blocking=True,
        )
        assert mock_tivo_client.tune_channel.await_args_list == [call("9.1"), call("7.1")]

        # Unsupported media type -> ServiceValidationError.
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(
                MP_DOMAIN,
                SERVICE_PLAY_MEDIA,
                {
                    ATTR_ENTITY_ID: ENTITY_ID,
                    ATTR_MEDIA_CONTENT_TYPE: MediaType.MUSIC,
                    ATTR_MEDIA_CONTENT_ID: "track1",
                },
                blocking=True,
            )
        assert err.value.translation_key == "unsupported_media_type"
        assert "TiVo supports 'channel'" in str(err.value)

        # Validation error from TiVo -> ServiceValidationError.
        mock_tivo_client.tune_channel = AsyncMock(
            side_effect=TivoCommandError("INVALID_CHANNEL", "CH_FAILED INVALID_CHANNEL")
        )
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(
                MP_DOMAIN,
                SERVICE_PLAY_MEDIA,
                {
                    ATTR_ENTITY_ID: ENTITY_ID,
                    ATTR_MEDIA_CONTENT_TYPE: MediaType.CHANNEL,
                    ATTR_MEDIA_CONTENT_ID: "9999",
                },
                blocking=True,
            )
        assert err.value.translation_key == "invalid_command"

        # Runtime recording block and connection error -> HomeAssistantError.
        mock_tivo_client.tune_channel = AsyncMock(
            side_effect=TivoCommandError("RECORDING", "CH_FAILED RECORDING News")
        )
        with pytest.raises(HomeAssistantError) as err:
            await hass.services.async_call(
                MP_DOMAIN,
                SERVICE_PLAY_MEDIA,
                {
                    ATTR_ENTITY_ID: ENTITY_ID,
                    ATTR_MEDIA_CONTENT_TYPE: MediaType.CHANNEL,
                    ATTR_MEDIA_CONTENT_ID: "5.1",
                },
                blocking=True,
            )
        assert err.value.translation_key == "tune_failed"
        assert "CH_FAILED RECORDING News" in str(err.value)

        mock_tivo_client.tune_channel = AsyncMock(
            side_effect=TivoConnectionError("Not connected")
        )
        with pytest.raises(HomeAssistantError) as err:
            await hass.services.async_call(
                MP_DOMAIN,
                SERVICE_PLAY_MEDIA,
                {
                    ATTR_ENTITY_ID: ENTITY_ID,
                    ATTR_MEDIA_CONTENT_TYPE: MediaType.CHANNEL,
                    ATTR_MEDIA_CONTENT_ID: "5.1",
                },
                blocking=True,
            )
        assert err.value.translation_key == "tune_failed"
