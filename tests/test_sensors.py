"""Tests for TiVo channel sensor and recording binary sensor."""

from __future__ import annotations

from unittest.mock import patch

from homeassistant.const import (
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    EntityCategory,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.tivo.client import TivoState
from custom_components.tivo.const import CONF_FAVORITES, DOMAIN
from custom_components.tivo.mind_client import MindRecording, MindState
from custom_components.tivo.sensor import (
    TivoActiveRecordingsSensor,
    TivoScheduledRecordingsSensor,
)

from .conftest import MOCK_ENTRY_DATA, MOCK_NAME, MOCK_TSN

CHANNEL_ENTITY_ID = "sensor.hypnotoad_channel"
RECORDING_ENTITY_ID = "binary_sensor.hypnotoad_recording"
DISK_ENTITY_ID = "sensor.hypnotoad_disk_usage"
ACTIVE_REC_ENTITY_ID = "sensor.hypnotoad_active_recordings"
SCHED_REC_ENTITY_ID = "sensor.hypnotoad_scheduled_recordings"


async def test_channel_sensor_and_recording_binary_sensor(
    hass: HomeAssistant, mock_tivo_client
) -> None:
    """Channel sensor and recording binary sensor track CH_STATUS pushes and favorite logos."""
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
        assert ent_reg.async_get(CHANNEL_ENTITY_ID).unique_id == f"{MOCK_TSN}_channel"
        assert ent_reg.async_get(RECORDING_ENTITY_ID).unique_id == f"{MOCK_TSN}_recording"

        # Initial Live TV CH_STATUS 0007 0001 LOCAL -> matches ABC 7 with logo.
        ch_state = hass.states.get(CHANNEL_ENTITY_ID)
        assert ch_state is not None
        assert ch_state.state == "7.1"
        assert ch_state.attributes["reason"] == "LOCAL"
        assert ch_state.attributes["channel_name"] == "ABC 7"
        assert ch_state.attributes["entity_picture"] == "https://example.com/abc7.png"
        assert "icon" not in ch_state.attributes

        rec_state = hass.states.get(RECORDING_ENTITY_ID)
        assert rec_state is not None
        assert rec_state.state == STATE_OFF

        # Channel changes to a favorite without a logo, and starts recording.
        mock_tivo_client._callback(
            TivoState(
                connected=True,
                channel="9.1",
                reason="RECORDING",
                recording=True,
                last_raw_status="CH_STATUS 0009 0001 RECORDING",
            )
        )
        await hass.async_block_till_done()

        ch_state = hass.states.get(CHANNEL_ENTITY_ID)
        assert ch_state.state == "9.1"
        assert ch_state.attributes["reason"] == "RECORDING"
        assert ch_state.attributes["channel_name"] == "WGN"
        assert "entity_picture" not in ch_state.attributes
        assert "icon" not in ch_state.attributes
        assert hass.states.get(RECORDING_ENTITY_ID).state == STATE_ON

        # Channel changes to a non-favorite channel.
        mock_tivo_client._callback(
            TivoState(
                connected=True,
                channel="11.1",
                reason="REMOTE",
                recording=False,
                last_raw_status="CH_STATUS 0011 0001 REMOTE",
            )
        )
        await hass.async_block_till_done()

        ch_state = hass.states.get(CHANNEL_ENTITY_ID)
        assert ch_state.state == "11.1"
        assert "channel_name" not in ch_state.attributes
        assert hass.states.get(RECORDING_ENTITY_ID).state == STATE_OFF

        # Disconnect -> both entities become unavailable.
        mock_tivo_client._callback(TivoState(connected=False, channel="11.1", reason="REMOTE"))
        await hass.async_block_till_done()
        assert hass.states.get(CHANNEL_ENTITY_ID).state == STATE_UNAVAILABLE
        assert hass.states.get(RECORDING_ENTITY_ID).state == STATE_UNAVAILABLE


async def test_sensors_unknown_before_first_ch_status(
    hass: HomeAssistant, config_entry, mock_tivo_client
) -> None:
    """When connected outside Live TV (no CH_STATUS yet), both sensors report unknown."""
    mock_tivo_client.state = TivoState(connected=True)

    with patch("custom_components.tivo.TivoClient", return_value=mock_tivo_client):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

        ch_state = hass.states.get(CHANNEL_ENTITY_ID)
        assert ch_state is not None
        assert ch_state.state == STATE_UNKNOWN
        assert "reason" not in ch_state.attributes
        assert "icon" not in ch_state.attributes

        rec_state = hass.states.get(RECORDING_ENTITY_ID)
        assert rec_state is not None
        assert rec_state.state == STATE_UNKNOWN
        # Without MAK, Mind-only DVR sensors are not created.
        assert hass.states.get(DISK_ENTITY_ID) is None
        assert hass.states.get(ACTIVE_REC_ENTITY_ID) is None
        assert hass.states.get(SCHED_REC_ENTITY_ID) is None


async def test_mind_dvr_sensors_and_enriched_recording_sensor(
    hass: HomeAssistant, setup_integration_with_mak
) -> None:
    """With MAK configured, disk/active/scheduled sensors and enriched channel/recording work."""
    _entry, _client, mind_client = setup_integration_with_mak

    # Channel sensor includes Mind WS program attributes
    ch_state = hass.states.get(CHANNEL_ENTITY_ID)
    assert ch_state is not None
    assert ch_state.attributes["program_title"] == "Good Day Austin"
    assert ch_state.attributes["call_sign"] == "KTBCDT"
    assert ch_state.attributes["playback_type"] == "liveCache"
    assert ch_state.attributes["playback_speed"] == 100

    # Disk usage sensor
    disk_state = hass.states.get(DISK_ENTITY_ID)
    assert disk_state is not None
    assert disk_state.state == "13.9"
    assert disk_state.attributes["unit_of_measurement"] == "%"
    assert disk_state.attributes["used_gb"] == 267.9
    assert disk_state.attributes["total_gb"] == 1922.7
    disk_entry = er.async_get(hass).async_get(DISK_ENTITY_ID)
    assert disk_entry.entity_category is EntityCategory.DIAGNOSTIC

    # Active & scheduled initially 0; binary sensor off
    assert hass.states.get(ACTIVE_REC_ENTITY_ID).state == "0"
    assert hass.states.get(SCHED_REC_ENTITY_ID).state == "0"
    assert hass.states.get(RECORDING_ENTITY_ID).state == STATE_OFF

    # Push background-tuner recording + scheduled To-Do item -> binary_sensor turns ON!
    mind_client._callback(
        MindState(
            connected=True,
            disk_used_kb=500000000,
            disk_size_kb=2000000000,
            in_progress=(
                MindRecording(
                    recording_id="tivo:rc.1",
                    title="Super Bowl",
                    channel="36.1",
                    call_sign="KXANDT",
                    end_time="2026-12-02 22:00:00",
                ),
            ),
            scheduled=(
                MindRecording(
                    recording_id="tivo:rc.2",
                    title="Evening News",
                    channel="7.1",
                    start_time="2026-12-02 23:00:00",
                ),
            ),
        )
    )
    await hass.async_block_till_done()

    assert hass.states.get(DISK_ENTITY_ID).state == "25.0"
    active = hass.states.get(ACTIVE_REC_ENTITY_ID)
    assert active.state == "1"
    assert active.attributes["recordings"][0]["title"] == "Super Bowl"
    assert hass.states.get(RECORDING_ENTITY_ID).state == STATE_ON
    assert hass.states.get(RECORDING_ENTITY_ID).attributes["active_recordings"] == [
        "Super Bowl"
    ]

    sched = hass.states.get(SCHED_REC_ENTITY_ID)
    assert sched.state == "1"
    assert sched.attributes["next_title"] == "Evening News"
    assert sched.attributes["next_channel"] == "7.1"
    assert "recordings" in TivoActiveRecordingsSensor._unrecorded_attributes
    assert "upcoming" in TivoScheduledRecordingsSensor._unrecorded_attributes

    # Mind WS disconnect -> Mind DVR sensors go unavailable while port-31339 channel stays up
    mind_client._callback(MindState(connected=False))
    await hass.async_block_till_done()
    assert hass.states.get(DISK_ENTITY_ID).state == STATE_UNAVAILABLE
    assert hass.states.get(ACTIVE_REC_ENTITY_ID).state == STATE_UNAVAILABLE
    assert hass.states.get(CHANNEL_ENTITY_ID).state == "7.1"


async def test_recording_binary_sensor_prefers_mind_over_latched_ch_status(
    hass: HomeAssistant, setup_integration_with_mak
) -> None:
    """When Mind WS is connected with no active recordings, ignore latched CH_STATUS RECORDING."""
    _entry, client, mind_client = setup_integration_with_mak

    client._callback(
        TivoState(
            connected=True,
            channel="7.1",
            reason="RECORDING",
            recording=True,
            last_raw_status="CH_STATUS 0007 0001 RECORDING",
        )
    )
    mind_client._callback(MindState(connected=True, in_progress=()))
    await hass.async_block_till_done()

    rec_state = hass.states.get(RECORDING_ENTITY_ID)
    assert rec_state is not None
    assert rec_state.state == STATE_OFF

    # If Mind WS drops, fall back to port-31339 state.
    mind_client._callback(MindState(connected=False))
    await hass.async_block_till_done()
    assert hass.states.get(RECORDING_ENTITY_ID).state == STATE_ON
