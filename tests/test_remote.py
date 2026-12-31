"""Tests for the TiVo remote entity."""

from __future__ import annotations

from unittest.mock import AsyncMock, call, patch

import pytest
from homeassistant.components.remote import (
    ATTR_COMMAND,
    ATTR_DELAY_SECS,
    ATTR_NUM_REPEATS,
    SERVICE_SEND_COMMAND,
)
from homeassistant.components.remote import (
    DOMAIN as REMOTE_DOMAIN,
)
from homeassistant.const import (
    ATTR_ASSUMED_STATE,
    ATTR_ENTITY_ID,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er

from custom_components.tivo.client import TivoCommandError, TivoConnectionError, TivoState
from custom_components.tivo.mind_client import MindState
from custom_components.tivo.remote import TivoRemoteEntity

from .conftest import MOCK_TSN
from .ha_compat import mock_restore_cache

ENTITY_ID = "remote.hypnotoad"


async def test_remote_entity_state_and_availability(
    hass: HomeAssistant, setup_integration
) -> None:
    """Remote entity registers under the device name and tracks client availability."""
    entry, client = setup_integration

    registry = er.async_get(hass)
    reg_entry = registry.async_get(ENTITY_ID)
    assert reg_entry is not None
    assert reg_entry.unique_id == f"{MOCK_TSN}_remote"
    assert reg_entry.config_entry_id == entry.entry_id

    state = hass.states.get(ENTITY_ID)
    assert state is not None
    assert state.state == STATE_ON
    assert state.attributes[ATTR_ASSUMED_STATE] is True

    client._callback(TivoState(connected=False, channel="7.1", reason="LOCAL"))
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE

    client._callback(TivoState(connected=True, channel="7.1", reason="LOCAL"))
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY_ID).state == STATE_ON


async def test_remote_turn_off_and_on_port_31339_only(
    hass: HomeAssistant, setup_integration
) -> None:
    """Without a MAK, turn_off sends TIVO -> settle -> STANDBY and turn_on sends TIVO."""
    _entry, client = setup_integration

    with patch("custom_components.tivo.remote.asyncio.sleep", new=AsyncMock()) as mock_sleep:
        await hass.services.async_call(
            REMOTE_DOMAIN,
            SERVICE_TURN_OFF,
            {ATTR_ENTITY_ID: ENTITY_ID},
            blocking=True,
        )

    assert client.send_ircode.await_args_list == [call("TIVO"), call("STANDBY")]
    mock_sleep.assert_awaited_once_with(TivoRemoteEntity._turn_off_settle_delay)
    # The bench floor is ~1 s; anything near it loses STANDBY (docs/LOCAL_APIS.md).
    assert TivoRemoteEntity._turn_off_settle_delay >= 1.5
    assert hass.states.get(ENTITY_ID).state == STATE_OFF

    # Non-wake keys do not flip assumed state back on; wake-capable keys and STANDBY do.
    client.send_ircode.reset_mock()
    await hass.services.async_call(
        REMOTE_DOMAIN,
        SERVICE_SEND_COMMAND,
        {
            ATTR_ENTITY_ID: ENTITY_ID,
            ATTR_COMMAND: ["CLEAR", "PLAY", "TELEPORT TIVO"],
            ATTR_DELAY_SECS: 0,
        },
        blocking=True,
    )
    assert hass.states.get(ENTITY_ID).state == STATE_OFF

    # Fresh RECORDING CH_STATUS does not wake; fresh LOCAL CH_STATUS does.
    client._callback(
        TivoState(connected=True, channel="7.1", reason="RECORDING", recording=True, status_seq=2)
    )
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY_ID).state == STATE_OFF

    client._callback(
        TivoState(connected=True, channel="7.1", reason="LOCAL", recording=False, status_seq=3)
    )
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY_ID).state == STATE_ON

    # Explicit STANDBY via send_command toggles assumed state; LIVETV wakes it.
    await hass.services.async_call(
        REMOTE_DOMAIN,
        SERVICE_SEND_COMMAND,
        {ATTR_ENTITY_ID: ENTITY_ID, ATTR_COMMAND: ["IRCODE STANDBY"]},
        blocking=True,
    )
    assert hass.states.get(ENTITY_ID).state == STATE_OFF

    await hass.services.async_call(
        REMOTE_DOMAIN,
        SERVICE_SEND_COMMAND,
        {ATTR_ENTITY_ID: ENTITY_ID, ATTR_COMMAND: ["LIVETV"]},
        blocking=True,
    )
    assert hass.states.get(ENTITY_ID).state == STATE_ON

    # turn_on sends IRCODE TIVO when no MAK is present.
    client.send_ircode.reset_mock()
    await hass.services.async_call(
        REMOTE_DOMAIN,
        SERVICE_TURN_ON,
        {ATTR_ENTITY_ID: ENTITY_ID},
        blocking=True,
    )
    client.send_ircode.assert_awaited_once_with("TIVO")
    assert hass.states.get(ENTITY_ID).state == STATE_ON



