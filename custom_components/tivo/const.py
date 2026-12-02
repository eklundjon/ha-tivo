"""Constants for the TiVo integration."""

from __future__ import annotations

from homeassistant.const import Platform

DOMAIN = "tivo"
DEFAULT_NAME = "TiVo"
DEFAULT_PORT = 31339

CONF_MODEL = "model"
CONF_SW_VERSION = "sw_version"
CONF_TSN = "tsn"

PLATFORMS: tuple[Platform, ...] = (Platform.REMOTE,)

# Friendly display names for mDNS `platform` TXT values.
PLATFORM_MODELS: dict[str, str] = {
    "tcd/Series3": "Series 3",
    "tcd/Series4": "Series 4 (Premiere)",
    "tcd/Series5": "Series 5 (Roamio)",
    "tcd/Series6": "Series 6 (Bolt)",
    "tcd/Series7": "Series 7 (Edge)",
}
