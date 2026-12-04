"""On-demand channel logo lookup (Wikidata P154 + Wikimedia Commons) and local caching."""

from __future__ import annotations

import asyncio
import logging
import math
import re
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any

import aiohttp
from homeassistant.core import HomeAssistant
from PIL import Image, UnidentifiedImageError

from .const import LOGO_CACHE_DIR_NAME, LOGO_CACHE_URL_BASE
from .favorites import Favorite
from .mind_client import MindChannel

_LOGGER = logging.getLogger(__name__)

_WIKIDATA_API = "https://www.wikidata.org/w/api.php"
_COMMONS_API = "https://commons.wikimedia.org/w/api.php"
_USER_AGENT = "ha-tivo (https://github.com/eklundjon/ha-tivo)"
_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=10)
_MAX_LOGO_BYTES = 1_048_576
_THUMB_WIDTH = 256
_ICON_SIZE = 256
_POLITE_DELAY_SECS = 0.1

_IMAGE_EXTENSIONS = (".svg", ".png", ".jpg", ".jpeg", ".webp")
# Raster only. SVGs can carry script and would be served unauthenticated from HA's
# own origin, and every Commons thumbnail we request is a raster anyway.
_RASTER_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/webp"})

_TV_DESC_KEYWORDS = (
    "television",
    "tv ",
    "tv-",
    " tv",
    "broadcasting",
    "station",
    "network",
    "channel",
    "subchannel",
)

# Disambiguate short US network abbreviations on Wikidata.
_NETWORK_ALIASES: dict[str, str] = {
    "abc": "American Broadcasting Company",
    "cbs": "CBS",
    "fox": "Fox Broadcasting Company",
    "nbc": "NBC",
    "pbs": "PBS",
    "cw": "The CW",
    "the cw": "The CW",
    "ion": "Ion Television",
    "ion television": "Ion Television",
    "my": "MyNetworkTV",
    "mynetworktv": "MyNetworkTV",
    "metv": "MeTV",
    "cozi": "Cozi TV",
    "cozi tv": "Cozi TV",
    "telemundo": "Telemundo",
    "univision": "Univision",
    "unimas": "UniMás",
    "espn": "ESPN",
    "cnn": "CNN",
    "hbo": "HBO",
    "tnt": "TNT (American TV network)",
    "tbs": "TBS (American TV channel)",
    "usa": "USA Network",
    "fx": "FX (TV channel)",
    "amc": "AMC (TV channel)",
    "hgtv": "HGTV",
    "syfy": "Syfy",
    "bravo": "Bravo (American TV network)",
    "tcm": "Turner Classic Movies",
    "grit": "Grit (TV network)",
    "comet": "Comet (TV network)",
    "charge": "Charge! (TV network)",
    "charge!": "Charge! (TV network)",
    "bounce": "Bounce TV",
    "laff": "Laff (TV network)",
    "movies!": "Movies!",
    "antenna tv": "Antenna TV",
    "court tv": "Court TV",
    "start tv": "Start TV",
    "heroes & icons": "Heroes & Icons",
    "h&i": "Heroes & Icons",
}

_CALLSIGN_RE = re.compile(r"^[KW][A-Z]{2,3}(?:[- ]?(?:DT\d*|TV|CD\d*|LD\d*|HD))?$")
_SLUG_RE = re.compile(r"[^a-z0-9]+")


class WikimediaUnavailableError(Exception):
    """Wikidata or Commons couldn't be reached (network error or timeout)."""


@dataclass(frozen=True)
class LogoMatch:
    """Resolved Wikimedia Commons logo candidate for a TiVo favorite channel."""

    favorite_id: str
    favorite_name: str
    channel: str
    source_label: str
    filename: str
    image_url: str


def strip_callsign(raw: str) -> str:
    """Strip digital/HD suffixes from a US broadcast callsign (e.g. 'KTBCDT' -> 'KTBC')."""
    text = raw.strip().upper()
    text = re.sub(r"[- ]?(?:DT\d*|CD\d*|LD\d*|TV|HD)$", "", text)
    return text


def normalize_network_name(raw: str) -> str:
    """Normalize a TiVo affiliate or favorite name into a Wikidata-friendly query."""
    cleaned = raw.strip()
    cleaned = re.sub(r"\s+affiliate$", "", cleaned, flags=re.IGNORECASE).strip()
    alias = _NETWORK_ALIASES.get(cleaned.casefold())
    if alias is not None:
        return alias
    return cleaned


