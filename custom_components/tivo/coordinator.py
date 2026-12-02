"""Push-based DataUpdateCoordinators for TiVo port-31339 and port-1502 state."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .client import TivoClient, TivoState
from .const import DOMAIN
from .mind_client import MindState, TivoMindClient

_LOGGER = logging.getLogger(__name__)


class TivoCoordinator(DataUpdateCoordinator[TivoState]):
    """Coordinator fed by unsolicited CH_STATUS and connection updates from TivoClient."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        client: TivoClient,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN}_{config_entry.entry_id}",
            update_interval=None,
        )
        self.client = client
        self.data = client.state

    @callback
    def handle_state_update(self, state: TivoState) -> None:
        """Push a new TivoState snapshot to subscribed entities."""
        self.async_set_updated_data(state)


class TivoMindCoordinator(DataUpdateCoordinator[MindState]):
    """Coordinator fed by Mind WebSocket (port 1502) push subscriptions."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        client: TivoMindClient,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN}_mind_{config_entry.entry_id}",
            update_interval=None,
        )
        self.client = client
        self.data = client.state

    @callback
    def handle_state_update(self, state: MindState) -> None:
        """Push a new MindState snapshot to subscribed entities."""
        self.async_set_updated_data(state)

    async def async_wait_for_playback_type(
        self, target: str, max_wait: float = 3.0
    ) -> bool:
        """Wait until Mind WS reports `playback_type == target`, or return False on timeout."""
        if self.data.connected and self.data.playback_type == target:
            return True

        ready = asyncio.Event()

        @callback
        def _check() -> None:
            if self.data.connected and self.data.playback_type == target:
                ready.set()

        unsub = self.async_add_listener(_check)
        try:
            _check()
            if ready.is_set():
                return True
            with suppress(TimeoutError):
                await asyncio.wait_for(ready.wait(), timeout=max_wait)
            return ready.is_set()
        finally:
            unsub()