async def test_remote_turn_off_from_standby_ignores_its_own_wake(
    hass: HomeAssistant, setup_integration
) -> None:
    """turn_off's IRCODE TIVO wake doesn't flip the state on before STANDBY."""
    _entry, client = setup_integration
    with patch("custom_components.tivo.remote.asyncio.sleep", new=AsyncMock()):
        await hass.services.async_call(
            REMOTE_DOMAIN, SERVICE_TURN_OFF, {ATTR_ENTITY_ID: ENTITY_ID}, blocking=True
        )
    assert hass.states.get(ENTITY_ID).state == STATE_OFF

    states: list[str] = []
    hass.bus.async_listen(
        "state_changed",
        lambda event: states.append(event.data["new_state"].state)
        if event.data["entity_id"] == ENTITY_ID
        else None,
    )

    # The box reports a tune while waking from turn_off's IRCODE TIVO.
    async def _settle(_delay: float) -> None:
        client._callback(
            TivoState(connected=True, channel="7.1", reason="LOCAL", status_seq=5)
        )

    client.send_ircode.reset_mock()
    with patch("custom_components.tivo.remote.asyncio.sleep", new=AsyncMock(side_effect=_settle)):
        await hass.services.async_call(
            REMOTE_DOMAIN, SERVICE_TURN_OFF, {ATTR_ENTITY_ID: ENTITY_ID}, blocking=True
        )
    await hass.async_block_till_done()
    assert client.send_ircode.await_args_list == [call("TIVO"), call("STANDBY")]
    assert STATE_ON not in states
    assert hass.states.get(ENTITY_ID).state == STATE_OFF

    # If STANDBY then fails, the box was left awake on TiVo Central.
    async def _fail_standby(code: str) -> None:
        if code == "STANDBY":
            raise TivoConnectionError("socket closed")

    client.send_ircode = AsyncMock(side_effect=_fail_standby)
    with (
        patch("custom_components.tivo.remote.asyncio.sleep", new=AsyncMock()),
        pytest.raises(HomeAssistantError),
    ):
        await hass.services.async_call(
            REMOTE_DOMAIN, SERVICE_TURN_OFF, {ATTR_ENTITY_ID: ENTITY_ID}, blocking=True
        )
    assert hass.states.get(ENTITY_ID).state == STATE_ON

