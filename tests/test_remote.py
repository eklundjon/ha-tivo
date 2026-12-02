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
    ATTR_ENTITY_ID,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er

from custom_components.tivo.client import TivoCommandError, TivoConnectionError, TivoState

from .conftest import MOCK_TSN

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

    client._callback(TivoState(connected=False, channel="7.1", reason="LOCAL"))
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE

    client._callback(TivoState(connected=True, channel="7.1", reason="LOCAL"))
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY_ID).state == STATE_ON


async def test_remote_turn_on_and_turn_off_are_noops(
    hass: HomeAssistant, setup_integration
) -> None:
    """turn_on and turn_off do not send STANDBY or any other command."""
    _entry, client = setup_integration

    await hass.services.async_call(
        REMOTE_DOMAIN,
        SERVICE_TURN_ON,
        {ATTR_ENTITY_ID: ENTITY_ID},
        blocking=True,
    )
    await hass.services.async_call(
        REMOTE_DOMAIN,
        SERVICE_TURN_OFF,
        {ATTR_ENTITY_ID: ENTITY_ID},
        blocking=True,
    )

    client.send_ircode.assert_not_awaited()
    client.send_command.assert_not_awaited()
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
    assert str(err.value) == "Invalid TiVo command 'BOGUS': INVALID_KEY"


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
    assert str(err.value) == "TiVo command 'PLAY' failed: Not connected"
