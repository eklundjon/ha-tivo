"""Config and options flows for the TiVo integration."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any
from uuid import uuid4

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PORT, Platform
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from .channel import normalize_channel
from .client import TivoBusyError, TivoConnectionError, validate_connection
from .const import (
    CONF_FAVORITE_CHANNEL,
    CONF_FAVORITE_LOGO,
    CONF_FAVORITE_NAME,
    CONF_FAVORITES,
    CONF_MAK,
    CONF_MODEL,
    CONF_SW_VERSION,
    CONF_TSN,
    DEFAULT_NAME,
    DEFAULT_PORT,
    DOMAIN,
    PLATFORM_MODELS,
)
from .entity import device_identifier
from .favorites import (
    Favorite,
    favorite_button_unique_id,
    parse_favorites,
    validate_logo,
)
from .identity import async_abort_discovery_flows, async_adopt_tsn, tsn_from_body_id
from .logos import LogoMatch, async_download_logo, async_find_logos
from .mind_client import (
    MindChannel,
    TivoMindAuthError,
    TivoMindClient,
    TivoMindConnectionError,
    TivoMindError,
    TivoMindUnsupportedError,
    validate_mind_connection,
)

_LOGGER = logging.getLogger(__name__)

_PORT_VALIDATOR = vol.All(vol.Coerce(int), vol.Range(min=1, max=65535))
_MAK_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


def _user_schema(
    *,
    host: str = "",
    port: int = DEFAULT_PORT,
    name: str = DEFAULT_NAME,
    mak: str = "",
) -> vol.Schema:
    """Build the manual setup / reconfigure form schema."""
    return vol.Schema(
        {
            vol.Required(CONF_HOST, default=host): str,
            vol.Optional(CONF_PORT, default=port): _PORT_VALIDATOR,
            vol.Optional(CONF_NAME, default=name): str,
            vol.Optional(CONF_MAK, description={"suggested_value": mak}): _MAK_SELECTOR,
        }
    )


def _friendly_model(raw_platform: str | None) -> str | None:
    """Map an mDNS platform string (e.g. 'tcd/Series4') to a readable model name."""
    if not raw_platform:
        return None
    return PLATFORM_MODELS.get(raw_platform, raw_platform)


class TivoConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for TiVo."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> TivoOptionsFlow:
        """Create the options flow for managing favorite channels."""
        return TivoOptionsFlow()

    def __init__(self) -> None:
        self._discovered: dict[str, Any] = {}
        self._mind_tsn: str | None = None

    async def _async_validate_endpoint(
        self, host: str, port: int
    ) -> dict[str, str]:
        """Probe port 31339 and return a form errors dict (empty on success)."""
        try:
            await validate_connection(host, port)
        except TivoBusyError:
            return {"base": "device_busy"}
        except TivoConnectionError:
            return {"base": "cannot_connect"}
        except Exception:
            _LOGGER.exception("Unexpected error connecting to TiVo at %s:%s", host, port)
            return {"base": "unknown"}
        return {}

    async def _async_validate_mak(self, host: str, mak: str) -> dict[str, str]:
        """Probe port 1502 Mind WebSocket with a MAK (callers skip it when blank).

        On success, the box's TSN (from its Mind bodyId) is kept in self._mind_tsn.
        """
        self._mind_tsn = None
        try:
            body_id = await validate_mind_connection(
                async_get_clientsession(self.hass), host, mak
            )
        except TivoMindAuthError:
            return {CONF_MAK: "invalid_mak"}
        except TivoMindUnsupportedError:
            return {CONF_MAK: "mind_unsupported"}
        except TivoMindConnectionError:
            return {CONF_MAK: "mind_cannot_connect"}
        except Exception:
            _LOGGER.exception("Unexpected error validating Mind WS at %s", host)
            return {"base": "unknown"}
        self._mind_tsn = tsn_from_body_id(body_id)
        return {}

    def _async_update_and_abort(
        self,
        entry: ConfigEntry,
        *,
        reason: str,
        title: str | None = None,
        data: dict[str, Any] | None = None,
        unique_id: str | None = None,
    ) -> ConfigFlowResult:
        """Update an entry and make sure it reloads exactly once.

        A real change goes through the entry's update listener. An unchanged update
        (e.g. reauth re-entering the same MAK after a transient rejection, which
        left the Mind client stopped) never calls listeners, so schedule the reload
        directly, as HA's own async_update_reload_and_abort does by default.
        """
        kwargs: dict[str, Any] = {}
        if title is not None:
            kwargs["title"] = title
        if data is not None:
            kwargs["data"] = data
        if unique_id is not None:
            kwargs["unique_id"] = unique_id
        changed = self.hass.config_entries.async_update_entry(entry, **kwargs)
        if not changed or not entry.update_listeners:
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_abort(reason=reason)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle manual setup by host and port."""
        errors: dict[str, str] = {}

        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            port = int(user_input.get(CONF_PORT, DEFAULT_PORT))
            name = user_input.get(CONF_NAME, "").strip() or DEFAULT_NAME
            mak = str(user_input.get(CONF_MAK, "")).strip()

            self._async_abort_entries_match({CONF_HOST: host, CONF_PORT: port})
            errors = await self._async_validate_endpoint(host, port)
            if not errors and mak:
                errors = await self._async_validate_mak(host, mak)
            if not errors:
                entry_data: dict[str, Any] = {CONF_HOST: host, CONF_PORT: port}
                if mak:
                    entry_data[CONF_MAK] = mak
                # With a MAK we know the TSN, the same ID Zeroconf uses, so a
                # later discovery matches this entry and follows IP changes.
                if self._mind_tsn:
                    await self.async_set_unique_id(self._mind_tsn)
                    self._abort_if_unique_id_configured()
                    entry_data[CONF_TSN] = self._mind_tsn
                return self.async_create_entry(
                    title=name,
                    data=entry_data,
                )

            return self.async_show_form(
                step_id="user",
                data_schema=_user_schema(host=host, port=port, name=name, mak=mak),
                errors=errors,
            )

        return self.async_show_form(
            step_id="user",
            data_schema=_user_schema(),
            errors=errors,
        )

    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        """Handle Zeroconf discovery of _tivo-remote._tcp.local."""
        host = discovery_info.host
        port = discovery_info.port or DEFAULT_PORT
        props = discovery_info.properties or {}

        tsn = str(props.get("TSN") or props.get("tsn") or "").strip() or None
        raw_platform = str(props.get("platform") or "").strip() or None
        model = _friendly_model(raw_platform)
        sw_version = str(props.get("swversion") or "").strip() or None

        suffix = f".{discovery_info.type}"
        raw_name = discovery_info.name
        name = raw_name.removesuffix(suffix).strip() if raw_name else ""
        if not name:
            name = DEFAULT_NAME

        data: dict[str, Any] = {CONF_HOST: host, CONF_PORT: port}
        if tsn:
            data[CONF_TSN] = tsn
        if model:
            data[CONF_MODEL] = model
        if sw_version:
            data[CONF_SW_VERSION] = sw_version

        if tsn:
            await self.async_set_unique_id(tsn)
            self._abort_if_unique_id_configured(updates=data)
            # A box added by address without a MAK has no unique ID yet; it
            # takes the TSN from this discovery.
            for entry in self._async_current_entries(include_ignore=False):
                if (
                    entry.unique_id is None
                    and entry.data.get(CONF_HOST) == host
                    and entry.data.get(CONF_PORT, DEFAULT_PORT) == port
                ):
                    async_adopt_tsn(self.hass, entry, tsn, data, self.flow_id)
                    return self.async_abort(reason="already_configured")

        # Avoid prompting for a box that was already added manually without a TSN.
        self._async_abort_entries_match({CONF_HOST: host, CONF_PORT: port})

        self._discovered = {"name": name, "data": data}
        self.context["title_placeholders"] = {"name": name, "host": host}
        return await self.async_step_zeroconf_confirm()

    async def async_step_zeroconf_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm adding a Zeroconf-discovered TiVo."""
        errors: dict[str, str] = {}
        data: dict[str, Any] = dict(self._discovered["data"])
        default_name: str = self._discovered["name"]
        host: str = data[CONF_HOST]
        port: int = data[CONF_PORT]
        mak = ""

        if user_input is not None:
            # The box may have been configured since this card appeared (e.g. an
            # entry added by hostname learned its TSN); don't probe its busy port.
            if self.unique_id is not None:
                self._abort_if_unique_id_configured()
            name = user_input.get(CONF_NAME, "").strip() or default_name
            mak = str(user_input.get(CONF_MAK, "")).strip()
            errors = await self._async_validate_endpoint(host, port)
            if not errors and mak:
                errors = await self._async_validate_mak(host, mak)
            if not errors:
                if mak:
                    data[CONF_MAK] = mak
                return self.async_create_entry(title=name, data=data)
            default_name = name

        return self.async_show_form(
            step_id="zeroconf_confirm",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_NAME, default=default_name): str,
                    vol.Optional(
                        CONF_MAK, description={"suggested_value": mak}
                    ): _MAK_SELECTOR,
                }
            ),
            description_placeholders={
                "name": default_name,
                "host": host,
                "port": str(port),
                "model": data.get(CONF_MODEL) or "TiVo DVR",
            },
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Update host, port, name, or MAK without losing favorites or history."""
        entry = self._get_reconfigure_entry()
        current_host: str = entry.data[CONF_HOST]
        current_port: int = entry.data.get(CONF_PORT, DEFAULT_PORT)
        current_name: str = entry.title
        current_mak: str = str(entry.data.get(CONF_MAK, ""))
        errors: dict[str, str] = {}

        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            port = int(user_input.get(CONF_PORT, DEFAULT_PORT))
            name = user_input.get(CONF_NAME, "").strip() or current_name
            mak = str(user_input.get(CONF_MAK, "")).strip()

            for other in self._async_current_entries():
                if (
                    other.entry_id != entry.entry_id
                    and other.data.get(CONF_HOST) == host
                    and other.data.get(CONF_PORT, DEFAULT_PORT) == port
                ):
                    return self.async_abort(reason="already_configured")

            # Do not probe our own active port-31339 slot (single-client box would
            # reject the second socket with immediate EOF).
            same_endpoint = host == current_host and port == current_port
            already_connected = (
                entry.state is ConfigEntryState.LOADED
                and entry.runtime_data.client.connected
            )
            if not (same_endpoint and already_connected):
                errors = await self._async_validate_endpoint(host, port)

            if not errors and mak:
                errors = await self._async_validate_mak(host, mak)

            if not errors:
                new_data = dict(entry.data)
                new_data[CONF_HOST] = host
                new_data[CONF_PORT] = port
                if mak:
                    new_data[CONF_MAK] = mak
                else:
                    new_data.pop(CONF_MAK, None)
                # An entry added by address without one takes the TSN the MAK revealed.
                unique_id: str | None = None
                if self._mind_tsn and entry.unique_id is None:
                    if self.hass.config_entries.async_entry_for_domain_unique_id(
                        DOMAIN, self._mind_tsn
                    ):
                        return self.async_abort(reason="already_configured")
                    unique_id = self._mind_tsn
                    new_data[CONF_TSN] = self._mind_tsn
                result = self._async_update_and_abort(
                    entry,
                    reason="reconfigure_successful",
                    title=name,
                    data=new_data,
                    unique_id=unique_id,
                )
                if unique_id is not None:
                    async_abort_discovery_flows(self.hass, unique_id)
                return result

            return self.async_show_form(
                step_id="reconfigure",
                data_schema=_user_schema(host=host, port=port, name=name, mak=mak),
                errors=errors,
            )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_user_schema(
                host=current_host,
                port=current_port,
                name=current_name,
                mak=current_mak,
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Handle reauthentication when the TiVo rejects the Media Access Key."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Prompt for an updated Media Access Key (or blank to disable Mind WS)."""
        entry = self._get_reauth_entry()
        host: str = entry.data[CONF_HOST]
        errors: dict[str, str] = {}

        if user_input is not None:
            mak = str(user_input.get(CONF_MAK, "")).strip()
            if mak:
                errors = await self._async_validate_mak(host, mak)
            if not errors:
                new_data = dict(entry.data)
                if mak:
                    new_data[CONF_MAK] = mak
                else:
                    new_data.pop(CONF_MAK, None)
                return self._async_update_and_abort(
                    entry,
                    reason="reauth_successful",
                    data=new_data,
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_MAK, description={"suggested_value": ""}
                    ): _MAK_SELECTOR,
                }
            ),
            description_placeholders={"name": entry.title, "host": host},
            errors=errors,
        )