async def test_remote_power_with_mind_ws_coordination(
    hass: HomeAssistant, setup_integration_with_mak
) -> None:
    """With Mind WS, turn_off waits on idle, skips when asleep, and wakes on transitions."""
    entry, client, mind_client = setup_integration_with_mak
    mind_coordinator = entry.runtime_data.mind_coordinator

    # Already awake on liveCache -> turn_on is a no-op (avoids jumping away from Live TV).
    await hass.services.async_call(
        REMOTE_DOMAIN,
        SERVICE_TURN_ON,
        {ATTR_ENTITY_ID: ENTITY_ID},
        blocking=True,
    )
    client.send_ircode.assert_not_awaited()

    # turn_off from liveCache sends TIVO, waits for Mind 'idle' event, then sends STANDBY.
    # The box reports 'loopset' once it's in standby.
    async def _send_ircode(code: str) -> None:
        playback = "idle" if code == "TIVO" else "loopset"
        mind_client._callback(MindState(connected=True, playback_type=playback))

    client.send_ircode = AsyncMock(side_effect=_send_ircode)
    with patch.object(
        mind_coordinator,
        "async_wait_for_playback_type",
        wraps=mind_coordinator.async_wait_for_playback_type,
    ) as wait_spy:
        await hass.services.async_call(
            REMOTE_DOMAIN,
            SERVICE_TURN_OFF,
            {ATTR_ENTITY_ID: ENTITY_ID},
            blocking=True,
        )
    assert wait_spy.await_args_list == [
        call("idle", max_wait=TivoRemoteEntity._turn_off_idle_timeout),
        call("loopset", max_wait=TivoRemoteEntity._turn_off_confirm_timeout),
    ]
    # Slowest confirmation on the bench was 2.62 s; resending sooner wakes the box.
    assert TivoRemoteEntity._turn_off_confirm_timeout >= 4
    assert client.send_ircode.await_args_list == [call("TIVO"), call("STANDBY")]
    assert hass.states.get(ENTITY_ID).state == STATE_OFF

    # Unrelated Mind update in standby stays off, and a second turn_off skips cleanly.
    mind_client._callback(
        MindState(connected=True, playback_type="loopset", disk_used_kb=123)
    )
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY_ID).state == STATE_OFF

    client.send_ircode.reset_mock()
    await hass.services.async_call(
        REMOTE_DOMAIN,
        SERVICE_TURN_OFF,
        {ATTR_ENTITY_ID: ENTITY_ID},
        blocking=True,
    )
    client.send_ircode.assert_not_awaited()

    # Physical-remote wake ('loopset' -> 'idle') flips remote back to on automatically.
    mind_client._callback(MindState(connected=True, playback_type="idle"))
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY_ID).state == STATE_ON

    # When already on TiVo Central ('idle'), turn_off sends STANDBY directly without TIVO.
    client.send_ircode.reset_mock()
    await hass.services.async_call(
        REMOTE_DOMAIN,
        SERVICE_TURN_OFF,
        {ATTR_ENTITY_ID: ENTITY_ID},
        blocking=True,
    )
    client.send_ircode.assert_awaited_once_with("STANDBY")
    assert hass.states.get(ENTITY_ID).state == STATE_OFF


@pytest.mark.parametrize(
    ("replies", "presses", "end_state"),
    [
        # First press lost, the resend works.
        (["idle", "loopset"], 2, STATE_OFF),
        # Someone goes to Live TV meanwhile: a second toggle isn't ours to send.
        (["liveCache"], 1, STATE_ON),
        # Mind drops out: can't tell, so assume the press worked.
        ([None], 1, STATE_OFF),
    ],
)
async def test_remote_turn_off_confirms_standby(
    hass: HomeAssistant,
    setup_integration_with_mak,
    replies: list[str | None],
    presses: int,
    end_state: str,
) -> None:
    """turn_off resends STANDBY only while the box still reports TiVo Central."""
    _entry, client, mind_client = setup_integration_with_mak
    mind_client._callback(MindState(connected=True, playback_type="idle"))
    pending = iter(replies)

    async def _send_ircode(_code: str) -> None:
        reply = next(pending)
        mind_client._callback(
            MindState(connected=reply is not None, playback_type=reply)
        )

    client.send_ircode = AsyncMock(side_effect=_send_ircode)
    with patch.object(TivoRemoteEntity, "_turn_off_confirm_timeout", 0.01):
        await hass.services.async_call(
            REMOTE_DOMAIN,
            SERVICE_TURN_OFF,
            {ATTR_ENTITY_ID: ENTITY_ID},
            blocking=True,
        )
    assert client.send_ircode.await_args_list == [call("STANDBY")] * presses
    assert hass.states.get(ENTITY_ID).state == end_state


