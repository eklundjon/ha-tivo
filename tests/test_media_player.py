"""Tests for the TiVo media player entity."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, call, patch

import pytest
from homeassistant.components.media_player import (
    ATTR_INPUT_SOURCE,
    ATTR_MEDIA_CONTENT_ID,
    ATTR_MEDIA_CONTENT_TYPE,
    ATTR_MEDIA_SEEK_POSITION,
    SERVICE_PLAY_MEDIA,
    SERVICE_SELECT_SOURCE,
    BrowseError,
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
    SERVICE_MEDIA_SEEK,
    STATE_UNAVAILABLE,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er

from custom_components.tivo.client import TivoCommandError, TivoConnectionError, TivoState
from custom_components.tivo.const import CONF_FAVORITES, CONF_MAK, DOMAIN
from custom_components.tivo.media_player import TivoMediaPlayerEntity
from custom_components.tivo.mind_client import (
    MindChannel,
    MindFolderItem,
    MindPlaybackInfo,
    MindProgram,
    MindRecording,
    MindState,
    TivoMindCommandError,
    TivoMindConnectionError,
)

from .conftest import MOCK_ENTRY_DATA, MOCK_MAK, MOCK_NAME, MOCK_TSN
from .ha_compat import MockConfigEntry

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


async def test_media_player_auto_enabled_when_mak_added(
    hass: HomeAssistant, setup_integration, mock_mind_client
) -> None:
    """Adding a MAK to a port-31339 entry auto-enables an integration-disabled media player."""
    entry, client = setup_integration
    ent_reg = er.async_get(hass)
    assert ent_reg.async_get(ENTITY_ID).disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert hass.states.get(ENTITY_ID) is None

    # Adding a MAK via entry update triggers reload and auto-enables the entity.
    with (
        patch("custom_components.tivo.TivoClient", return_value=client),
        patch("custom_components.tivo.TivoMindClient", return_value=mock_mind_client),
    ):
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_MAK: MOCK_MAK}
        )
        await hass.async_block_till_done()

    reg_entry = ent_reg.async_get(ENTITY_ID)
    assert reg_entry is not None
    assert reg_entry.disabled_by is None
    assert hass.states.get(ENTITY_ID) is not None


async def test_media_player_respects_user_disable_when_mak_added(
    hass: HomeAssistant, setup_integration, mock_mind_client
) -> None:
    """Adding a MAK does not override an explicit user disable on the media player."""
    entry, client = setup_integration
    ent_reg = er.async_get(hass)
    ent_reg.async_update_entity(ENTITY_ID, disabled_by=er.RegistryEntryDisabler.USER)

    with (
        patch("custom_components.tivo.TivoClient", return_value=client),
        patch("custom_components.tivo.TivoMindClient", return_value=mock_mind_client),
    ):
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_MAK: MOCK_MAK}
        )
        await hass.async_block_till_done()

    reg_entry = ent_reg.async_get(ENTITY_ID)
    assert reg_entry is not None
    assert reg_entry.disabled_by is er.RegistryEntryDisabler.USER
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

    # Without a MAK, the port-31339 channel stays latched through standby and menus,
    # so Live TV always sends IRCODE LIVETV even though source reads "Live TV"
    # (review finding 15).
    client.send_ircode.reset_mock()
    client.teleport.reset_mock()
    assert hass.states.get(ENTITY_ID).attributes["source"] == "Live TV"
    await hass.services.async_call(
        MP_DOMAIN,
        SERVICE_SELECT_SOURCE,
        {ATTR_ENTITY_ID: ENTITY_ID, ATTR_INPUT_SOURCE: "Live TV"},
        blocking=True,
    )
    client.send_ircode.assert_awaited_once_with("LIVETV")
    client.teleport.assert_not_awaited()

    # Unknown source -> translated ServiceValidationError.
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            MP_DOMAIN,
            SERVICE_SELECT_SOURCE,
            {ATTR_ENTITY_ID: ENTITY_ID, ATTR_INPUT_SOURCE: "Netflix"},
            blocking=True,
        )
    assert err.value.translation_key == "invalid_source"
    assert str(err.value) == "Unknown TiVo screen Netflix"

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


async def test_media_player_live_tv_source_with_mak(
    hass: HomeAssistant, setup_integration_with_mak
) -> None:
    """With a MAK, Live TV is skipped only when port 1502 confirms liveCache."""
    _entry, client, mind = setup_integration_with_mak

    # Mind reports liveCache: already on Live TV, so no key (avoids the tuner swap).
    await hass.services.async_call(
        MP_DOMAIN,
        SERVICE_SELECT_SOURCE,
        {ATTR_ENTITY_ID: ENTITY_ID, ATTR_INPUT_SOURCE: "Live TV"},
        blocking=True,
    )
    client.send_ircode.assert_not_awaited()

    # Standby or a menu (loopset): IRCODE LIVETV wakes or switches to Live TV.
    mind._callback(MindState(connected=True, playback_type="loopset"))
    await hass.async_block_till_done()
    await hass.services.async_call(
        MP_DOMAIN,
        SERVICE_SELECT_SOURCE,
        {ATTR_ENTITY_ID: ENTITY_ID, ATTR_INPUT_SOURCE: "Live TV"},
        blocking=True,
    )
    client.send_ircode.assert_awaited_once_with("LIVETV")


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
        assert "TiVo supports channel" in str(err.value)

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


async def test_media_player_enabled_with_mak_and_mind_enrichment(
    hass: HomeAssistant, mock_tivo_client, mock_mind_client
) -> None:
    """With MAK configured, media_player is enabled by default with real state, EPG, and seek."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=MOCK_NAME,
        data={**MOCK_ENTRY_DATA, CONF_MAK: MOCK_MAK},
        options={
            CONF_FAVORITES: [
                {"id": "fav1", "name": "Fox 7", "channel": "7.1", "logo": "/local/tivo/fox7.png"}
            ]
        },
        unique_id=MOCK_TSN,
    )
    entry.add_to_hass(hass)

    with (
        patch("custom_components.tivo.TivoClient", return_value=mock_tivo_client),
        patch("custom_components.tivo.TivoMindClient", return_value=mock_mind_client),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(ENTITY_ID)
        assert state is not None
        assert state.state == MediaPlayerState.PLAYING
        assert state.attributes["media_title"] == "Good Day Austin"
        assert state.attributes["media_channel"] == "7.1"
        assert state.attributes["media_duration"] == 1800
        assert state.attributes["media_position"] == 1800
        assert state.attributes["entity_picture"] == "/local/tivo/fox7.png"
        assert state.attributes["playback_speed"] == 100
        assert state.attributes["call_sign"] == "KTBCDT"
        features = state.attributes["supported_features"]
        assert features & MediaPlayerEntityFeature.SEEK
        assert features & MediaPlayerEntityFeature.BROWSE_MEDIA
        assert "program_description" in TivoMediaPlayerEntity._unrecorded_attributes

        # Pause pushed via Mind WS -> PAUSED
        mock_mind_client._callback(
            MindState(
                connected=True,
                playback_type="recording",
                playing_recording_id="tivo:rc.42",
                playing_recording=MindRecording(
                    recording_id="tivo:rc.42",
                    title="Community",
                    subtitle="Pilot",
                    channel="31.3",
                    duration=1800,
                    image_url="http://i.tivo.com/community.jpg",
                ),
                playback=MindPlaybackInfo(
                    begin_ms=0,
                    end_ms=1800000,
                    position_ms=120000,
                    speed=0,
                    updated_at=datetime(2026, 12, 2, 14, 35, 0, tzinfo=UTC),
                ),
            )
        )
        await hass.async_block_till_done()
        state = hass.states.get(ENTITY_ID)
        assert state.state == MediaPlayerState.PAUSED
        assert state.attributes["media_content_type"] == MediaType.VIDEO
        assert state.attributes["media_title"] == "Community - Pilot"
        assert state.attributes["media_series_title"] == "Community"
        assert state.attributes["source"] == "My Shows"
        assert state.attributes["media_position"] == 120
        assert state.attributes["entity_picture"].startswith(
            f"/api/media_player_proxy/{ENTITY_ID}?"
        )

        # Menu / idle pushed via Mind WS -> IDLE with no progress bar
        mock_mind_client._callback(MindState(connected=True, playback_type="loopset"))
        await hass.async_block_till_done()
        state = hass.states.get(ENTITY_ID)
        assert state.state == MediaPlayerState.IDLE
        assert "media_title" not in state.attributes
        assert "media_duration" not in state.attributes

        # Seek & play_media(VIDEO) call Mind WS
        await hass.services.async_call(
            MP_DOMAIN,
            SERVICE_MEDIA_SEEK,
            {ATTR_ENTITY_ID: ENTITY_ID, ATTR_MEDIA_SEEK_POSITION: 180.0},
            blocking=True,
        )
        mock_mind_client.async_seek.assert_awaited_once_with(180000)

        # play_media(VIDEO) while in loopset (possible standby) wakes with IRCODE TIVO
        # and waits asynchronously for Mind 'idle' before launching uiNavigate playback.
        async def _wake_to_idle(code: str) -> None:
            if code == "TIVO":
                hass.loop.call_later(
                    0.01,
                    mock_mind_client._callback,
                    MindState(connected=True, playback_type="idle"),
                )

        mock_tivo_client.send_ircode = AsyncMock(side_effect=_wake_to_idle)
        await hass.services.async_call(
            MP_DOMAIN,
            SERVICE_PLAY_MEDIA,
            {
                ATTR_ENTITY_ID: ENTITY_ID,
                ATTR_MEDIA_CONTENT_TYPE: MediaType.VIDEO,
                ATTR_MEDIA_CONTENT_ID: "tivo:rc.42",
            },
            blocking=True,
        )
        mock_tivo_client.send_ircode.assert_awaited_once_with("TIVO")
        mock_mind_client.async_play_recording.assert_awaited_once_with("tivo:rc.42")

        # When already awake ('idle'), play_media(VIDEO) launches directly without IRCODE TIVO.
        mock_tivo_client.send_ircode.reset_mock()
        mock_mind_client.async_play_recording.reset_mock()
        await hass.services.async_call(
            MP_DOMAIN,
            SERVICE_PLAY_MEDIA,
            {
                ATTR_ENTITY_ID: ENTITY_ID,
                ATTR_MEDIA_CONTENT_TYPE: MediaType.VIDEO,
                ATTR_MEDIA_CONTENT_ID: "tivo:rc.43",
            },
            blocking=True,
        )
        mock_tivo_client.send_ircode.assert_not_awaited()
        mock_mind_client.async_play_recording.assert_awaited_once_with("tivo:rc.43")

        # Seek error -> HomeAssistantError
        mock_mind_client.async_seek = AsyncMock(
            side_effect=TivoMindConnectionError("offline")
        )
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(
                MP_DOMAIN,
                SERVICE_MEDIA_SEEK,
                {ATTR_ENTITY_ID: ENTITY_ID, ATTR_MEDIA_SEEK_POSITION: 30.0},
                blocking=True,
            )


async def test_media_player_browse_media(
    hass: HomeAssistant, mock_tivo_client, mock_mind_client
) -> None:
    """browse_media exposes Live TV (On Now) with favorites first and My Shows folders."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=MOCK_NAME,
        data={**MOCK_ENTRY_DATA, CONF_MAK: MOCK_MAK},
        options={
            CONF_FAVORITES: [
                {"id": "fav1", "name": "NBC 36", "channel": "36.1", "logo": "/local/tivo/nbc.png"}
            ]
        },
        unique_id=MOCK_TSN,
    )
    entry.add_to_hass(hass)

    mock_mind_client.async_get_grid_now = AsyncMock(
        return_value=[
            (
                MindChannel("7.1", "7-1", "KTBCDT"),
                MindProgram(
                    title="Good Day Austin",
                    channel="7.1",
                    collection_id="tivo:cl.700",
                ),
            ),
            (
                MindChannel("36.1", "36-1", "KXANDT"),
                MindProgram(
                    title="Today Show",
                    channel="36.1",
                    collection_id="tivo:cl.360",
                ),
            ),
        ]
    )
    mock_mind_client.async_get_folder_items = AsyncMock(
        side_effect=[
            [
                MindFolderItem(
                    "tivo:rf.0",
                    "TiVo Suggestions",
                    folder_type="suggestion",
                    item_count=942,
                    is_suggestion=True,
                ),
                MindFolderItem(
                    "tivo:rf.100",
                    "NFL Playoff",
                    folder_type="series",
                    item_count=3,
                    collection_id="tivo:cl.100",
                ),
                MindFolderItem(
                    "tivo:rf.200",
                    "Parade",
                    child_recording_id="tivo:rc.200",
                    collection_id="tivo:cl.200",
                ),
            ],
            [
                MindFolderItem(
                    "tivo:rf.101",
                    "Super Bowl LX",
                    child_recording_id="tivo:rc.101",
                    collection_id="tivo:cl.100",
                ),
            ],
        ]
    )
    mock_mind_client.async_get_collection_image = AsyncMock(
        return_value="https://i.tivo.com/images-production/collection/100/banner_360x270.jpg"
    )

    with (
        patch("custom_components.tivo.TivoClient", return_value=mock_tivo_client),
        patch("custom_components.tivo.TivoMindClient", return_value=mock_mind_client),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        comp = hass.data["entity_components"][MP_DOMAIN]
        entity: TivoMediaPlayerEntity = comp.get_entity(ENTITY_ID)

        root = await entity.async_browse_media()
        assert [c.media_content_id for c in root.children] == ["live", "my_shows"]

        live = await entity.async_browse_media("live", "live")
        # Configured favorite 36.1 keeps its local logo; non-favorite 7.1 gets browse proxy URL.
        assert [c.media_content_id for c in live.children] == ["36.1", "7.1"]
        assert live.children[0].title == "36.1 NBC 36 - Today Show"
        assert live.children[0].thumbnail == "/local/tivo/nbc.png"
        assert live.children[1].title == "7.1 KTBCDT - Good Day Austin"
        assert live.children[1].thumbnail is not None
        assert "/api/media_player_proxy/" in live.children[1].thumbnail
        assert "media_image_id=tivo:cl.700" in live.children[1].thumbnail

        shows = await entity.async_browse_media("my_shows", "my_shows")
        # Suggestions sorted last; folders and recordings with collectionId get proxy URLs.
        assert [c.media_content_id for c in shows.children] == [
            "tivo:rf.100",
            "tivo:rc.200",
            "tivo:rf.0",
        ]
        assert shows.children[0].can_expand is True
        assert shows.children[0].thumbnail is not None
        assert "media_image_id=tivo:cl.100" in shows.children[0].thumbnail
        assert shows.children[1].can_play is True
        assert shows.children[1].thumbnail is not None
        assert shows.children[2].thumbnail is None

        folder = await entity.async_browse_media("folder", "tivo:rf.100")
        assert len(folder.children) == 1
        assert folder.children[0].media_content_id == "tivo:rc.101"
        assert folder.children[0].media_content_type == MediaType.VIDEO
        assert folder.children[0].thumbnail is not None

        # async_get_browse_image resolves collectionId and proxies via _async_fetch_image.
        with patch.object(
            entity,
            "_async_fetch_image",
            new=AsyncMock(return_value=(b"\xff\xd8fakejpeg", "image/jpeg")),
        ) as mock_fetch:
            img_bytes, img_mime = await entity.async_get_browse_image(
                "folder", "tivo:rf.100", "tivo:cl.100"
            )
        assert img_bytes == b"\xff\xd8fakejpeg"
        assert img_mime == "image/jpeg"
        mock_mind_client.async_get_collection_image.assert_awaited_once_with("tivo:cl.100")
        mock_fetch.assert_awaited_once_with(
            "https://i.tivo.com/images-production/collection/100/banner_360x270.jpg"
        )
        assert await entity.async_get_browse_image("folder", "tivo:rf.0", None) == (None, None)

        with pytest.raises(BrowseError) as err:
            await entity.async_browse_media("other", "unknown_node")
        assert str(err.value) == "Unknown TiVo Media Browser item unknown_node"


async def test_media_player_browse_and_play_error_paths(
    hass: HomeAssistant, setup_integration_with_mak
) -> None:
    """Mind failures while browsing or playing surface as BrowseError / HomeAssistantError."""
    _entry, _client, mind = setup_integration_with_mak
    entity: TivoMediaPlayerEntity = hass.data["entity_components"][MP_DOMAIN].get_entity(
        ENTITY_ID
    )

    # The box refuses the guide grid: fall back to the digital channel list,
    # sorting odd numbers last.
    mind.async_get_grid_now = AsyncMock(
        side_effect=TivoMindCommandError("unsupported", "grid refused")
    )
    mind.async_get_channels = AsyncMock(
        return_value=[
            MindChannel("odd", "odd", "WODD"),
            MindChannel("7.1", "7-1", "KTBCDT"),
            MindChannel("3", "3", "KANALOG", is_digital=False),
        ]
    )
    live = await entity.async_browse_media("live", "live")
    assert [c.media_content_id for c in live.children] == ["7.1", "odd"]

    # A connection error doesn't fall back: the channel list would only time out too.
    mind.async_get_grid_now = AsyncMock(side_effect=TivoMindConnectionError("grid timeout"))
    mind.async_get_channels.reset_mock()
    with pytest.raises(BrowseError) as err:
        await entity.async_browse_media("live", "live")
    assert str(err.value) == "Could not load the TiVo Live TV guide: grid timeout"
    mind.async_get_channels.assert_not_called()
    mind.async_get_grid_now = AsyncMock(
        side_effect=TivoMindCommandError("unsupported", "grid refused")
    )

    # Both lookups fail.
    mind.async_get_channels = AsyncMock(side_effect=TivoMindConnectionError("channels"))
    with pytest.raises(BrowseError) as err:
        await entity.async_browse_media("live", "live")
    assert str(err.value) == "Could not load the TiVo Live TV guide: channels"

    mind.async_get_folder_items = AsyncMock(side_effect=TivoMindConnectionError("folders"))
    with pytest.raises(BrowseError) as err:
        await entity.async_browse_media("my_shows", "my_shows")
    assert str(err.value) == "Could not load TiVo My Shows: folders"

    # A show with no artwork, and browsing while Mind is down.
    mind.async_get_collection_image = AsyncMock(return_value=None)
    assert await entity.async_get_browse_image("folder", "tivo:rf.1", "tivo:cl.1") == (
        None,
        None,
    )
    mind.connected = False
    with pytest.raises(BrowseError) as err:
        await entity.async_browse_media()
    assert str(err.value) == "TiVo Mind WebSocket (port 1502) is not configured or unavailable"
    mind.connected = True

    # Starting a recording fails on the box.
    mind.async_play_recording = AsyncMock(side_effect=TivoMindConnectionError("nav"))
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            MP_DOMAIN,
            SERVICE_PLAY_MEDIA,
            {
                ATTR_ENTITY_ID: ENTITY_ID,
                ATTR_MEDIA_CONTENT_TYPE: "recording",
                ATTR_MEDIA_CONTENT_ID: "tivo:rc.1",
            },
            blocking=True,
        )
    assert err.value.translation_key == "command_failed"