def _favorite_form_schema(
    *,
    name: str = "",
    channel: str = "",
    logo: str = "",
    include_add_another: bool = False,
    continuing: bool = False,
) -> vol.Schema:
    """Build the add/edit favorite form schema (suggested_value allows clearing logo).

    The follow-up form after "Add another" makes name and channel optional, so it
    can be submitted blank to save the session's favorites and finish.
    """
    key = vol.Optional if continuing else vol.Required
    fields: dict[Any, Any] = {
        key(CONF_FAVORITE_NAME, description={"suggested_value": name}): str,
        key(CONF_FAVORITE_CHANNEL, description={"suggested_value": channel}): str,
        vol.Optional(CONF_FAVORITE_LOGO, description={"suggested_value": logo}): str,
    }
    if include_add_another or continuing:
        fields[vol.Optional("add_another", default=continuing)] = bool
    return vol.Schema(fields)


def _validate_favorite_input(
    user_input: dict[str, Any],
    *,
    current_logo: str = "",
) -> tuple[str, str, str, dict[str, str]]:
    """Validate favorite form fields and return (name, channel, logo, errors).

    current_logo is the logo being edited, accepted unchanged even if it's http://.
    """
    errors: dict[str, str] = {}
    name = str(user_input.get(CONF_FAVORITE_NAME, "")).strip()
    raw_channel = str(user_input.get(CONF_FAVORITE_CHANNEL, "")).strip()
    raw_logo = str(user_input.get(CONF_FAVORITE_LOGO, "")).strip()

    if not name:
        errors[CONF_FAVORITE_NAME] = "empty_name"

    channel = raw_channel
    try:
        channel = normalize_channel(raw_channel)
    except ValueError:
        errors[CONF_FAVORITE_CHANNEL] = "invalid_channel"

    logo = raw_logo
    try:
        logo = validate_logo(raw_logo)
    except ValueError:
        errors[CONF_FAVORITE_LOGO] = "invalid_logo"
    else:
        # Browsers block or upgrade http:// images on an HTTPS dashboard (e.g.
        # remote access). Saved favorites with http:// logos still load, since
        # dropping them would delete their buttons.
        if logo.lower().startswith("http://") and logo != current_logo:
            errors[CONF_FAVORITE_LOGO] = "insecure_logo"

    return name, channel, logo, errors