def _is_subchannel(channel: str) -> bool:
    parts = channel.split(".", 1)
    return len(parts) == 2 and parts[1] not in ("", "1")


def build_search_candidates(
    fav_name: str,
    channel: str,
    mind_channel: MindChannel | None = None,
) -> list[str]:
    """Return ordered, deduplicated Wikidata search queries for a favorite channel."""
    candidates: list[str] = []

    def _add(value: str | None) -> None:
        if not value:
            return
        v = value.strip()
        if v and v.casefold() not in {c.casefold() for c in candidates}:
            candidates.append(v)

    subchannel = _is_subchannel(channel)

    if mind_channel is not None:
        # Subchannels (.2, .3, ...) carry multicast networks, not the parent station's logo.
        if not subchannel and mind_channel.call_sign:
            base = strip_callsign(mind_channel.call_sign)
            if len(base) >= 3:
                _add(base)
        if mind_channel.affiliate:
            _add(normalize_network_name(mind_channel.affiliate))

    name_clean = fav_name.strip()
    if name_clean:
        if not subchannel and _CALLSIGN_RE.match(name_clean.upper()):
            base = strip_callsign(name_clean)
            if len(base) >= 3:
                _add(base)
        _add(normalize_network_name(name_clean))
        # Handle labels like "Fox 7", "ABC 24", "NBC 36", "PBS 18".
        first_token = name_clean.split()[0]
        if first_token.casefold() in _NETWORK_ALIASES:
            _add(_NETWORK_ALIASES[first_token.casefold()])

    return candidates


def _is_tv_entity(item: dict[str, Any]) -> bool:
    desc = str(item.get("description") or "").casefold()
    return any(kw in desc for kw in _TV_DESC_KEYWORDS)


def _claim_time(claim: dict[str, Any], prop: str) -> str:
    qualifiers = claim.get("qualifiers") or {}
    entries = qualifiers.get(prop)
    if not isinstance(entries, list) or not entries:
        return ""
    val = (entries[0].get("datavalue") or {}).get("value")
    if isinstance(val, dict) and isinstance(val.get("time"), str):
        return val["time"]
    return ""


def _pick_current_p154_filename(claims: Any) -> str | None:
    """Pick the most current image filename from Wikidata P154 (logo image) claims."""
    if not isinstance(claims, list):
        return None

    valid: list[tuple[int, dict[str, Any], str]] = []
    for idx, claim in enumerate(claims):
        if not isinstance(claim, dict) or claim.get("rank") == "deprecated":
            continue
        snak = claim.get("mainsnak") or {}
        val = (snak.get("datavalue") or {}).get("value")
        if not isinstance(val, str):
            continue
        if not val.casefold().endswith(_IMAGE_EXTENSIONS):
            continue
        valid.append((idx, claim, val))

    if not valid:
        return None

    preferred = [entry for entry in valid if entry[1].get("rank") == "preferred"]
    pool = preferred or valid

    # Prefer claims without an end-time (P582) qualifier (still active).
    current = [entry for entry in pool if not _claim_time(entry[1], "P582")]
    pool = current or pool

    # Among remaining active claims, pick the latest start-time (P580), breaking ties by
    # latest list position (Wikidata editors append newer logos).
    pool.sort(key=lambda entry: (_claim_time(entry[1], "P580"), entry[0]), reverse=True)
    return pool[0][2]


