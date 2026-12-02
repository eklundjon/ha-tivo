"""Favorite channel storage, validation, and entity-ID helpers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from .channel import normalize_channel
from .const import (
    CONF_FAVORITE_CHANNEL,
    CONF_FAVORITE_ID,
    CONF_FAVORITE_LOGO,
    CONF_FAVORITE_NAME,
    CONF_FAVORITES,
    LOGO_CACHE_URL_BASE,
)


@dataclass(frozen=True)
class Favorite:
    """A user-configured favorite TiVo channel."""

    id: str
    name: str
    channel: str
    logo: str = ""

    def to_dict(self) -> dict[str, str]:
        """Serialize to a JSON-safe dict for ConfigEntry.options."""
        data = {
            CONF_FAVORITE_ID: self.id,
            CONF_FAVORITE_NAME: self.name,
            CONF_FAVORITE_CHANNEL: self.channel,
        }
        if self.logo:
            data[CONF_FAVORITE_LOGO] = self.logo
        return data

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Favorite:
        """Deserialize and validate a favorite dict from ConfigEntry.options."""
        fav_id = str(raw.get(CONF_FAVORITE_ID, "")).strip()
        name = str(raw.get(CONF_FAVORITE_NAME, "")).strip()
        channel = normalize_channel(str(raw.get(CONF_FAVORITE_CHANNEL, "")))
        logo = validate_logo(str(raw.get(CONF_FAVORITE_LOGO, "")))
        if not fav_id or not name:
            raise ValueError("Favorite requires non-empty id and name")
        return cls(id=fav_id, name=name, channel=channel, logo=logo)


def validate_logo(value: str) -> str:
    """Validate an optional logo URL (http/https) or Home Assistant /local/ path.

    Returns the stripped value ('' when empty). Raises ValueError otherwise.
    """
    cleaned = value.strip()
    if not cleaned:
        return ""

    for prefix in ("/local/", f"{LOGO_CACHE_URL_BASE}/"):
        if cleaned.startswith(prefix):
            rel = cleaned.removeprefix(prefix)
            if not rel or ".." in rel.split("/"):
                raise ValueError(f"Invalid local logo path: {value!r}")
            return cleaned

    parsed = urlparse(cleaned)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return cleaned

    raise ValueError(
        f"Logo must be an http(s) URL or /local/... path, got {value!r}"
    )


def parse_favorites(options: Mapping[str, Any]) -> list[Favorite]:
    """Return validated Favorite objects from ConfigEntry.options."""
    raw_items = options.get(CONF_FAVORITES)
    if not isinstance(raw_items, list):
        return []
    result: list[Favorite] = []
    for item in raw_items:
        if not isinstance(item, Mapping):
            continue
        try:
            result.append(Favorite.from_dict(item))
        except ValueError:
            continue
    return result


def favorite_button_unique_id(device_id: str, favorite_id: str) -> str:
    """Return the stable unique_id for a favorite channel button entity."""
    return f"{device_id}_favorite_{favorite_id}"
