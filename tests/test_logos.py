"""Tests for Wikimedia/Wikidata channel logo lookup and local caching."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

import aiohttp
from homeassistant.core import HomeAssistant
from PIL import Image

from custom_components.tivo.favorites import Favorite
from custom_components.tivo.logos import (
    _MAX_LOGO_BYTES,
    LogoMatch,
    WikimediaUnavailableError,
    _lookup_wikidata_logo,
    _pick_current_p154_filename,
    _resolve_commons_thumb_url,
    async_download_logo,
    async_find_logos,
    build_search_candidates,
    normalize_logo_square_png,
    normalize_network_name,
    strip_callsign,
)
from custom_components.tivo.mind_client import MindChannel


class _FakeContent:
    def __init__(self, body: bytes) -> None:
        self._body = body

    async def iter_chunked(self, size: int) -> Any:
        for start in range(0, len(self._body), size):
            yield self._body[start : start + size]


class _FakeResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        json_data: Any = None,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
        content_length: int | None = None,
    ) -> None:
        self.status = status
        self._json = json_data
        self._body = body
        self.headers = headers or {}
        self.content = _FakeContent(body)
        self.content_length = content_length

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None

    async def json(self) -> Any:
        return self._json

    async def read(self) -> bytes:
        return self._body


def _png_bytes(size: tuple[int, int] = (64, 32)) -> bytes:
    buf = BytesIO()
    Image.new("RGBA", size, (10, 20, 30, 255)).save(buf, format="PNG")
    return buf.getvalue()


class _FakeSession:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append((url, kwargs))
        return self._handler(url, kwargs)


def test_callsign_and_candidate_building() -> None:
    """Callsign stripping, affiliate aliasing, and subchannel ordering work cleanly."""
    assert strip_callsign("KTBCDT") == "KTBC"
    assert strip_callsign("KXANDT2") == "KXAN"
    assert strip_callsign("KEYE-TV") == "KEYE"
    assert normalize_network_name("Fox Affiliate") == "Fox Broadcasting Company"
    assert normalize_network_name("ABC Affiliate") == "American Broadcasting Company"

    # Primary .1 channel tries station callsign first, then normalized affiliate.
    primary = build_search_candidates(
        "KTBCDT",
        "7.1",
        MindChannel("7.1", "7-1", "KTBCDT", affiliate="Fox Affiliate"),
    )
    assert primary[:2] == ["KTBC", "Fox Broadcasting Company"]

    # Subchannel (.2) skips parent callsign and searches multicast network affiliate directly.
    sub = build_search_candidates(
        "Cozi TV",
        "36.2",
        MindChannel("36.2", "36-2", "KXANDT2", affiliate="Cozi TV"),
    )
    assert sub == ["Cozi TV"]
    assert "KXAN" not in sub

    # Without Mind WS, labels like "ABC 24" expand the leading network alias.
    manual = build_search_candidates("ABC 24", "24.1", None)
    assert "American Broadcasting Company" in manual


def test_pick_current_p154_filename_prefers_active_and_preferred_rank() -> None:
    """P154 selector skips deprecated/historical logos and picks current preferred rank."""
    claims = [
        {
            "rank": "normal",
            "mainsnak": {"datavalue": {"value": "PBS logo 1970.svg"}},
            "qualifiers": {"P582": [{"datavalue": {"value": {"time": "+1984-00-00T00:00:00Z"}}}]},
        },
        {
            "rank": "deprecated",
            "mainsnak": {"datavalue": {"value": "PBS_bad.svg"}},
        },
        {
            "rank": "preferred",
            "mainsnak": {"datavalue": {"value": "PBS logo 2019.svg"}},
            "qualifiers": {"P580": [{"datavalue": {"value": {"time": "+2019-11-04T00:00:00Z"}}}]},
        },
    ]
    assert _pick_current_p154_filename(claims) == "PBS logo 2019.svg"

    # Without preferred rank, prefers claims without an end-time (P582) and latest start-time.
    normal_only = [
        {
            "rank": "normal",
            "mainsnak": {"datavalue": {"value": "CW_2006.svg"}},
            "qualifiers": {"P582": [{"datavalue": {"value": {"time": "+2024-01-01T00:00:00Z"}}}]},
        },
        {
            "rank": "normal",
            "mainsnak": {"datavalue": {"value": "CW_2024.svg"}},
            "qualifiers": {"P580": [{"datavalue": {"value": {"time": "+2024-01-15T00:00:00Z"}}}]},
        },
    ]
    assert _pick_current_p154_filename(normal_only) == "CW_2024.svg"
    assert _pick_current_p154_filename([]) is None


async def test_async_find_logos_and_download(hass: HomeAssistant, tmp_path: Path) -> None:
    """async_find_logos resolves missing logos via Wikidata/Commons and downloads PNG locally."""

    def _handler(url: str, kwargs: dict[str, Any]) -> _FakeResponse:
        params = kwargs.get("params") or {}
        if "wikidata.org" in url and params.get("action") == "wbsearchentities":
            q = params.get("search", "")
            if q == "Fox Broadcasting Company":
                return _FakeResponse(
                    json_data={
                        "search": [
                            {"id": "Q166419", "description": "American television network"}
                        ]
                    }
                )
            return _FakeResponse(json_data={"search": []})
        if "wikidata.org" in url and params.get("action") == "wbgetentities":
            return _FakeResponse(
                json_data={
                    "entities": {
                        "Q166419": {
                            "labels": {"en": {"value": "Fox Broadcasting Company"}},
                            "claims": {
                                "P154": [
                                    {
                                        "rank": "preferred",
                                        "mainsnak": {
                                            "datavalue": {"value": "Fox logo 2019.svg"}
                                        },
                                    }
                                ]
                            },
                        }
                    }
                }
            )
        if "commons.wikimedia.org" in url:
            return _FakeResponse(
                json_data={
                    "query": {
                        "pages": {
                            "1": {
                                "imageinfo": [
                                    {
                                        "thumburl": "https://thumb.wikimedia.org/fox_256.png",
                                        "url": "https://upload.wikimedia.org/fox.svg",
                                        "mime": "image/svg+xml",
                                    }
                                ]
                            }
                        }
                    }
                }
            )
        if url == "https://thumb.wikimedia.org/fox_256.png":
            return _FakeResponse(
                status=200,
                body=_png_bytes(),
                headers={"Content-Type": "image/png"},
            )
        return _FakeResponse(status=404)

    session = _FakeSession(_handler)
    favs = [
        Favorite("fav111111", "KTBCDT", "7.1", logo=""),
        Favorite("fav222222", "Already Has Logo", "9.1", logo="/local/existing.png"),
    ]
    chans = {"7.1": MindChannel("7.1", "7-1", "KTBCDT", affiliate="Fox Affiliate")}

    with patch("custom_components.tivo.logos._POLITE_DELAY_SECS", 0):
        matches = await async_find_logos(session, favs, chans)

    assert len(matches) == 1
    match = matches[0]
    assert match.favorite_id == "fav111111"
    assert match.source_label == "Fox Broadcasting Company"
    assert match.filename == "Fox logo 2019.svg"
    assert match.image_url == "https://thumb.wikimedia.org/fox_256.png"

    # Download saves into config/.tivo_logos/ and returns /tivo/logos/...
    with patch.object(
        hass.config, "path", side_effect=lambda *parts: str(tmp_path.joinpath(*parts))
    ):
        local_url = await async_download_logo(hass, session, match)

    assert local_url is not None
    assert local_url.startswith("/tivo/logos/ktbcdt_")
    assert local_url.endswith(".png")
    saved_file = tmp_path / ".tivo_logos" / Path(local_url).name
    with Image.open(saved_file) as saved:
        assert saved.size == (256, 256)

    # Download handles HTTP errors and bad MIME types cleanly.
    bad_match = LogoMatch("id1", "Bad", "5.1", "Bad", "bad.png", "https://thumb.wikimedia.org/404")
    assert await async_download_logo(hass, session, bad_match) is None

    def _error_handler(_url: str, _kwargs: dict[str, Any]) -> _FakeResponse:
        raise aiohttp.ClientConnectionError("down")

    assert await async_download_logo(hass, _FakeSession(_error_handler), match) is None


def test_normalize_logo_square_png_pads_wide_and_preserves_square() -> None:
    """Wide logos are centered inside HA's circular badge; square logos fill edge-to-edge."""
    # Wide 330x110 banner (like KXAN / FOX)
    wide_buf = BytesIO()
    Image.new("RGBA", (330, 110), (10, 20, 30, 255)).save(wide_buf, format="PNG")
    normalized_wide = normalize_logo_square_png(wide_buf.getvalue())
    assert normalized_wide is not None
    with Image.open(BytesIO(normalized_wide)) as out_wide:
        assert out_wide.size == (256, 256)
        assert out_wide.mode == "RGBA"
        # Top and bottom edges must be transparent padding; center pixel must be opaque.
        assert out_wide.getpixel((128, 0))[3] == 0
        assert out_wide.getpixel((128, 255))[3] == 0
        assert out_wide.getpixel((128, 128))[3] == 255
        # All 4 corners of the non-transparent bbox must sit inside the inscribed circle (r=128).
        left, top, right, bottom = out_wide.getbbox()
        for x in (left, right - 1):
            for y in (top, bottom - 1):
                assert ((x - 128) ** 2 + (y - 128) ** 2) ** 0.5 < 126

    # Near-square 330x330 badge (like ABC) fills the 256x256 square edge-to-edge.
    sq_buf = BytesIO()
    Image.new("RGBA", (330, 330), (200, 0, 0, 255)).save(sq_buf, format="PNG")
    normalized_sq = normalize_logo_square_png(sq_buf.getvalue())
    assert normalized_sq is not None
    with Image.open(BytesIO(normalized_sq)) as out_sq:
        assert out_sq.size == (256, 256)
        assert out_sq.getbbox() == (0, 0, 256, 256)

    # Non-decodable bytes return None so raw fallback applies cleanly.
    assert normalize_logo_square_png(b"not an image") is None