async def test_remote_turn_off_reports_ignored_standby(
    hass: HomeAssistant, setup_integration_with_mak
) -> None:
    """Two lost presses raise an error and leave the remote on."""
    _entry, client, mind_client = setup_integration_with_mak
    mind_client._callback(MindState(connected=True, playback_type="idle"))

    with (
        patch.object(TivoRemoteEntity, "_turn_off_confirm_timeout", 0.01),
        pytest.raises(HomeAssistantError, match="stayed on after two standby") as err,
    ):
        await hass.services.async_call(
            REMOTE_DOMAIN,
            SERVICE_TURN_OFF,
            {ATTR_ENTITY_ID: ENTITY_ID},
            blocking=True,
        )
    assert err.value.translation_key == "standby_ignored"
    assert client.send_ircode.await_args_list == [call("STANDBY")] * 2
    assert hass.states.get(ENTITY_ID).state == STATE_ON


async def test_remote_restores_standby_across_restart(
    hass: HomeAssistant, config_entry_with_mak, mock_tivo_client, mock_mind_client
) -> None:
    """Assumed off state survives HA restart in standby and wakes on live signal."""
    mock_restore_cache(hass, [State(ENTITY_ID, STATE_OFF)])
    mock_tivo_client.state = TivoState(connected=True)  # silent on connect in standby
    mock_mind_client.state = MindState(connected=True, playback_type="loopset")

    with (
        patch("custom_components.tivo.TivoClient", return_value=mock_tivo_client),
        patch("custom_components.tivo.TivoMindClient", return_value=mock_mind_client),
    ):
        assert await hass.config_entries.async_setup(config_entry_with_mak.entry_id)
        await hass.async_block_till_done()

        assert hass.states.get(ENTITY_ID).state == STATE_OFF

        # Waking to Live TV overrides restored standby immediately.
        mock_mind_client._callback(MindState(connected=True, playback_type="liveCache"))
        await hass.async_block_till_done()
        assert hass.states.get(ENTITY_ID).state == STATE_ON


async def test_remote_send_bare_and_explicit_commands(
    hass: HomeAssistant, setup_integration
) -> None:
    """Bare tokens route to send_ircode; multi-token lines route to send_command."""
    _entry, client = setup_integration

    await hass.services.async_call(
        REMOTE_DOMAIN,
        SERVICE_SEND_COMMAND,
        {
            ATTR_ENTITY_ID: ENTITY_ID,
            ATTR_COMMAND: ["PLAY", "TELEPORT GUIDE", "SETCH 7.1", "IRCODE DOWN"],
            ATTR_DELAY_SECS: 0,
        },
        blocking=True,
    )

    client.send_ircode.assert_awaited_once_with("PLAY")
    assert client.send_command.await_args_list == [
        call("TELEPORT GUIDE"),
        call("SETCH 7.1"),
        call("IRCODE DOWN"),
    ]


async def test_remote_send_command_repeats_and_delay(
    hass: HomeAssistant, setup_integration
) -> None:
    """num_repeats repeats the command list with delay_secs between sends."""
    _entry, client = setup_integration

    with patch("custom_components.tivo.remote.asyncio.sleep", new=AsyncMock()) as mock_sleep:
        await hass.services.async_call(
            REMOTE_DOMAIN,
            SERVICE_SEND_COMMAND,
            {
                ATTR_ENTITY_ID: ENTITY_ID,
                ATTR_COMMAND: ["UP", "SELECT"],
                ATTR_NUM_REPEATS: 2,
                ATTR_DELAY_SECS: 0.25,
            },
            blocking=True,
        )

    assert client.send_ircode.await_args_list == [
        call("UP"),
        call("SELECT"),
        call("UP"),
        call("SELECT"),
    ]
    # 4 sends -> 3 gaps (no sleep after the final send).
    assert mock_sleep.await_args_list == [call(0.25), call(0.25), call(0.25)]