async def _lookup_wikidata_logo(
    session: aiohttp.ClientSession,
    query: str,
) -> tuple[str, str, str] | None:
    """Return (entity_label, commons_filename, thumb_url) for a TV query via Wikidata P154."""
    headers = {"User-Agent": _USER_AGENT}
    try:
        async with session.get(
            _WIKIDATA_API,
            params={
                "action": "wbsearchentities",
                "format": "json",
                "language": "en",
                "search": query,
                "limit": "5",
            },
            headers=headers,
            timeout=_REQUEST_TIMEOUT,
        ) as resp:
            if resp.status != 200:
                return None
            search_data = await resp.json()
    except (aiohttp.ClientError, TimeoutError) as err:
        raise WikimediaUnavailableError(str(err) or type(err).__name__) from err
    except ValueError:
        return None

    ids = [
        str(item["id"])
        for item in search_data.get("search", [])
        if isinstance(item, dict) and item.get("id") and _is_tv_entity(item)
    ]
    if not ids:
        return None

    try:
        async with session.get(
            _WIKIDATA_API,
            params={
                "action": "wbgetentities",
                "format": "json",
                "ids": "|".join(ids[:3]),
                "props": "labels|claims",
                "languages": "en",
            },
            headers=headers,
            timeout=_REQUEST_TIMEOUT,
        ) as resp:
            if resp.status != 200:
                return None
            ent_data = await resp.json()
    except (aiohttp.ClientError, TimeoutError) as err:
        raise WikimediaUnavailableError(str(err) or type(err).__name__) from err
    except ValueError:
        return None

    entities = ent_data.get("entities") or {}
    for qid in ids[:3]:
        ent = entities.get(qid)
        if not isinstance(ent, dict):
            continue
        filename = _pick_current_p154_filename((ent.get("claims") or {}).get("P154"))
        if not filename:
            continue
        image_url = await _resolve_commons_thumb_url(session, filename)
        if not image_url:
            continue
        label = (
            ((ent.get("labels") or {}).get("en") or {}).get("value")
            or query
        )
        return (str(label), filename, image_url)

    return None


async def _resolve_commons_thumb_url(
    session: aiohttp.ClientSession,
    filename: str,
) -> str | None:
    """Resolve a Wikimedia Commons File: title to a 256 px PNG thumbnail (or direct) URL."""
    headers = {"User-Agent": _USER_AGENT}
    try:
        async with session.get(
            _COMMONS_API,
            params={
                "action": "query",
                "format": "json",
                "titles": f"File:{filename}",
                "prop": "imageinfo",
                "iiprop": "url|mime|size",
                "iiurlwidth": str(_THUMB_WIDTH),
            },
            headers=headers,
            timeout=_REQUEST_TIMEOUT,
        ) as resp:
            if resp.status != 200:
                return None
            data = await resp.json()
    except (aiohttp.ClientError, TimeoutError) as err:
        raise WikimediaUnavailableError(str(err) or type(err).__name__) from err
    except ValueError:
        return None

    pages = (data.get("query") or {}).get("pages") or {}
    for page in pages.values():
        if not isinstance(page, dict) or "missing" in page:
            continue
        info_list = page.get("imageinfo")
        if not isinstance(info_list, list) or not info_list:
            continue
        info = info_list[0]
        thumb = info.get("thumburl")
        if isinstance(thumb, str) and thumb.startswith("https://"):
            return thumb
        direct = info.get("url")
        if isinstance(direct, str) and direct.startswith("https://"):
            return direct
    return None


async def async_find_logos(
    session: aiohttp.ClientSession,
    favorites: list[Favorite],
    mind_channels_by_num: dict[str, MindChannel] | None = None,
) -> list[LogoMatch]:
    """Find Wikimedia Commons logo candidates for favorites that don't yet have a logo.

    Stops at the first network error or timeout and returns what it has, since
    each request can take the full timeout and this runs before the options form
    renders (an install without internet would otherwise spin for minutes).
    """
    channels = mind_channels_by_num or {}
    query_cache: dict[str, tuple[str, str, str] | None] = {}
    matches: list[LogoMatch] = []

    for fav in favorites:
        if fav.logo:
            continue
        candidates = build_search_candidates(fav.name, fav.channel, channels.get(fav.channel))
        found: tuple[str, str, str] | None = None
        for query in candidates:
            key = query.casefold()
            if key not in query_cache:
                try:
                    query_cache[key] = await _lookup_wikidata_logo(session, query)
                except WikimediaUnavailableError as err:
                    _LOGGER.warning(
                        "Stopping channel logo lookup; Wikimedia is unreachable: %s", err
                    )
                    return matches
                await asyncio.sleep(_POLITE_DELAY_SECS)
            if query_cache[key] is not None:
                found = query_cache[key]
                break
        if found is not None:
            label, filename, image_url = found
            matches.append(
                LogoMatch(
                    favorite_id=fav.id,
                    favorite_name=fav.name,
                    channel=fav.channel,
                    source_label=label,
                    filename=filename,
                    image_url=image_url,
                )
            )
    return matches


