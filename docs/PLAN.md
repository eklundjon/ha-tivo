# ha-tivo - Plan and Build Context

Home Assistant custom integration for controlling a **TiVo Series 4 (Premiere)** DVR over its local network interfaces. It's built for an occasional-use OTA (antenna) box, without any cloud EPG dependency.

## Working agreement

- **Validate before mutating.** Probe state before taking an action. The config flow tests the TCP connection before creating an entry; note the non-Live-TV `CH_STATUS` caveat in [Port 31339 protocol](#port-31339-protocol).
- **Reasoning before conclusions.** In PRs and code comments, explain *why* a choice was made, not just what it does.
- **One feature or fix per commit, one step at a time.** Each Phase 1 step below is sized as an independently reviewable commit/PR.
- **Local and cloud-independent.** Everything in the core talks directly to the TiVo on the LAN. Schedules Direct and Zap2It are out of scope (ADR-006).
- **Control never waits on enrichment.** Optional metadata layers fail open and never block remote or channel control (ADR-008).

**Dev environment:** macOS, local Home Assistant instance at `~/ha-work` (symlink `custom_components/tivo` into `~/ha-work/config/custom_components/tivo`), Python 3.14 for HA latest (`requirements_ha_latest.txt`) and Python 3.13 for the HA 2025.4 minimum test venv. CI runs via `eklundjon/ha-workflows@v1.1.0` (`test.yml` and `release.yml`), plus local HACS and hassfest checks.

**Repo name and domain:** repo `eklundjon/ha-tivo`, integration domain `tivo`, minimum Home Assistant **2025.4** (`hacs.json` `"homeassistant": "2025.4.0"`). `tivo` is unused in HA Core; it would only collide with another custom `tivo` integration installed at the same time (call that out in the README).

---

## Goal and scope

Control a **TiVo Series 4 (Premiere)** over the LAN for **OTA (antenna)** TV. Because the Premiere has a built-in ATSC tuner, there's no CableCARD and no cable-lineup-matching problem - OTA channels are the local market's `major.minor` numbers (e.g. `7.1`).

**Phase 1 deliverable (shipped):** a `remote` entity, a manual favorites list (name / channel / logo) exposed as `button` entities with channel logos, Zeroconf discovery + reconfigure flow, `diagnostics.py`, channel `sensor` + recording `binary_sensor` from `CH_STATUS`, a bundled `custom:tivo-remote-card` Lovelace card, and an optional `media_player` entity (disabled by default) with channel-logo artwork. Nothing in Phase 1 depends on external services or on Mind RPC.

**Future (Phase 2+):** optional local live-guide enrichment over Mind RPC or recordings over TiVoConnect (see [Future avenues](#future-avenues)).

### Why from scratch

Five prior community integrations exist; none is a clean fork base, though one is worth reading for reference:

- **BookCatKid/ha-tivo** - closest modern prior art. Config flow, HACS-installable, Zeroconf discovery, `media_player`, and a `tivo.send_command` service over port 31339. Worth reading as a wiring sanity-check, not forking: very few commits and no releases or Series 4 testing; its artwork/EPG path depends on Zap2It over the internet (rejected by ADR-006); and its command list includes `VOLUMEUP`/`VOLUMEDOWN`/`MUTE`, which the protocol doesn't expose.
- **groupwhere/homeassistant-tivo** - archived 2023, last meaningfully updated for HA 0.92 (2019). Good `media_player` entity model and useful protocol notes, but YAML-only and predates modern async and `MediaPlayerEntityFeature` APIs, plus a fragile Zap2It artwork dependency.
- **Timman70/hass-tivo** - config-flow setup, but models momentary remote keys as `switch` entities (semantic mismatch - a keypress isn't persistent on/off state), no releases.
- **bertbert72/HomeAssistant_VirginTivo** - UK Virgin Media-specific, YAML-era, not applicable to a US OTA box.
- **merdely/ha-tivo** - shell scripts and YAML glue (`shell_command` / `intent_script`) for DialogFlow. Not an integration; only useful takeaway is confirming `IRCODE RECORD` works as a one-shot "record what's on now."

All of them use the same port-31339 primitives (`SETCH`/`IRCODE`/`TELEPORT`). None uses Mind RPC.

### Platform status

Xperi discontinued TiVo hardware in October 2025. That means the protocols are effectively frozen (no firmware churn, and the Mind RPC cert situation won't move further), and there's no active upstream community to lean on. Treat this as a self-maintained integration, while still shipping the README, diagnostics, and issue templates a stranger needs (see `ha-integration-repo` conventions).

---

## Local interfaces on a Series 4

| Interface | Port | Transport / Auth | Gives you | Status here |
|---|---|---|---|---|
| **TCP Remote Protocol** | 31339 | Raw TCP, no auth (enable "Allow Network Remote Control" on box) | Remote keypresses, channel tune, screen teleport, channel + recording-state push | **Phase 1 core.** Officially documented (Crestron partnership). Simple and stable. |
| **Mind WebSocket** | 1502 | Plain LAN WebSocket (`com.tivo.mindrpc.2`), **MAK only** (`bodyAuthenticate`) | Live guide/EPG, playback state (`playing`/`paused`/position/seek), active recording ID on screen, both tuners, My Shows/To-Do, disk usage, scheduling, playback launch | **Phase 2 target (verified live).** Same `MRPC/2` protocol as 1413 with no `.p12` cert. See [LOCAL_APIS.md](LOCAL_APIS.md). |
| **TiVoConnect / NowPlaying** | 443 (HTTPS) | Digest auth: user `tivo`, password = MAK (needs `@SECLEVEL=0` on OpenSSL 3) | XML list of **recordings** with metadata | Verified, superseded by port 1502 for HA (slower, polling-only, no guide/playback state). |
| **Mind RPC (mTLS)** | 1413 | JSON over TLS, PKCS12 client cert + password + MAK | Same RPC layer as port 1502 | Fallback only if a model lacks port 1502; carries `.p12` cert expiration and distribution friction. |

---

## Port 31339 protocol

**Connection:** raw TCP to `<tivo-ip>:31339`. Despite the "telnet" nickname, it isn't telnet - it expects complete command lines, and telnet character-by-character negotiation breaks it. Enable on the box: *TiVo button → Settings & Messages → Settings → Network → View Network Details* (or *Remote, CableCARD, & Devices → Network Remote Control*), set **Allow Network Remote Control = Yes**.

**Framing (verified on Series 4, firmware `20.7.4d.RC15-746-2-746`):** bare `\r` (CR) both directions, no `\n`. Do not use `StreamReader.readline()`, which blocks waiting for `\n`; split on `\r` and strip optional `\n` defensively.

**Unsolicited status pushes:** on Live TV connect and on channel/tuner changes, the box pushes:

```text
CH_STATUS <channel> <status>
CH_STATUS <major> <minor> <status>
```

- Verified on Series 4: OTA subchannel `7.1` emits `CH_STATUS 0007 0001 LOCAL\r` (4-digit zero-padded major and minor, space-separated).
- `<status>` is `LOCAL` | `REMOTE` | `RECORDING` (tuner state, not "what you're watching"). `SETCH` produces `CH_STATUS ... REMOTE\r` (~0.1 s) followed by `CH_STATUS ... LOCAL\r` (~0.3–0.7 s).
- **Three-way connect behavior (verified):**
  - **Live TV:** `CH_STATUS ...` arrives within ~30–50 ms.
  - **Non-Live-TV (TiVo Central / menu):** TCP connects and stays open with silence (no bytes sent). Do not treat initial silence as failure.
  - **Busy (2nd client while port 31339 is held):** TCP accepts the handshake and immediately closes the second socket with `<EOF>` (+0.00 s) while keeping the first client alive. Connection validation must check for immediate EOF and report the box as busy.

**Commands (verified on Series 4):**

| Command | Effect |
|---|---|
| `IRCODE <button>` | Simulate a remote keypress (`UP`, `DOWN`, `LEFT`, `RIGHT`, `SELECT`, `PLAY`, `PAUSE`, `FORWARD`, `REVERSE`, `ADVANCE`, `REPLAY`, `CHANNELUP`, `CHANNELDOWN`, `GUIDE`, `TIVO`, `LIVETV`, `THUMBSUP`, `THUMBSDOWN`, `RECORD`, `STANDBY`, `NUM0`–`NUM9`, `ENTER`, `CLEAR`, etc.). Silent on success (side-effect `CH_STATUS` if channel changes); `INVALID_KEY\r` (+0.00 s) on bad key |
| `KEYBOARD <key>` | Keyboard/text entry. `INVALID_KEY\r` (+0.01 s) on bad key |
| `TELEPORT <screen>` | Jump to a UI screen: `TIVO`, `LIVETV`, `GUIDE`, `NOWPLAYING`. `TELEPORT LIVETV` replies `LIVETV_READY\r` (+0.00 s if already live, ~1.3 s from TiVo Central followed by `CH_STATUS`). Other screens are silent on success; empty `TELEPORT` replies `MISSING_TELEPORT_NAME\r`; unknown screen names are **silently ignored** (validate client-side) |
| `SETCH <channel>` | Tune channel; subchannels **must** be space-separated (`SETCH 7 1\r` works; `SETCH 7.1\r` returns `CH_FAILED MALFORMED_CHANNEL\r`). Returns `CH_FAILED NO_LIVE\r` (+0.01 s) outside Live TV, `CH_FAILED INVALID_CHANNEL\r` on unknown channel, or `CH_FAILED RECORDING <title>` if both tuners are recording |
| `FORCECH <channel>` | Force-tune regardless of state (cancels a recording without confirmation) |

**Responses / error codes:** `LIVETV_READY`, `CH_STATUS ...`, `MISSING_TELEPORT_NAME`, `CH_FAILED` (`MALFORMED_CHANNEL`, `INVALID_CHANNEL`, `NO_LIVE`, `RECORDING ...`), `INVALID_KEY`, `INVALID_COMMAND`, `COMMAND_TIMEOUT`.

**Known quirks:**
- **Single client:** confirmed - a second TCP client gets immediate `<EOF>` while the first stays connected, and the Premiere needs ~100 ms after a client closes before freeing the slot. Close the socket promptly in `async_unload_entry` and on `EVENT_HOMEASSISTANT_STOP`, retry transient busy-EOF briefly on `start()` (so config-flow validation → entry setup and reloads don't flake), and avoid opening a second probe connection to the same host during `reconfigure` while the active client holds port 31339.
- **Idle stability:** confirmed 65 s idle connection stays open with no `COMMAND_TIMEOUT` and answers `TELEPORT LIVETV` in +0.01 s. Still tolerate `COMMAND_TIMEOUT` as non-fatal (it fires on partial/unterminated input) and enable TCP `SO_KEEPALIVE` to detect dead peers.
- **Modal dialogs:** on-screen prompts (e.g. end-of-recording "delete?") block control until they time out.
- **No real power control:** TiVo DVRs are always on; `STANDBY` is an `IRCODE` toggle, not power state.
- **No network volume:** the box sends volume to the TV/AVR over IR only. Do not expose volume controls.

**mDNS / Zeroconf discovery (verified on Series 4):**
- `_tivo-remote._tcp.local.` (port `31339`) - instance name is the box name (e.g. `Hypnotoad._tivo-remote._tcp.local.`), TXT keys: `protocol=tivo-remote`, `TSN`, `platform=tcd/Series4`, `swversion=20.7.4d.RC15-746-2-746`. Matching this service type ensures Network Remote Control is enabled.
- `_tivo-device._tcp.local.` (port `80`) - also advertises `platformName=TiVo Premiere` and `services=_tivo-mindrpc._tcp,_tivo-remote._tcp`.
- `_tivo-videos._tcp.local.` (port `443`) and `_tivo-mindrpc._tcp.local.` (port `1413`, `mindversion=7/25`) are also present for future phases.

**Reference implementations:** `wmcbrine/tivoremote` and the official TiVo TCP Network Remote Control Protocol v1.1 PDF.

---

## Architecture and entity model

### Connection layer (`TivoClient`) and coordinator

Build `TivoClient` on plain `asyncio.open_connection` (not `serialx` - unlike Anthem/OPPO/Samsung, TiVo has no RS-232 port, so serial/RFC2217/ESPHome transports don't apply; ADR-009):

- Persistent TCP connection to port 31339 with reconnect/backoff.
- Reader task that handles `\r` / `\r\n` framing, parses unsolicited `CH_STATUS` (both 3-token and 4-token forms), and pushes state into a push-mode `DataUpdateCoordinator` (`update_interval=None`, calling `async_set_updated_data`).
- Single-flight command lock with response matching; tolerate `COMMAND_TIMEOUT`.
- Track recent protocol traffic / last raw `CH_STATUS` in memory for `diagnostics.py`.
- Surface connection state so entities mark themselves unavailable when disconnected, with `log-when-unavailable` suppression (log once on drop and once on recovery).
- Pure Python, unit-tested against fake asyncio streams.

Store `TivoRuntimeData(client, coordinator)` on typed `entry.runtime_data` (`type TivoConfigEntry = ConfigEntry[TivoRuntimeData]`), never `hass.data`.

### Entities

All entities share one `DeviceInfo` (identifiers `{(DOMAIN, unique_id)}`, `manufacturer="TiVo"`, plus `model`, `sw_version`, and `serial_number` when known from Zeroconf), set `_attr_has_entity_name = True`, and use `translation_key` backed by `strings.json` / `translations/en.json`.

- **`remote`** *(Phase 1)* - `async_send_command` relays explicit `IRCODE` / `KEYBOARD` / `TELEPORT` / `SETCH` / `FORCECH` commands as well as bare `IRCODE` tokens (respecting `num_repeats` and `delay_s`), raising translated `ServiceValidationError` / `HomeAssistantError` on invalid commands or connection failures. Because TiVo has no discrete power state, `is_on` reports `True` while connected (`None` when unavailable) and `turn_on`/`turn_off` are no-ops so dashboards and groups never accidentally toggle `STANDBY` (avoid `RemoteEntityFeature.ACTIVITY` since port 31339 doesn't report current screen after physical-remote presses).
- **`button` (per favorite)** *(Phase 1)* - press tunes the channel (`SETCH`, or `TELEPORT LIVETV` → `LIVETV_READY` → `SETCH` if needed). Set `_attr_entity_picture` from the favorite's `logo` so channel logos work on dashboards in Phase 1. Key `unique_id` on a stable favorite ID (e.g. UUID) so renaming a favorite doesn't create orphan entities.
- **`sensor` (current channel) + `binary_sensor` (recording)** *(Phase 1)* - direct projections of `CH_STATUS` via `CoordinatorEntity`.
- **`media_player`** *(implemented, disabled by default)* - transport via `IRCODE`, channel tuning via `async_play_media` (`MediaType.CHANNEL`, by number or favorite name), `source_list` = `TELEPORT` screens, artwork from the favorites logo map (`media_image_remotely_accessible = True`). No volume or power features. Disabled by default so users who prefer the bundled remote card and favorite buttons aren't cluttered with a partial `media_player`.
- **Bundled Lovelace card (`custom:tivo-remote-card`)** *(implemented)* - pure ES-module skeuomorphic peanut remote (`custom_components/tivo/www/tivo-remote-card.js`) registered via `StaticPathConfig` + `add_extra_js_url` + Lovelace storage resources (`card_resources.py`), auto-discovering sibling `sensor`, `binary_sensor`, and favorite `button` entities from a single `remote` entity. Tested with `node --test "tests/js/*.test.mjs"`.

Anti-pattern to avoid: never model momentary remote keys as `switch` entities.

### Config flow, discovery, reconfigure, and favorites options

- **Config flow (`user` + `zeroconf` + `reconfigure`):**
  - `user` step: `host` (required), `name` (optional default "TiVo"). Tests TCP connection before creating the entry.
  - `zeroconf` step: matches `_tivo-remote._tcp.local.`, uses `TSN` as `unique_id` (falling back to normalized host/MAC for manual setup if no TSN is available), updates `CONF_HOST` automatically if the IP changes (`_abort_if_unique_id_configured(updates=...)`), and captures `platform`/`swversion` for `DeviceInfo`.
  - `reconfigure` step: lets a user change `host` (or `name`) via `_get_reconfigure_entry()` and `async_update_reload_and_abort()` without losing favorites or entity history.
- **Options flow (`OptionsFlow` + update-listener reload):**
  - Uses `OptionsFlow` with `entry.add_update_listener` reload (rather than `OptionsFlowWithReload`, which wasn't in HA 2025.4, and rather than `ConfigSubentryFlow`, so every favorite button stays on the single TiVo device card; ADR-010). Do not pass `config_entry` to `__init__` or assign `self.config_entry` (removed in HA 2025.12).
  - Menu loop supporting **add**, **edit**, and **remove** for favorites. Each favorite is `{ id, name, channel, logo }`:
    - `id`: stable identifier used for the button's `unique_id`.
    - `channel`: string, not int (OTA `major.minor`, e.g. `"7.1"`).
    - `logo`: optional free-text URL (`https://...`) or local HA path (`/local/...`), validated as a plausible URL or `/local/` path.
  - On removal, explicitly delete the orphaned `button` entity from `entity_registry` so removed favorites don't linger as unavailable/restored entities.
  - The favorites list is one data structure with two consumers: Phase 1 favorite `button` entities (including their `entity_picture`) and Phase 2 `media_player` channel-logo lookup.

### Channel-number normalization

The box reports zero-padded channels (`0613`, and likely `0007 0001` for OTA subchannels), while favorites use `613` or `7.1`. Normalize both ingest (`CH_STATUS` → canonical string like `"613"` or `"7.1"`) and outbound formatting (canonical `"7.1"` → wire syntax confirmed on the box) in one pure, unit-tested helper module.

### Diagnostics and branding

- **`diagnostics.py`:** implement `async_get_config_entry_diagnostics` using `async_redact_data` for host/IP, TSN/serial, and MAC. Include device metadata, options (favorites), current coordinator state, and recent raw protocol lines so a diagnostics file from an untested TiVo model is enough to debug it.
- **`brand/`:** ship `custom_components/tivo/brand/{icon,icon@2x,dark_icon,dark_icon@2x}.png` for HA 2026.3+ local brand icons (do not submit to `home-assistant/brands`). Note in the README that a new `brand/` folder needs a Home Assistant restart to appear.

---

## Phase 1 plan

Ordered by dependency; each step is one commit/PR.

1. **Repo scaffold and CI.** `custom_components/tivo/` (`manifest.json`, `const.py`, `__init__.py` with typed `runtime_data` setup/unload, minimal `config_flow.py` stub, `strings.json` / `translations/en.json`), `hacs.json` (`2025.4.0`), `eklundjon/ha-workflows@v1.1.0` callers (`test.yaml`, `release.yaml`), local `hacs.yaml` and `hassfest.yaml`, `dependabot.yml`, `pyproject.toml` (ruff), `requirements_test.txt`, `requirements_ha_latest.txt`, `.python-version`, `.github/ISSUE_TEMPLATE/`, `LICENSE`, `README.md`, and baseline tests.
2. **Live-box probe + `TivoClient` connection/reader layer.** First run a small bench probe (`scripts/`) against the Premiere for mDNS records and port 31339 framing (`\r` vs `\n`, non-Live-TV `CH_STATUS`, OTA subchannel syntax). Then build `TivoClient` (persistent TCP, reader task, `CH_STATUS` parser, channel normalization helper, reconnect/backoff, `COMMAND_TIMEOUT` tolerance) with full fake-stream unit tests.
3. **Coordinator, config flow (`user` + `zeroconf` + `reconfigure`), and `diagnostics.py`.** Wire push-mode `DataUpdateCoordinator` into `async_setup_entry`, implement `user`, `zeroconf`, and `reconfigure` steps in `config_flow.py` (with TCP validation before creating an entry), populate `strings.json` / `translations/en.json`, and ship `diagnostics.py` with redaction tests.
4. **`remote` entity.** `async_send_command` → `IRCODE`/`KEYBOARD`/`TELEPORT`, translated exceptions, `DeviceInfo`, unit tests. First user-visible feature.
5. **Options flow (`OptionsFlow` + update-listener reload) for favorites.** Add/edit/remove favorites (`id`, `name`, `channel`, `logo`) persisted in `entry.options`, with entity-registry cleanup on removal.
6. **Favorite `button` entities.** Materialize one `button` per favorite with `_attr_entity_picture` from `logo`, pressing tunes via `SETCH` (with `TELEPORT LIVETV` handling if the probe shows it's needed).
7. **Channel `sensor` + recording `binary_sensor` (and `brand/` icons).** Projections of `CH_STATUS`, plus local brand icon assets.

**Phase 1 exit criteria:** add the integration via Zeroconf or manual host against the real Premiere, reconfigure its IP without losing state, fire any remote command, manage favorites with logos, tune to a favorite by pressing its button, and download redacted diagnostics - with the connection surviving idle periods and reflecting physical-remote channel changes.

---

## Future avenues (Series 4 specific)

See [LOCAL_APIS.md](LOCAL_APIS.md) for the full empirically verified protocol reference (port 1502 Mind WebSocket and port 443 TiVoConnect).

### Mind WebSocket (port 1502) - MAK-only local enrichment

Verified live on `20.7.4d.RC15-746-2-746`: port 1502 speaks `MRPC/2` over plain LAN WebSocket (`Sec-WebSocket-Protocol: com.tivo.mindrpc.2`, `SchemaVersion: 17`, `PartnerId 3787`) using **only the 10-digit MAK** (no `cdata.p12` client certificate, following `lart2150/kmttg`).

- Supports multi-client concurrent sessions alongside port 31339 and native push subscriptions (`ResponseCount: multiple`) for `tunerStateEventRegister` (both tuners + live guide `offer`), `whatsOnSearch` (`liveCache` vs. `recording` with `recordingId` vs. `loopset`/`idle`), `videoPlaybackInfoEventRegister` (real-time play/pause/trick-play `speed` and ms `position`), and `recordingSearch` (`inProgress`).
- Also supports `channelSearch` (received OTA lineup + callsigns + on-box favorites), `bodyConfigSearch` (disk usage %), `recordingFolderItemSearch` (fast My Shows browsing, ~0.04 s), `gridRowSearch` / `offerSearch`, `uiNavigate` (`x-tivo:classicui:playback`), `videoPlaybackPositionSet` (seeking), and `subscribe` / `recordingUpdate` / `unsubscribe`.
- Keep as an optional module/coordinator gated on an optional MAK so Phase 1 stays zero-auth and control never waits on enrichment (ADR-008).

### Recordings list (TiVoConnect NowPlaying XML, port 443)

Verified live (`GET https://<ip>/TiVoConnect?Command=QueryContainer&Container=/NowPlaying`, Digest auth `tivo`/MAK, TLS 1.2 with `DEFAULT:@SECLEVEL=0`). Works, but `Recurse=Yes` takes ~5 s on Series 4 with 942 TiVo Suggestions and offers no live guide, playback state, or playback launch. Superseded by port 1502 for Phase 2.

---

## References

- **Protocol:** Official *TiVo TCP Network Remote Control Protocol v1.1* PDF; TiVoCommunity "TiVo UI Control via Telnet - No Hacking Required!" thread; `wmcbrine/tivoremote`; [LOCAL_APIS.md](LOCAL_APIS.md).
- **Existing HA integrations (read, don't fork):** `BookCatKid/ha-tivo`, `groupwhere/homeassistant-tivo`, `Timman70/hass-tivo`, `bertbert72/HomeAssistant_VirginTivo`, `merdely/ha-tivo`.
- **Channel logos:** `tv-logo/tv-logos`.
- **Mind RPC / WebSocket:** `lart2150/kmttg` (`TiVoRPCLocalWS`, `WebSocketRPC`, `Remote`), `michaeluhl/libtivomind`, `arantius/TiVo-Commander`, arantius gist `1009602` (`mdns-tivo-forgery.py`).
- **HTTP recordings:** `Dan203/pytivo`.

---

## Open questions

- **Recording-state `CH_STATUS` details:** confirm exact `CH_STATUS ... RECORDING` behavior on port 31339 (and `CH_FAILED RECORDING <title>` if both tuners are busy).
- **Port 1502 model coverage and idle lifetime:** verify whether long-lived WebSocket subscriptions stay open overnight with pings, and note model coverage beyond Series 4 (`20.7.4d`) / Roamio / Bolt / Edge.

---

## Key decisions (ADRs)

- **ADR-001 - Build from scratch.** Prior integrations are stale, YAML-only, switch-based, UK-specific, or cloud-coupled. Use them for protocol and wiring reference only.
- **ADR-002 - Port 31339 for the core, not Mind RPC.** Documented, no certs/auth, stable. RPC is optional future enrichment only.
- **ADR-003 - `remote` + `button` + `sensor`/`binary_sensor` + optional `media_player` (disabled by default); never `switch` for momentary commands.**
- **ADR-004 - Persistent listening client pushing into a `DataUpdateCoordinator` (`update_interval=None`), not poll or connect-per-command.**
- **ADR-005 - `channel` is a string; normalize on ingest and format on send.** Required for OTA `major.minor` subchannels.
- **ADR-006 - No Schedules Direct or cloud EPG.** Local-only core; live now-playing, if ever added, comes from local Mind RPC.
- **ADR-007 - Don't bundle `tv-logos` assets.** User-supplied URLs or `/local/` paths only.
- **ADR-008 - Enrichment never gates control.** Optional metadata layers fail open.
- **ADR-009 - Plain `asyncio.open_connection`, not `serialx`.** TiVo exposes TCP only (no RS-232 port), so serial/RFC2217/ESPHome transports do not apply.
- **ADR-010 - `OptionsFlow` + update-listener reload over `ConfigSubentryFlow` for favorites.** Keeps all favorite buttons on the single TiVo device card (while staying compatible with HA 2025.4, which predates `OptionsFlowWithReload`); edit + explicit entity-registry cleanup handle lifecycle cleanly.
