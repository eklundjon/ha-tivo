"""Constants for the TiVo integration."""

from __future__ import annotations

from homeassistant.const import Platform

DOMAIN = "tivo"
DEFAULT_NAME = "TiVo"
DEFAULT_PORT = 31339
DEFAULT_MIND_PORT = 1502

# On-disk cache for Wikimedia channel logos, served from the integration's own
# static path rather than the user's config/www (/local). The folder is ours
# alone (removing the last entry deletes it), so it must not be a name a user
# might plausibly create, like config/tivo.
LOGO_CACHE_DIR_NAME = ".tivo_logos"
LOGO_CACHE_URL_BASE = "/tivo/logos"

CONF_MAK = "mak"
CONF_FAVORITES = "favorites"
CONF_FAVORITE_CHANNEL = "channel"
CONF_FAVORITE_ID = "id"
CONF_FAVORITE_LOGO = "logo"
CONF_FAVORITE_NAME = "name"

CONF_MODEL = "model"
CONF_SW_VERSION = "sw_version"
CONF_TSN = "tsn"

PLATFORMS: tuple[Platform, ...] = (
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.MEDIA_PLAYER,
    Platform.REMOTE,
    Platform.SENSOR,
)

# Friendly display names for mDNS `platform` TXT values.
PLATFORM_MODELS: dict[str, str] = {
    "tcd/Series3": "Series 3",
    "tcd/Series4": "Series 4 (Premiere)",
    "tcd/Series5": "Series 5 (Roamio)",
    "tcd/Series6": "Series 6 (Bolt)",
    "tcd/Series7": "Series 7 (Edge)",
}
