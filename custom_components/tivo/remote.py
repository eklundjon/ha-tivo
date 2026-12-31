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
from homeassistant.const import STATE_OFF
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from . import TivoConfigEntry
from .client import TivoCommandError, TivoConnectionError
from .const import DOMAIN
from .coordinator import TivoCoordinator, TivoMindCoordinator
from .entity import TivoEntity, device_identifier
from .mind_client import MindState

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

# Bench-verified IRCODEs that wake a TiVo Premiere from standby.
# Most other keys (CLEAR, navigation, transport, TELEPORT TIVO) are ignored in standby.
_WAKE_IRCODES = frozenset({"TIVO", "LIVETV"})

# Mind WS playbackType values that only occur while the DVR is awake.
# ("loopset" occurs in both standby and submenus like Settings/To-Do.)
_AWAKE_MIND_PLAYBACK_TYPES = frozenset({"idle", "liveCache", "recording"})

# After IRCODE TIVO, the box needs ~1 s on TiVo Central before IRCODE STANDBY takes;
# sent sooner, STANDBY is often lost (bench sweep in docs/LOCAL_APIS.md).
# Without a MAK, wait a fixed 2 s, leaving room for a busy box.
_TURN_OFF_SETTLE_DELAY = 2.0
# With a MAK, wait for Mind's "idle" (TiVo Central) instead, which arrived 1.3-1.5 s
# after TIVO on the bench, up to this long.
_TURN_OFF_IDLE_TIMEOUT = 3.0
# In standby, Mind goes from "idle" to "loopset", 2.3-2.6 s after STANDBY on the bench.
# STANDBY is a toggle, so resending before a slow "loopset" shows up would wake the box:
# keep this well above the bench numbers.
_TURN_OFF_CONFIRM_TIMEOUT = 5.0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TivoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the TiVo remote entity from a config entry."""
    async_add_entities(
        [
            TivoRemoteEntity(
                entry.runtime_data.coordinator,
                entry,
                entry.runtime_data.mind_coordinator,
            )
        ]
    )


class TivoRemoteEntity(TivoEntity, RestoreEntity, RemoteEntity):
    """TiVo DVR remote control over port 31339 with assumed discrete power."""

    _attr_name = None
    _attr_assumed_state = True
    _turn_off_settle_delay: float = _TURN_OFF_SETTLE_DELAY
    _turn_off_idle_timeout: float = _TURN_OFF_IDLE_TIMEOUT
    _turn_off_confirm_timeout: float = _TURN_OFF_CONFIRM_TIMEOUT

    def __init__(
        self,
        coordinator: TivoCoordinator,
        entry: TivoConfigEntry,
        mind_coordinator: TivoMindCoordinator | None = None,
    ) -> None:
        super().__init__(coordinator, entry)
        self._mind_coordinator = mind_coordinator
        self._attr_unique_id = f"{device_identifier(entry)}_remote"
        self._assumed_on: bool = True
        self._last_status_seq: int = coordinator.data.status_seq
        self._last_mind_playback_type: str | None = None
        # Set while turn_off runs: its IRCODE TIVO wakes a sleeping box first, and
        # the resulting wake signals shouldn't flip the state on a second before
        # STANDBY turns it off again.
        self._powering_off = False

    def _active_mind_state(self) -> MindState | None:
        if self._mind_coordinator is None:
            return None
        state = self._mind_coordinator.data
        return state if state.connected else None

    async def async_added_to_hass(self) -> None:
        """Restore assumed power state across HA restarts and observe wake signals."""
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is not None and last_state.state == STATE_OFF:
            self._assumed_on = False

        # Live connect-time evidence overrides a restored off state: port 31339 only
        # pushes CH_STATUS on connect when awake on Live TV, and port 1502 only
        # reports idle/liveCache/recording when awake.
        data = self.coordinator.data
        if data.connected and data.channel is not None and data.reason != "RECORDING":
            self._assumed_on = True
        self._last_status_seq = data.status_seq

        if self._mind_coordinator is not None:
            mind = self._mind_coordinator.data
            if mind.connected:
                self._last_mind_playback_type = mind.playback_type
                if mind.playback_type in _AWAKE_MIND_PLAYBACK_TYPES:
                    self._assumed_on = True
            self.async_on_remove(
                self._mind_coordinator.async_add_listener(self._handle_mind_update)
            )

    @callback
    def _handle_coordinator_update(self) -> None:
        """Flip assumed state on when a fresh non-recording CH_STATUS arrives."""
        data = self.coordinator.data
        if data.status_seq != self._last_status_seq:
            self._last_status_seq = data.status_seq
            if (
                data.connected
                and data.channel is not None
                and data.reason != "RECORDING"
                and not self._powering_off
            ):
                self._assumed_on = True
        super()._handle_coordinator_update()

    @callback
    def _handle_mind_update(self) -> None:
        """Observe Mind WS wake transitions and satisfy turn_off Central waiters."""
        assert self._mind_coordinator is not None
        mind = self._mind_coordinator.data
        if not mind.connected:
            self._last_mind_playback_type = None
            return

        playback_type = mind.playback_type
        prev = self._last_mind_playback_type
        if playback_type != prev:
            self._last_mind_playback_type = playback_type
            if playback_type in _AWAKE_MIND_PLAYBACK_TYPES and not self._powering_off:
                self._assumed_on = True
                self.async_write_ha_state()

    @property
    def is_on(self) -> bool | None:
        """Return assumed power state while connected, or None if unavailable."""
        return self._assumed_on if self.available else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Wake the TiVo via IRCODE TIVO, skipping if Mind WS already confirms awake."""
        mind = self._active_mind_state()
        if (
            mind is not None
            and self._assumed_on
            and mind.playback_type in _AWAKE_MIND_PLAYBACK_TYPES
        ):
            return

        try:
            await self.coordinator.client.send_ircode("TIVO")
        except (TivoCommandError, TivoConnectionError) as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={
                    "command": "IRCODE TIVO",
                    "error": str(err),
                },
            ) from err

        self._assumed_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Put the TiVo into standby cleanly via TiVo Central -> IRCODE STANDBY.

        IRCODE STANDBY is a toggle, so we first land on TiVo Central via IRCODE TIVO
        (which wakes a sleeping box to Central and returns an awake box to Central)
        before sending STANDBY. Never uses uiNavigate standby, which wedges network
        wake if sent while already in standby.
        """
        mind = self._active_mind_state()
        if (
            mind is not None
            and not self._assumed_on
            and mind.playback_type not in _AWAKE_MIND_PLAYBACK_TYPES
        ):
            return

        self._powering_off = True
        try:
            await self._async_power_off(mind)
        finally:
            self._powering_off = False

    async def _async_power_off(self, mind: MindState | None) -> None:
        """Land on TiVo Central if needed, then send IRCODE STANDBY.

        The box sometimes drops a STANDBY press. When Mind reports TiVo Central
        ("idle") beforehand, wait for it to leave and resend once if it doesn't.
        From any other screen, or without a MAK, assume the press worked.
        """
        client = self.coordinator.client
        need_central = mind is None or mind.playback_type != "idle"

        if need_central:
            try:
                await client.send_ircode("TIVO")
            except (TivoCommandError, TivoConnectionError) as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="command_failed",
                    translation_placeholders={
                        "command": "IRCODE TIVO",
                        "error": str(err),
                    },
                ) from err

            if mind is not None and self._mind_coordinator is not None:
                await self._mind_coordinator.async_wait_for_playback_type(
                    "idle", max_wait=self._turn_off_idle_timeout
                )
            elif self._turn_off_settle_delay > 0:
                await asyncio.sleep(self._turn_off_settle_delay)

        can_confirm = self._mind_reports_central()
        for _attempt in range(2):
            try:
                await client.send_ircode("STANDBY")
            except (TivoCommandError, TivoConnectionError) as err:
                # IRCODE TIVO went through, so the box is awake on TiVo Central.
                if need_central and not self._assumed_on:
                    self._assumed_on = True
                    self.async_write_ha_state()
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="command_failed",
                    translation_placeholders={
                        "command": "IRCODE STANDBY",
                        "error": str(err),
                    },
                ) from err

            if not can_confirm or self._mind_coordinator is None:
                break
            await self._mind_coordinator.async_wait_for_playback_type(
                "loopset", max_wait=self._turn_off_confirm_timeout
            )
            # Resend only while the box still says TiVo Central. If the connection
            # dropped or someone changed the screen, another toggle could wake it.
            if not self._mind_reports_central():
                break
        else:
            self._assumed_on = True
            self.async_write_ha_state()
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="standby_ignored"
            )

        self._last_status_seq = self.coordinator.data.status_seq
        active_mind = self._active_mind_state()
        if active_mind is not None:
            self._last_mind_playback_type = active_mind.playback_type
        # Someone may have gone to Live TV or a recording while we waited.
        self._assumed_on = (
            can_confirm
            and active_mind is not None
            and active_mind.playback_type in _AWAKE_MIND_PLAYBACK_TYPES
        )
        self.async_write_ha_state()

    def _mind_reports_central(self) -> bool:
        """Return True if Mind is connected and reports TiVo Central."""
        mind = self._active_mind_state()
        return mind is not None and mind.playback_type == "idle"

    def _track_command_power_effect(self, cleaned: str) -> None:
        """Update assumed power state only for commands known to wake or toggle standby."""
        changed = False
        if " " not in cleaned:
            code = cleaned.upper()
            if code in _WAKE_IRCODES:
                if not self._assumed_on:
                    self._assumed_on = True
                    changed = True
            elif code == "STANDBY":
                self._assumed_on = not self._assumed_on
                changed = True
        else:
            verb, arg = cleaned.split(None, 1)
            verb_u = verb.upper()
            arg_u = arg.strip().upper()
            if verb_u == "IRCODE":
                if arg_u in _WAKE_IRCODES:
                    if not self._assumed_on:
                        self._assumed_on = True
                        changed = True
                elif arg_u == "STANDBY":
                    self._assumed_on = not self._assumed_on
                    changed = True
            elif verb_u in ("SETCH", "FORCECH") and not self._assumed_on:
                self._assumed_on = True
                changed = True

        if changed:
            self._last_status_seq = self.coordinator.data.status_seq
            active_mind = self._active_mind_state()
            if active_mind is not None:
                self._last_mind_playback_type = active_mind.playback_type
            self.async_write_ha_state()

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

            self._track_command_power_effect(cleaned)

            if delay_secs > 0 and idx < len(sequence) - 1:
                await asyncio.sleep(delay_secs)