async def test_remote_send_command_validation_errors(
    hass: HomeAssistant, setup_integration
) -> None:
    """Invalid commands raise translated ServiceValidationError with rendered text."""
    _entry, client = setup_integration

    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            REMOTE_DOMAIN,
            SERVICE_SEND_COMMAND,
            {ATTR_ENTITY_ID: ENTITY_ID, ATTR_COMMAND: ["   "]},
            blocking=True,
        )
    assert err.value.translation_key == "invalid_command"
    assert "Invalid TiVo command" in str(err.value)

    client.send_ircode = AsyncMock(side_effect=TivoCommandError("INVALID_KEY", "INVALID_KEY"))
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            REMOTE_DOMAIN,
            SERVICE_SEND_COMMAND,
            {ATTR_ENTITY_ID: ENTITY_ID, ATTR_COMMAND: ["BOGUS"]},
            blocking=True,
        )
    assert err.value.translation_key == "invalid_command"
    assert str(err.value) == "Invalid TiVo command BOGUS: INVALID_KEY"


async def test_remote_send_command_runtime_and_connection_errors(
    hass: HomeAssistant, setup_integration
) -> None:
    """Runtime protocol rejections and connection errors raise translated HomeAssistantError."""
    _entry, client = setup_integration

    client.send_command = AsyncMock(
        side_effect=TivoCommandError("RECORDING", "CH_FAILED RECORDING Evening News")
    )
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            REMOTE_DOMAIN,
            SERVICE_SEND_COMMAND,
            {ATTR_ENTITY_ID: ENTITY_ID, ATTR_COMMAND: ["SETCH 5.1"]},
            blocking=True,
        )
    assert err.value.translation_key == "command_failed"
    assert "CH_FAILED RECORDING Evening News" in str(err.value)

    client.send_ircode = AsyncMock(side_effect=TivoConnectionError("Not connected"))
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            REMOTE_DOMAIN,
            SERVICE_SEND_COMMAND,
            {ATTR_ENTITY_ID: ENTITY_ID, ATTR_COMMAND: ["PLAY"]},
            blocking=True,
        )
    assert err.value.translation_key == "command_failed"
    assert str(err.value) == "TiVo command PLAY failed: Not connected"


async def test_remote_power_command_errors(
    hass: HomeAssistant, setup_integration
) -> None:
    """A failed IRCODE TIVO in turn_on or turn_off raises a translated error."""
    _entry, client = setup_integration
    client.send_ircode = AsyncMock(side_effect=TivoConnectionError("socket closed"))
    for service in (SERVICE_TURN_ON, SERVICE_TURN_OFF):
        with pytest.raises(HomeAssistantError) as err:
            await hass.services.async_call(
                REMOTE_DOMAIN, service, {ATTR_ENTITY_ID: ENTITY_ID}, blocking=True
            )
        assert err.value.translation_key == "command_failed"
        assert err.value.translation_placeholders["command"] == "IRCODE TIVO"


@pytest.mark.parametrize(
    ("commands", "expected"),
    [
        (["STANDBY"], STATE_OFF),  # bare STANDBY toggles
        (["STANDBY", "STANDBY"], STATE_ON),
        (["STANDBY", "IRCODE TIVO"], STATE_ON),  # explicit wake key
        (["STANDBY", "SETCH 7.1"], STATE_ON),  # a tune wakes the box
        (["STANDBY", "FORCECH 7.1"], STATE_ON),
        (["STANDBY", "IRCODE PLAY"], STATE_OFF),  # other keys don't
        (["STANDBY", "KEYBOARD A"], STATE_OFF),
    ],
)
async def test_remote_send_command_power_tracking(
    hass: HomeAssistant, setup_integration_with_mak, commands: list[str], expected: str
) -> None:
    """Commands known to wake or toggle standby update the assumed power state."""
    await hass.services.async_call(
        REMOTE_DOMAIN,
        SERVICE_SEND_COMMAND,
        {ATTR_ENTITY_ID: ENTITY_ID, ATTR_COMMAND: commands, ATTR_DELAY_SECS: 0},
        blocking=True,
    )
    assert hass.states.get(ENTITY_ID).state == expected