def _safe_logo_stem(match: LogoMatch) -> str:
    slug = _SLUG_RE.sub("_", match.favorite_name.casefold()).strip("_") or "channel"
    slug = slug[:32]
    suffix = re.sub(r"[^a-zA-Z0-9]", "", match.favorite_id)[:8] or "logo"
    return f"{slug}_{suffix}"


def normalize_logo_square_png(data: bytes) -> bytes | None:
    """Pad a raster logo onto a square transparent PNG so HA circular badges don't crop it."""
    try:
        with Image.open(BytesIO(data)) as raw:
            im = raw.convert("RGBA")
    except (UnidentifiedImageError, OSError, ValueError):
        return None

    bbox = im.getbbox()
    if bbox is not None:
        im = im.crop(bbox)
    w, h = im.size
    if w <= 0 or h <= 0:
        return None

    ratio = w / h
    if 0.85 <= ratio <= 1.18:
        # Already near-square (e.g. circular badges like ABC): fill edge-to-edge.
        scale = _ICON_SIZE / max(w, h)
    else:
        # Wide or tall logos: fit all four corners inside HA's circular state-badge
        # (border-radius: 50%; background-size: cover) with a 4% safety margin.
        scale = min(
            (0.92 * _ICON_SIZE) / math.hypot(w, h),
            (_ICON_SIZE - 16) / max(w, h),
        )

    new_w = max(1, round(w * scale))
    new_h = max(1, round(h * scale))
    resized = im.resize((new_w, new_h), Image.Resampling.LANCZOS)
    canvas = Image.new("RGBA", (_ICON_SIZE, _ICON_SIZE), (0, 0, 0, 0))
    canvas.paste(resized, ((_ICON_SIZE - new_w) // 2, (_ICON_SIZE - new_h) // 2), resized)

    out = BytesIO()
    canvas.save(out, format="PNG", optimize=True)
    return out.getvalue()


def _save_logo_file(target_dir: Path, stem: str, data: bytes) -> str | None:
    """Normalize to a square PNG and save it, or return None if it doesn't decode."""
    normalized = normalize_logo_square_png(data)
    if normalized is None:
        return None
    target_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{stem}.png"
    (target_dir / filename).write_bytes(normalized)
    return filename


async def async_download_logo(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    match: LogoMatch,
) -> str | None:
    """Download a matched logo once into config/.tivo_logos/ and return its /tivo/logos URL."""
    headers = {"User-Agent": _USER_AGENT}
    try:
        async with session.get(
            match.image_url,
            headers=headers,
            timeout=_REQUEST_TIMEOUT,
        ) as resp:
            if resp.status != 200:
                _LOGGER.debug(
                    "Wikimedia logo fetch failed for %s (%s): HTTP %s",
                    match.favorite_name,
                    match.filename,
                    resp.status,
                )
                return None
            content_type = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if content_type not in _RASTER_MIME_TYPES:
                _LOGGER.debug(
                    "Unexpected Content-Type %r for Wikimedia logo %s",
                    content_type,
                    match.filename,
                )
                return None
            if (resp.content_length or 0) > _MAX_LOGO_BYTES:
                return None
            # Stream with a cap rather than read() whole, in case Content-Length
            # is missing or wrong.
            chunks: list[bytes] = []
            size = 0
            async for chunk in resp.content.iter_chunked(65536):
                size += len(chunk)
                if size > _MAX_LOGO_BYTES:
                    return None
                chunks.append(chunk)
            data = b"".join(chunks)
    except (aiohttp.ClientError, TimeoutError, OSError) as err:
        _LOGGER.debug("Error downloading Wikimedia logo %s: %s", match.filename, err)
        return None

    if not data:
        return None

    stem = _safe_logo_stem(match)
    target_dir = Path(hass.config.path(LOGO_CACHE_DIR_NAME))
    try:
        filename = await hass.async_add_executor_job(_save_logo_file, target_dir, stem, data)
    except OSError as err:
        _LOGGER.warning("Failed to save channel logo %s: %s", target_dir / stem, err)
        return None
    if filename is None:
        _LOGGER.debug("Wikimedia logo %s isn't a decodable image", match.filename)
        return None

    return f"{LOGO_CACHE_URL_BASE}/{filename}"
