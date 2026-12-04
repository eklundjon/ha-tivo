"""Repair issue for a TiVo whose Network Remote Control is turned off."""

from __future__ import annotations

import time

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.util.hass_dict import HassKey

from .client import TivoConnectionError
from .const import DEFAULT_PORT, DOMAIN

# A rebooting box may refuse 31339 for a moment while its services start, so
# the issue waits until refusals have lasted this long.
REFUSED_GRACE_SECONDS = 90.0

# entry_id -> monotonic time of the first refusal in the current run of them.
# Kept in hass.data rather than runtime_data because it has to survive
# ConfigEntryNotReady retries.
_REFUSED_SINCE: HassKey[dict[str, float]] = HassKey(f"{DOMAIN}_refused_since")


def _issue_id(entry: ConfigEntry) -> str:
    return f"network_remote_control_off_{entry.entry_id}"


@callback
def async_track_connect_result(
    hass: HomeAssistant, entry: ConfigEntry, err: TivoConnectionError | None
) -> None:
    """Raise the issue once port 31339 has refused for a while; clear it otherwise.

    `err` is None after a successful connect. Any failure other than a refusal
    (timeout, busy) also clears it, since the box is then either unreachable
    or has NRC on.
    """
    refused_since = hass.data.setdefault(_REFUSED_SINCE, {})
    if err is None or not err.refused:
        refused_since.pop(entry.entry_id, None)
        ir.async_delete_issue(hass, DOMAIN, _issue_id(entry))
        return

    now = time.monotonic()
    first = refused_since.setdefault(entry.entry_id, now)
    if now - first < REFUSED_GRACE_SECONDS:
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        _issue_id(entry),
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key="network_remote_control_off",
        translation_placeholders={
            "name": entry.title,
            "host": entry.data[CONF_HOST],
            "port": str(entry.data.get(CONF_PORT, DEFAULT_PORT)),
        },
    )


@callback
def async_clear_issue(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Forget refusals and remove the issue (entry unloaded or removed)."""
    hass.data.get(_REFUSED_SINCE, {}).pop(entry.entry_id, None)
    ir.async_delete_issue(hass, DOMAIN, _issue_id(entry))
