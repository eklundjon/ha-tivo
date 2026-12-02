"""Remote entity platform for TiVo DVRs."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from typing import Any

from homeassistant.components.remote import (
    ATTR_DELAY_SECS,
    ATTR_NUM_REPEATS,
    DEFAULT_DELAY_SECS,
    DEFAULT_NUM_REPEATS,
    RemoteEntity,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TivoConfigEntry
from .client import TivoCommandError, TivoConnectionError
from .const import DOMAIN
from .coordinator import TivoCoordinator
from .entity import TivoEntity, device_identifier

PARALLEL_UPDATES = 1

_VALIDATION_ERROR_CODES = frozenset(
    {
        "INVALID_COMMAND",
        "INVALID_KEY",
        "INVALID_TELEPORT",
        "MISSING_TELEPORT_NAME",
        "MISSING_CHANNEL",
        "MALFORMED_CHANNEL",
        "INVALID_CHANNEL",
    }
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TivoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the TiVo remote entity from a config entry."""
    async_add_entities([TivoRemoteEntity(entry.runtime_data.coordinator, entry)])


class TivoRemoteEntity(TivoEntity, RemoteEntity):
    """TiVo DVR remote control over port 31339."""

    _attr_name = None

    def __init__(self, coordinator: TivoCoordinator, entry: TivoConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{device_identifier(entry)}_remote"

    @property
    def is_on(self) -> bool | None:
        """TiVo DVRs stay powered on; report on while connected."""
        return True if self.available else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """No-op: TiVo has no discrete power-on over port 31339."""

    async def async_turn_off(self, **kwargs: Any) -> None:
        """No-op: avoid toggling STANDBY accidentally from dashboards or groups."""

    async def async_send_command(self, command: Iterable[str], **kwargs: Any) -> None:
        """Send one or more TiVo remote commands.

        Accepts either explicit protocol lines ('IRCODE PLAY', 'KEYBOARD A',
        'TELEPORT GUIDE', 'SETCH 7.1', 'FORCECH 7.1') or bare IRCODE names
        ('PLAY', 'UP', 'CHANNELUP', 'SELECT').
        """
        commands = list(command)
        num_repeats = int(kwargs.get(ATTR_NUM_REPEATS, DEFAULT_NUM_REPEATS))
        delay_secs = float(kwargs.get(ATTR_DELAY_SECS, DEFAULT_DELAY_SECS))
        client = self.coordinator.client

        sequence = [cmd for _ in range(num_repeats) for cmd in commands]
        for idx, raw_cmd in enumerate(sequence):
            cleaned = raw_cmd.strip()
            try:
                if not cleaned:
                    raise TivoCommandError("INVALID_COMMAND", "Command cannot be empty")
                if " " in cleaned:
                    await client.send_command(cleaned)
                else:
                    await client.send_ircode(cleaned)
            except TivoCommandError as err:
                if err.code in _VALIDATION_ERROR_CODES:
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="invalid_command",
                        translation_placeholders={
                            "command": raw_cmd,
                            "detail": err.detail,
                        },
                    ) from err
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="command_failed",
                    translation_placeholders={
                        "command": raw_cmd,
                        "error": err.detail,
                    },
                ) from err
            except TivoConnectionError as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="command_failed",
                    translation_placeholders={
                        "command": raw_cmd,
                        "error": str(err),
                    },
                ) from err

            if delay_secs > 0 and idx < len(sequence) - 1:
                await asyncio.sleep(delay_secs)
