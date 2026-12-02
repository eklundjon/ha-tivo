"""The TiVo integration."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr

from .client import TivoBusyError, TivoClient, TivoConnectionError
from .const import CONF_MODEL, CONF_SW_VERSION, CONF_TSN, DEFAULT_PORT, DOMAIN, PLATFORMS
from .coordinator import TivoCoordinator
from .entity import device_identifier


@dataclass
class TivoRuntimeData:
    """Runtime data attached to a TiVo config entry."""

    client: TivoClient
    coordinator: TivoCoordinator


type TivoConfigEntry = ConfigEntry[TivoRuntimeData]


async def async_setup_entry(hass: HomeAssistant, entry: TivoConfigEntry) -> bool:
    """Set up TiVo from a config entry."""
    host: str = entry.data[CONF_HOST]
    port: int = entry.data.get(CONF_PORT, DEFAULT_PORT)

    client = TivoClient(host, port)
    try:
        await client.start()
    except TivoBusyError as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="device_busy",
            translation_placeholders={"host": host, "port": str(port)},
        ) from err
    except TivoConnectionError as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="cannot_connect",
            translation_placeholders={"host": host, "port": str(port)},
        ) from err

    coordinator = TivoCoordinator(hass, entry, client)
    client.set_state_callback(coordinator.handle_state_update)

    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, device_identifier(entry))},
        manufacturer="TiVo",
        name=entry.title,
        model=entry.data.get(CONF_MODEL),
        sw_version=entry.data.get(CONF_SW_VERSION),
        serial_number=entry.data.get(CONF_TSN),
    )

    async def _async_stop(_event: Event) -> None:
        await client.stop()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_stop)
    )
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))

    entry.runtime_data = TivoRuntimeData(client=client, coordinator=coordinator)

    if PLATFORMS:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def _async_reload_entry(hass: HomeAssistant, entry: TivoConfigEntry) -> None:
    """Reload the config entry when options (favorites) change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: TivoConfigEntry) -> bool:
    """Unload a TiVo config entry."""
    unload_ok = (
        await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
        if PLATFORMS
        else True
    )
    if unload_ok:
        await entry.runtime_data.client.stop()
    return unload_ok