async def test_find_logos_stops_at_first_network_error() -> None:
    """An unreachable Wikimedia ends the lookup after one request (review finding 18)."""

    def _handler(_url: str, _kwargs: dict[str, Any]) -> _FakeResponse:
        raise aiohttp.ClientConnectionError("no route to host")

    session = _FakeSession(_handler)
    favs = [Favorite(f"fav{i}", f"KAAA{i}", f"{i}.1", logo="") for i in range(2, 9)]
    with patch("custom_components.tivo.logos._POLITE_DELAY_SECS", 0):
        assert await async_find_logos(session, favs, {}) == []
    assert len(session.calls) == 1


async def test_download_rejects_svg_oversize_and_undecodable(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """Only bounded, decodable raster images are cached (review finding 18)."""
    responses = {
        "https://x/svg": _FakeResponse(
            body=b"<svg onload='alert(1)'/>", headers={"Content-Type": "image/svg+xml"}
        ),
        "https://x/declared-big": _FakeResponse(
            body=_png_bytes(),
            headers={"Content-Type": "image/png"},
            content_length=_MAX_LOGO_BYTES + 1,
        ),
        "https://x/actually-big": _FakeResponse(
            body=b"\0" * (_MAX_LOGO_BYTES + 1), headers={"Content-Type": "image/png"}
        ),
        "https://x/garbage": _FakeResponse(
            body=b"\x89PNG not really", headers={"Content-Type": "image/png"}
        ),
    }
    session = _FakeSession(lambda url, _kwargs: responses[url])

    with patch.object(
        hass.config, "path", side_effect=lambda *parts: str(tmp_path.joinpath(*parts))
    ):
        for url in responses:
            match = LogoMatch("fav1", "Fox 7", "7.1", "Fox", "f.svg", url)
            assert await async_download_logo(hass, session, match) is None, url

    assert not (tmp_path / ".tivo_logos").exists()


class _BadJsonResponse(_FakeResponse):
    async def json(self) -> Any:
        raise ValueError("not json")


_TV = {"id": "Q1", "description": "television station in Texas"}


def _claim(filename: Any, **extra: Any) -> dict[str, Any]:
    return {"mainsnak": {"datavalue": {"value": filename}}, **extra}


async def _lookup(responses: list[Any]) -> Any:
    """Run _lookup_wikidata_logo against scripted responses, in request order."""
    queue = list(responses)

    def _handler(_url: str, _kwargs: dict[str, Any]) -> Any:
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    return await _lookup_wikidata_logo(_FakeSession(_handler), "KTBC")


async def test_wikidata_lookup_gives_up_cleanly() -> None:
    """Bad replies end a lookup with no match; network errors mean Wikimedia is down."""
    search = _FakeResponse(json_data={"search": [_TV]})
    assert await _lookup([_FakeResponse(status=503)]) is None
    assert await _lookup([_BadJsonResponse()]) is None
    city = _FakeResponse(json_data={"search": [{"id": "Q9", "description": "a city"}]})
    assert await _lookup([city]) is None
    assert await _lookup([search, _FakeResponse(status=500)]) is None
    assert await _lookup([search, _BadJsonResponse()]) is None
    try:
        await _lookup([search, aiohttp.ServerTimeoutError("slow")])
    except WikimediaUnavailableError:
        pass
    else:
        raise AssertionError("expected WikimediaUnavailableError")


async def test_wikidata_lookup_skips_unusable_entities() -> None:
    """Entities without a logo, or whose logo has no Commons image, are skipped."""
    search = _FakeResponse(
        json_data={
            "search": [
                {"id": "Q1", "description": "television station"},
                {"id": "Q2", "description": "TV network"},
                {"id": "Q3", "description": "broadcast television"},
            ]
        }
    )
    entities = _FakeResponse(
        json_data={
            "entities": {
                "Q1": "not a dict",
                "Q2": {"claims": {}},
                "Q3": {"claims": {"P154": [_claim("Logo.png")]}},
            }
        }
    )
    commons_missing = _FakeResponse(json_data={"query": {"pages": {"-1": {"missing": ""}}}})
    assert await _lookup([search, entities, commons_missing]) is None

    # A usable entity without an English label falls back to the query text.
    entities_ok = _FakeResponse(
        json_data={"entities": {"Q1": {"claims": {"P154": [_claim("Logo.png")]}}}}
    )
    commons_ok = _FakeResponse(
        json_data={"query": {"pages": {"1": {"imageinfo": [{"thumburl": "https://t/x.png"}]}}}}
    )
    assert await _lookup([_FakeResponse(json_data={"search": [_TV]}), entities_ok, commons_ok]) == (
        "KTBC",
        "Logo.png",
        "https://t/x.png",
    )


async def test_commons_thumb_resolution() -> None:
    """Commons lookups prefer an https thumbnail, then the https original, else nothing."""

    async def _resolve(response: Any) -> Any:
        def _handler(_url: str, _kwargs: dict[str, Any]) -> Any:
            if isinstance(response, Exception):
                raise response
            return response

        return await _resolve_commons_thumb_url(_FakeSession(_handler), "Logo.png")

    def _pages(*pages: Any) -> _FakeResponse:
        return _FakeResponse(json_data={"query": {"pages": dict(enumerate(pages))}})

    assert await _resolve(_FakeResponse(status=404)) is None
    assert await _resolve(_BadJsonResponse()) is None
    assert await _resolve(_pages("junk", {"imageinfo": []})) is None
    assert await _resolve(
        _pages({"imageinfo": [{"thumburl": "http://t/x.png", "url": "https://o/x.png"}]})
    ) == "https://o/x.png"
    assert await _resolve(
        _pages({"imageinfo": [{"thumburl": "http://t/x.png", "url": "http://o/x.png"}]})
    ) is None
    try:
        await _resolve(aiohttp.ClientConnectionError("down"))
    except WikimediaUnavailableError:
        pass
    else:
        raise AssertionError("expected WikimediaUnavailableError")


def test_pick_p154_ignores_unusable_claims() -> None:
    """Non-list claims, non-string values and non-image files are ignored."""
    assert _pick_current_p154_filename("nope") is None
    assert _pick_current_p154_filename([_claim({"not": "a string"}), _claim("Logo.pdf")]) is None
    # A start-time qualifier without a time value sorts as no time, so a dated
    # claim beats it even though list position (the tie-break) favours it.
    dated = {"P580": [{"datavalue": {"value": {"time": "+2010-01-01T00:00:00Z"}}}]}
    assert (
        _pick_current_p154_filename(
            [
                _claim("Dated.png", qualifiers=dated),
                _claim("Undated.png", qualifiers={"P580": [{"datavalue": {"value": "bad"}}]}),
            ]
        )
        == "Dated.png"
    )


async def test_download_empty_body_and_save_failure(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """An empty download, or a disk error while saving, returns no URL."""
    match = LogoMatch("fav1", "Fox 7", "7.1", "Fox", "f.png", "https://x/logo")
    empty = _FakeSession(lambda _u, _k: _FakeResponse(headers={"Content-Type": "image/png"}))
    full = _FakeSession(
        lambda _u, _k: _FakeResponse(body=_png_bytes(), headers={"Content-Type": "image/png"})
    )
    with patch.object(
        hass.config, "path", side_effect=lambda *parts: str(tmp_path.joinpath(*parts))
    ):
        assert await async_download_logo(hass, empty, match) is None
        with patch(
            "custom_components.tivo.logos._save_logo_file", side_effect=OSError("disk full")
        ):
            assert await async_download_logo(hass, full, match) is None
