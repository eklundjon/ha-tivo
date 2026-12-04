"""Give TiVo entries that were added by address their TSN as unique ID.

An entry added by address without a MAK (and any manual entry from 0.5.0) has
no unique ID, so their device and entities are keyed by the
config entry ID. Once the TSN turns up (Mind bodyId, Zeroconf, reconfigure),
the entry takes it as its unique ID and reloads, and setup moves the registry
entries over so entity IDs, names, areas and history carry across.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import CONF_TSN, DOMAIN

_LOGGER = logging.getLogger(__name__)


def tsn_from_body_id(body_id: str | None) -> str | None:
    """Return the TSN from a Mind bodyId ('tsn:<TSN>'), as Zeroconf's TSN reports it."""
    if not body_id:
        return None
    tsn = body_id.removeprefix("tsn:").strip()
    return tsn if tsn and tsn != "-" else None


@callback
def async_abort_discovery_flows(
    hass: HomeAssistant, tsn: str, current_flow_id: str | None = None
) -> None:
    """Close discovery cards for a TSN an entry has just taken.

    A box added by hostname isn't matched by Zeroconf (which reports the IP), so
    it can sit in the discovered list until the entry learns the TSN.
    """
    for flow in hass.config_entries.flow.async_progress_by_handler(
        DOMAIN, match_context={"unique_id": tsn}
    ):
        if flow["flow_id"] != current_flow_id:
            hass.config_entries.flow.async_abort(flow["flow_id"])


@callback
def async_adopt_tsn(
    hass: HomeAssistant,
    entry: ConfigEntry,
    tsn: str,
    data: dict[str, Any] | None = None,
    current_flow_id: str | None = None,
) -> bool:
    """Make `tsn` the unique ID of an entry that has none; True if it changed.

    `data` is merged into the entry's data. The change reloads the entry through
    its update listener, and setup then migrates the registries. Pass the calling
    flow's ID, if any, so it isn't aborted along with other flows for the TSN.
    """
    if entry.unique_id is not None:
        return False
    other = hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, tsn)
    if other is not None:
        _LOGGER.warning(
            "TiVo %s has the same TSN as %s, so it looks like the same box added "
            "twice; leaving it as it is. Delete one of them",
            entry.title,
            other.title,
        )
        return False
    _LOGGER.info("TiVo %s now uses its TSN as its unique ID", entry.title)
    changed = hass.config_entries.async_update_entry(
        entry, unique_id=tsn, data={**entry.data, **(data or {}), CONF_TSN: tsn}
    )
    async_abort_discovery_flows(hass, tsn, current_flow_id)
    return changed


@callback
def async_migrate_registries(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Move a device and entities keyed by the entry ID over to its unique ID."""
    new_id = entry.unique_id
    old_id = entry.entry_id
    if not new_id:
        return

    dev_reg = dr.async_get(hass)
    devices = dr.async_entries_for_config_entry(dev_reg, entry.entry_id)
    old = next((d for d in devices if (DOMAIN, old_id) in d.identifiers), None)
    if old is not None:
        if not any((DOMAIN, new_id) in d.identifiers for d in devices):
            dev_reg.async_update_device(old.id, new_identifiers={(DOMAIN, new_id)})
        else:
            _LOGGER.warning(
                "TiVo %s already has a device for its TSN; the old device stays",
                entry.title,
            )

    ent_reg = er.async_get(hass)
    prefix = f"{old_id}_"
    for ent in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        if not ent.unique_id.startswith(prefix):
            continue
        new_unique_id = f"{new_id}_{ent.unique_id.removeprefix(prefix)}"
        if ent_reg.async_get_entity_id(ent.domain, DOMAIN, new_unique_id):
            _LOGGER.warning(
                "Not moving %s to %s: that unique ID is already taken",
                ent.entity_id,
                new_unique_id,
            )
            continue
        ent_reg.async_update_entity(ent.entity_id, new_unique_id=new_unique_id)