class TivoOptionsFlow(OptionsFlow):
    """Manage favorite channels for a TiVo config entry."""

    def __init__(self) -> None:
        self._favorites: list[Favorite] | None = None
        self._editing_id: str | None = None
        self._importable_channels: dict[str, MindChannel] = {}
        self._logo_matches: dict[str, LogoMatch] = {}
        self._added_count = 0

    def _mind_client(self) -> TivoMindClient | None:
        """Return the connected Mind WS client if available on this entry."""
        if self.config_entry.state is not ConfigEntryState.LOADED:
            return None
        mind = self.config_entry.runtime_data.mind_client
        return mind if mind is not None and mind.connected else None

    def _load_favorites(self) -> list[Favorite]:
        """Return the mutable working list of favorites for this flow session."""
        if self._favorites is None:
            self._favorites = parse_favorites(self.config_entry.options)
        return self._favorites

    def _save_favorites(self, favorites: list[Favorite]) -> ConfigFlowResult:
        """Persist updated favorites into entry.options and reload the entry."""
        new_options = dict(self.config_entry.options)
        new_options[CONF_FAVORITES] = [fav.to_dict() for fav in favorites]
        return self.async_create_entry(data=new_options)

    def _favorite_select_options(self, favorites: list[Favorite]) -> list[SelectOptionDict]:
        """Build SelectSelector options for edit/remove dropdowns."""
        return [
            SelectOptionDict(value=fav.id, label=f"{fav.name} ({fav.channel})")
            for fav in favorites
        ]

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the favorites management menu, or jump straight to add when empty."""
        favorites = self._load_favorites()
        has_mind = self._mind_client() is not None
        if not favorites and not has_mind:
            return await self.async_step_add_favorite()

        menu_options: list[str] = []
        if has_mind:
            menu_options.append("import_channels")
        menu_options.append("add_favorite")
        if any(not f.logo for f in favorites):
            menu_options.append("fetch_logos")
        if favorites:
            menu_options.extend(["edit_favorite", "remove_favorite"])

        return self.async_show_menu(
            step_id="init",
            menu_options=menu_options,
            description_placeholders={"count": str(len(favorites))},
        )

    async def async_step_import_channels(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Import one or more received channels discovered via Mind WS channelSearch."""
        favorites = self._load_favorites()

        # A submitted selection only needs the channels cached when the form was
        # shown, so a Mind disconnect in between doesn't lose it.
        if user_input is not None:
            selected = user_input.get("channels", [])
            existing = {f.channel for f in favorites}
            for ch_num in selected:
                ch = self._importable_channels.get(str(ch_num))
                if ch is None or ch.channel in existing:
                    continue
                favorites.append(
                    Favorite(
                        id=uuid4().hex,
                        name=ch.call_sign,
                        channel=ch.channel,
                        logo="",
                    )
                )
                existing.add(ch.channel)
            return self._save_favorites(favorites)

        mind = self._mind_client()
        if mind is None:
            return self.async_abort(reason="mind_unavailable")
        try:
            channels = await mind.async_get_channels()
        except TivoMindError:
            return self.async_abort(reason="mind_unavailable")

        digital = [c for c in channels if c.is_digital] or channels
        existing = {f.channel for f in favorites}
        available = [c for c in digital if c.channel not in existing]
        if not available:
            return self.async_abort(reason="no_new_channels")

        def _ch_key(ch: MindChannel) -> tuple[int, int, int, str]:
            parts = ch.channel.split(".", 1)
            maj = int(parts[0]) if parts[0].isdigit() else 999999
            minor = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
            return (0 if ch.is_favorite else 1, maj, minor, ch.channel)

        available.sort(key=_ch_key)
        self._importable_channels = {ch.channel: ch for ch in available}
        options = [
            SelectOptionDict(
                value=ch.channel,
                label=(
                    f"{ch.channel} - {ch.call_sign} ({ch.affiliate})"
                    if ch.affiliate
                    else f"{ch.channel} - {ch.call_sign}"
                ),
            )
            for ch in available
        ]
        return self.async_show_form(
            step_id="import_channels",
            data_schema=vol.Schema(
                {
                    vol.Required("channels", default=[]): SelectSelector(
                        SelectSelectorConfig(
                            options=options,
                            multiple=True,
                            mode=SelectSelectorMode.LIST,
                        )
                    )
                }
            ),
        )

    async def async_step_fetch_logos(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Look up missing favorite channel logos on Wikimedia Commons and cache them locally."""
        favorites = self._load_favorites()
        session = async_get_clientsession(self.hass)

        if user_input is not None:
            selected = set(user_input.get("logos", []))
            updated: list[Favorite] = []
            for fav in favorites:
                match = self._logo_matches.get(fav.id)
                if fav.id in selected and match is not None:
                    local_url = await async_download_logo(self.hass, session, match)
                    if local_url:
                        updated.append(
                            Favorite(
                                id=fav.id,
                                name=fav.name,
                                channel=fav.channel,
                                logo=local_url,
                            )
                        )
                        continue
                updated.append(fav)
            return self._save_favorites(updated)

        mind_channels: dict[str, MindChannel] = {}
        mind = self._mind_client()
        if mind is not None:
            try:
                mind_channels = {ch.channel: ch for ch in await mind.async_get_channels()}
            except TivoMindError:
                mind_channels = {}

        matches = await async_find_logos(session, favorites, mind_channels)
        if not matches:
            return self.async_abort(reason="no_logos_found")

        self._logo_matches = {m.favorite_id: m for m in matches}
        options = [
            SelectOptionDict(
                value=m.favorite_id,
                label=f"{m.favorite_name} ({m.channel}) -> {m.source_label} ({m.filename})",
            )
            for m in matches
        ]
        return self.async_show_form(
            step_id="fetch_logos",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "logos", default=[m.favorite_id for m in matches]
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=options,
                            multiple=True,
                            mode=SelectSelectorMode.LIST,
                        )
                    )
                }
            ),
        )

    async def async_step_add_favorite(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add one or more favorite channels."""
        favorites = self._load_favorites()

        if user_input is not None:
            name, channel, logo, errors = _validate_favorite_input(user_input)
            if not errors:
                favorites.append(
                    Favorite(id=uuid4().hex, name=name, channel=channel, logo=logo)
                )
                if user_input.get("add_another"):
                    self._added_count += 1
                    return self._show_add_another_form()
                return self._save_favorites(favorites)

            return self.async_show_form(
                step_id="add_favorite",
                data_schema=_favorite_form_schema(
                    name=str(user_input.get(CONF_FAVORITE_NAME, "")),
                    channel=str(user_input.get(CONF_FAVORITE_CHANNEL, "")),
                    logo=str(user_input.get(CONF_FAVORITE_LOGO, "")),
                    include_add_another=True,
                ),
                errors=errors,
            )

        return self.async_show_form(
            step_id="add_favorite",
            data_schema=_favorite_form_schema(include_add_another=True),
        )

    def _show_add_another_form(
        self,
        user_input: dict[str, Any] | None = None,
        errors: dict[str, str] | None = None,
    ) -> ConfigFlowResult:
        values = user_input or {}
        return self.async_show_form(
            step_id="add_another_favorite",
            data_schema=_favorite_form_schema(
                name=str(values.get(CONF_FAVORITE_NAME, "")),
                channel=str(values.get(CONF_FAVORITE_CHANNEL, "")),
                logo=str(values.get(CONF_FAVORITE_LOGO, "")),
                continuing=True,
            ),
            description_placeholders={"count": str(self._added_count)},
            errors=errors or {},
        )

    async def async_step_add_another_favorite(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Keep adding favorites; a blank name and channel saves and finishes."""
        favorites = self._load_favorites()
        if user_input is None:
            return self._show_add_another_form()

        if not any(
            str(user_input.get(field, "")).strip()
            for field in (CONF_FAVORITE_NAME, CONF_FAVORITE_CHANNEL, CONF_FAVORITE_LOGO)
        ):
            return self._save_favorites(favorites)

        name, channel, logo, errors = _validate_favorite_input(user_input)
        if errors:
            return self._show_add_another_form(user_input, errors)

        favorites.append(Favorite(id=uuid4().hex, name=name, channel=channel, logo=logo))
        self._added_count += 1
        if user_input.get("add_another"):
            return self._show_add_another_form()
        return self._save_favorites(favorites)

    async def async_step_edit_favorite(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose which favorite channel to edit."""
        favorites = self._load_favorites()
        if not favorites:
            return await self.async_step_init()

        if user_input is not None:
            self._editing_id = str(user_input["favorite"])
            return await self.async_step_edit_favorite_details()

        return self.async_show_form(
            step_id="edit_favorite",
            data_schema=vol.Schema(
                {
                    vol.Required("favorite"): SelectSelector(
                        SelectSelectorConfig(
                            options=self._favorite_select_options(favorites),
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    )
                }
            ),
        )

    async def async_step_edit_favorite_details(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit the selected favorite channel while keeping its stable entity ID."""
        favorites = self._load_favorites()
        current = next((f for f in favorites if f.id == self._editing_id), None)
        if current is None:
            return await self.async_step_init()

        if user_input is not None:
            name, channel, logo, errors = _validate_favorite_input(
                user_input, current_logo=current.logo
            )
            if not errors:
                updated = [
                    Favorite(id=f.id, name=name, channel=channel, logo=logo)
                    if f.id == current.id
                    else f
                    for f in favorites
                ]
                return self._save_favorites(updated)

            return self.async_show_form(
                step_id="edit_favorite_details",
                data_schema=_favorite_form_schema(
                    name=str(user_input.get(CONF_FAVORITE_NAME, "")),
                    channel=str(user_input.get(CONF_FAVORITE_CHANNEL, "")),
                    logo=str(user_input.get(CONF_FAVORITE_LOGO, "")),
                ),
                errors=errors,
            )

        return self.async_show_form(
            step_id="edit_favorite_details",
            data_schema=_favorite_form_schema(
                name=current.name,
                channel=current.channel,
                logo=current.logo,
            ),
        )

    async def async_step_remove_favorite(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Remove one or more favorite channels and clean up their button entities."""
        favorites = self._load_favorites()
        if not favorites:
            return await self.async_step_init()

        if user_input is not None:
            to_remove = set(user_input.get(CONF_FAVORITES, []))
            if to_remove:
                registry = er.async_get(self.hass)
                dev_id = device_identifier(self.config_entry)
                for fav_id in to_remove:
                    unique_id = favorite_button_unique_id(dev_id, fav_id)
                    entity_id = registry.async_get_entity_id(
                        Platform.BUTTON, DOMAIN, unique_id
                    )
                    if entity_id is not None:
                        registry.async_remove(entity_id)
                remaining = [f for f in favorites if f.id not in to_remove]
                return self._save_favorites(remaining)
            return self._save_favorites(favorites)

        return self.async_show_form(
            step_id="remove_favorite",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_FAVORITES, default=[]): SelectSelector(
                        SelectSelectorConfig(
                            options=self._favorite_select_options(favorites),
                            multiple=True,
                            mode=SelectSelectorMode.LIST,
                        )
                    )
                }
            ),
        )
