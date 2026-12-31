# TiVo

<!-- ha-marketplace:exclude-start -->
<img src="custom_components/tivo/brand/icon@2x.png" alt="TiVo" width="120">

[![HACS Default](https://img.shields.io/badge/HACS-Default-41BDF5.svg)](https://www.home-assistant.io/integrations/marketplace/)
[![Home Assistant 2025.4+](https://img.shields.io/badge/Home%20Assistant-2025.4%2B-blue.svg)](https://www.home-assistant.io)
[![Release](https://img.shields.io/github/v/release/eklundjon/ha-tivo)](https://github.com/eklundjon/ha-tivo/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
<!-- ha-marketplace:exclude-end -->

Local-only Home Assistant integration for TiVo DVRs over TiVo's TCP Network Remote Control protocol (port 31339), with optional Mind WebSocket enrichment (port 1502, MAK only, no client certificate). It keeps persistent push connections so channel, program, playback, and recording updates arrive directly from the box with no polling and no cloud EPG dependency. It ships with a peanut-style TiVo Remote dashboard card, a `remote` entity, a `media_player` entity (with live guide metadata, seeking, and My Shows / Live TV browsing when a MAK is provided), favorite-channel buttons, and DVR sensors.

**You need:**

- Home Assistant **2025.4** or later.
- A TiVo DVR on the same LAN with **Network Remote Control** enabled. On the box: *TiVo button → Settings & Messages → Settings → Network → View Network Details* (or *Remote, CableCARD, & Devices → Network Remote Control*), then turn **Allow Network Remote Control** on. On Virgin Media boxes it's *Home → Help and Settings → Settings → Devices → Network Remote Control → Allow network based remote controls* (per [openHAB's TiVo binding docs](https://www.openhab.org/addons/bindings/tivo/); not tested here). Without that setting, port 31339 refuses connections and `_tivo-remote._tcp` won't advertise.
- *(Optional)* Your 10-digit **Media Access Key (MAK)** (*TiVo button → Settings & Messages → Account & System Information → Media Access Key*) to enable port-1502 Mind WebSocket enrichment: live program titles, real play/pause state and seeking, My Shows / Live TV media browsing, disk-usage and recording sensors, and one-click OTA channel import for favorites. No `.p12` client certificate is required. Port 1502 is confirmed only on the Premiere so far (see [Supported hardware](#supported-hardware)); if your box doesn't offer it, setup says so, and the integration works without a MAK.
- A static IP or DHCP reservation helps until Home Assistant knows the box's TSN. Discovered entries, and manual entries set up with a MAK, know it from the start and follow IP changes automatically. A box added by address without a MAK picks up its TSN the first time Zeroconf sees it at that address, or when you add a MAK through **Reconfigure**, and follows IP changes from then on. Entities, names and history carry over when it does.

> **Already using another custom `tivo` integration (such as `BookCatKid/ha-tivo` or `groupwhere/homeassistant-tivo`)?** They install into the same `custom_components/tivo` domain, so only one can be installed at a time. Remove the existing integration and its config entry before installing this one.

## Supported hardware

Port 31339 (remote control) is the baseline and needs no MAK. Port 1502 (Mind WebSocket, with a MAK) adds the enrichment features, and which boxes offer it is still mostly unknown.

**Verified:**

| Model | Firmware | Tested by | Port 31339 | Port 1502 | Notes |
|---|---|---|---|---|---|
| TiVo Series 4 (Premiere) | `20.7.4d.RC15-746-2-746` | @eklundjon (December 2026) | Yes | Yes (`maxMindVersion` 25) | OTA (antenna), Zeroconf discovery |

**Expected, not yet tested:**

| Model | Port 31339 | Port 1502 | Why |
|---|---|---|---|
| TiVo Roamio (Series 5), Bolt (Series 6), Edge (Series 7) | Expected | Likely, unconfirmed | Same Network Remote Control Protocol v1.1 on port 31339. Port 1502 is the same Mind RPC the Premiere has; [kmttg](https://github.com/lart2150/kmttg) added a port-1502 mode in late 2026, and its only test capture is from a Bolt. |
| TiVo Series 3 (TiVo HD, Series3) | Expected | Not expected | Port 31339 as above. Mind RPC is Series 4 and later. |
| Virgin Media TiVo boxes | Expected | Unknown | Port 31339 as above, with Virgin's own menu path for the setting (see "You need" above). Channel formatting may differ. |

If you try one of these, a [device support report](https://github.com/eklundjon/ha-tivo/issues/new?template=device_support.yml) with a diagnostics download is how it moves into the Verified table, whether everything works or not.

<!-- ha-marketplace:exclude-start -->
## Installation

It's in the default catalog of the Marketplace (and of HACS before it), so you can find it by name. The badge opens it directly:

[![Open this repository in your Home Assistant instance.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=eklundjon&repository=ha-tivo&category=integration)

### Marketplace (Home Assistant 2026.11 and later)

Go to Settings → **Marketplace**, search for **TiVo**, open the one from `eklundjon/ha-tivo` and install it.

### HACS (Home Assistant before 2026.11)

Search HACS for **TiVo**, open the one from `eklundjon/ha-tivo` and click **Download**. When you update Home Assistant to 2026.11 or later, it moves to the Marketplace along with everything else HACS installed, and keeps getting updates.

### Manual

Copy `custom_components/tivo` from the [latest release](https://github.com/eklundjon/ha-tivo/releases) into your configuration's `custom_components/` directory.
<!-- ha-marketplace:exclude-end -->

## Configuration

Restart Home Assistant after installing, so the `brand/` icons show up on the integration page and the bundled card gets served.

TiVo DVRs with Network Remote Control enabled broadcast `_tivo-remote._tcp.local.` over mDNS and appear automatically under **Settings → Devices & services**. Click **Configure**, confirm or edit the box name, optionally enter your 10-digit **Media Access Key (MAK)** for port-1502 Mind WebSocket enrichment, and Home Assistant validates the connection and adds the device (capturing model, firmware version, and TSN).

To add a box manually instead:

1. Settings → Devices & services → **Add integration** → **TiVo**.
2. Enter the box's **Host** (IP or hostname), **Port** (default `31339`), **Name**, and optional **Media Access Key**.
3. Home Assistant probes port 31339 (and port 1502 if a MAK was provided) and adds the device.

To change the IP, port, display name, or MAK later (including adding or removing the MAK), use **Reconfigure** on the integration's entry. Favorites, entity IDs, and history stay intact.

## TiVo Remote card

The integration bundles a skeuomorphic peanut-style Lovelace card (`custom:tivo-remote-card`) with no separate download or build step. It registers itself automatically in storage-mode dashboards and appears in the card picker as **TiVo Remote** (and under "By entity" suggestions on Home Assistant 2026.6+).

Pick one TiVo `remote` entity in the visual editor, and the card automatically finds the sibling entities on the same device:

- **Status bar:** live channel number and matching favorite name/logo - plus the live show or playing recording title and `PAUSED` / `SLOW` / `FF` badges when Mind WebSocket enrichment is enabled - alongside `Standby` when the remote is off and a `REC` indicator when any tuner is recording.
- **Controls:** arched `Live TV` / `Info` / `TiVo` bubble / `Guide` / `My Shows` crown, continuous circular D-pad ring with satin gunmetal `Select` dome, `Clear` / `Last`, blue `CH ▲/▼` rocker, contoured red `Thumbs Down` / `REC` / green `Thumbs Up` in the waist, and the Premiere squircle trick-play cluster (`Play`, `Rewind`, circular muted-yellow `Pause`, `Fast Forward`, `Slow`) with `Replay` (8 s) and `Advance` (30 s). Wide cards (`≥ 510 px`) lay navigation and trick-play side-by-side; narrower cards stack them in classic vertical peanut order.
- **Favorites tray:** auto-populated from your configured favorite `button` entities, sorted numerically by channel, with channel logos (and hidden when no favorites are configured).

```yaml
type: custom:tivo-remote-card
entity: remote.living_room_tivo
show_header: true
show_favorites: true
```

In **YAML-mode** dashboards (where Home Assistant's resource list is read-only), add the module resource manually:

```yaml
lovelace:
  resources:
    - url: /tivo/tivo-remote-card.js
      type: module
```

If you already standardize on [Nerwyn/universal-remote-card](https://github.com/Nerwyn/universal-remote-card) for other devices, it also drives `remote.send_command` directly.

## Favorites (Options)

Open **Configure** on the TiVo entry to import, add, edit, or remove favorite channels. Each favorite stores a **Name**, a **Channel** string (supporting OTA `major.minor` subchannels like `7.1` as well as single numbers like `613`), and an optional **Logo** (`https://...` URL or `/local/...` path under `config/www/`). Plain `http://` URLs are refused, since browsers block them on HTTPS dashboards.

- **Import channels from TiVo** (when a MAK is configured): pulls your box's received OTA channel lineup via `channelSearch` (`7.1 - KTBCDT (Fox Affiliate)`, etc.) so you can check the channels you want in one pass, then edit names or fetch logos afterward.
- **Fetch missing channel logos (Wikimedia):** looks up favorites that don't yet have a logo via Wikidata (`P154`) and Wikimedia Commons (using station callsigns and TiVo affiliate names when available), shows the matched filenames for review, and downloads 256 px PNGs once into `config/.tivo_logos/` (served from `/tivo/logos/...`, cleaned up automatically if you remove the integration) so dashboards serve them locally with no hotlinking and without touching `config/www/`.
- Check **Add another favorite after this one** to enter several channels manually in one pass. Submit the next form with Name and Channel blank to save and finish.
- Editing a favorite preserves its entity ID and lets you clear or swap its logo.
- Removing favorites deletes their button entities from Home Assistant's entity registry on reload.
- Channel logos are user-supplied (nothing is bundled in this repo). [tv-logo/tv-logos](https://github.com/tv-logo/tv-logos) has 512 px dark-optimized PNGs for most US affiliates; check its license before redistributing.

## Entities

All entities attach to one TiVo device. Port-31339 entities go unavailable if port 31339 drops; port-1502 enrichment fails open so remote and favorite control never wait on Mind WebSocket.

### Remote (`remote.<name>`)

Sends arbitrary commands via `remote.send_command`, honoring `num_repeats` and `delay_secs`. Pass either a bare `IRCODE` name (`PLAY`, `PAUSE`, `UP`, `CHANNELUP`, `REPLAY`, `ADVANCE`, `RECORD`, `STANDBY`, ...) or an explicit protocol line (`IRCODE ...`, `KEYBOARD ...`, `TELEPORT TIVO|LIVETV|GUIDE|NOWPLAYING`, `SETCH 7.1`, `FORCECH 7.1`).

```yaml
action: remote.send_command
target:
  entity_id: remote.living_room_tivo
data:
  command:
    - TELEPORT GUIDE
    - DOWN
    - SELECT
  delay_secs: 0.4
```

`remote` exposes assumed-state discrete power (`remote.turn_on` / `remote.turn_off`, preserved across Home Assistant restarts):

- **`remote.turn_on`:** sends `IRCODE TIVO` to wake the box to TiVo Central (skipped when Mind WebSocket already confirms the box is awake).
- **`remote.turn_off`:** lands on TiVo Central via `IRCODE TIVO` (waiting for Mind WebSocket `idle`, up to 3 s, or a fixed 2 s without a MAK) and then sends `IRCODE STANDBY`. Because TiVo's `STANDBY` key is a toggle, normalizing through TiVo Central puts the box into standby reliably from any state (and scheduled recordings keep running in standby). The box occasionally drops the `STANDBY` press. With a MAK, `turn_off` waits for the box to leave TiVo Central (usually 2-3 s), sends `STANDBY` once more if it doesn't, and reports an error and stays `on` if that fails too. Without a MAK there's no way to tell, so it assumes the press worked.
- **Assumed state:** neither port 31339 nor port 1502 can distinguish standby from submenus like Settings (`loopset`), so a physical-remote standby isn't visible until the next `turn_off`. Wakes via our own wake-capable commands (`TIVO`, `LIVETV`, channel tunes), live `CH_STATUS` pushes, or Mind WebSocket `idle`/`liveCache`/`recording` transitions flip state back to `on`. Without a MAK, a wake from the physical remote shows up only once the channel changes, because the box sends `CH_STATUS` on a channel change, not on a wake.

### Media player (`media_player.<name>`)

Enabled by default when a **MAK** is configured (disabled by default on port-31339-only setups so users without a MAK opt in deliberately).

- **With MAK (port 1502):** true `playing` / `paused` / `idle` state, live show title and episode/description for both Live TV and My Shows recording playback, duration and playback position with scrubbing (`media_player.media_seek`), `TELEPORT` screens as `source_list` (`Live TV`, `TiVo`, `Guide`, `My Shows`), and native **Media Browser** (`Live TV (On Now)` with favorites first, plus `My Shows` folders and recordings launching directly via `uiNavigate`).
- **Without MAK (port 31339 only):** transport (`play`, `pause`, `next_track`, `previous_track`), `TELEPORT` sources, favorite logos, and channel tuning via `media_player.play_media` (reporting `playing` when a channel is active and `idle` otherwise).
- Intentionally exposes no volume or power features.

```yaml
action: media_player.play_media
target:
  entity_id: media_player.living_room_tivo
data:
  media_content_type: channel
  media_content_id: "7.1"
```

### Favorite buttons (`button.<name>_<favorite>`)

One momentary button per favorite configured in Options, with its logo as `entity_picture` (or `mdi:television-classic` when blank) and its normalized `channel` as an attribute. Pressing tunes via `SETCH` (formatting OTA subchannels as `SETCH 7 1` on the wire); if the box is in standby, a menu, or playing a recording (`CH_FAILED NO_LIVE`), the client sends `IRCODE LIVETV` and retries the tune until Live TV is ready.

### Sensors and binary sensor

- **Channel (`sensor.<name>_channel`):** normalized current channel from `CH_STATUS` (`7.1`, `613`), matching favorite `channel_name` and `entity_picture`, plus `program_title`, `program_subtitle`, `call_sign`, `playback_type`, and `playback_speed` when Mind WebSocket is active.
- **Recording (`binary_sensor.<name>_recording`):** with a MAK, reports whether Mind WebSocket sees any active recording across all tuners (catching background-tuner recordings too). TiVo Suggestions don't count: the box leaves them out of its in-progress list, so the sensor can be `off` while the front-panel recording light is on. Without a MAK, falls back to the `RECORDING` reason from the most recent `CH_STATUS` tune, which stays `on` until the next channel change even after the recording stops.
- **Disk usage (`sensor.<name>_disk_usage`, MAK only):** percentage of DVR storage used (`used_gb` / `total_gb` attributes). It's a diagnostic entity, so it's listed under Diagnostic on the device page and left off auto-generated dashboards.
- **Active recordings (`sensor.<name>_active_recordings`, MAK only):** live count across all tuners with titles, channels, and end times.
- **Scheduled recordings (`sensor.<name>_scheduled_recordings`, MAK only):** To-Do count with next upcoming recording title, channel, and start time.

## How it updates

The box pushes its updates. The only timed request is a 5-minute refresh of disk usage and the To-Do list.

- **Port 31339:** one persistent TCP connection. The box sends `CH_STATUS` on every channel change and says nothing otherwise (see Known limitations). A dropped connection reconnects with backoff from 2 s up to 60 s, and TCP keepalive catches a box that disappears without closing the socket.
- **Port 1502 (MAK only):** one persistent WebSocket with four push subscriptions: tuner state, what's on, playback (position and speed, throttled to one update a second by the box), and in-progress recordings. Disk usage and the To-Do list refresh every 5 minutes, and right after a recording starts or stops. Reconnects back off from 5 s up to 2 minutes.
- **Playback position:** written to the media player when the speed changes, on a seek, and otherwise every 5 minutes. The frontend extrapolates in between, so the progress bar moves without filling the recorder.
- **Artwork:** looked up from the box (`collectionSearch`) the first time a show comes up, cached for the session, and loaded through Home Assistant's image proxy.
- **Channel logos:** fetched only when you run **Fetch missing channel logos**.

## Automation examples

Put the box into standby at night (`remote.turn_off` lands on TiVo Central first, so it works from any screen):

```yaml
triggers:
  - trigger: time
    at: "01:00:00"
actions:
  - action: remote.turn_off
    target:
      entity_id: remote.living_room_tivo
```

Tune to a favorite on weekday mornings. A favorite button wakes the box from standby on its own:

```yaml
triggers:
  - trigger: time
    at: "06:30:00"
conditions:
  - condition: time
    weekday: [mon, tue, wed, thu, fri]
actions:
  - action: button.press
    target:
      entity_id: button.living_room_tivo_ktbcdt
```

Get a notification when a recording starts (MAK only; TiVo Suggestions don't count):

```yaml
triggers:
  - trigger: state
    entity_id: binary_sensor.living_room_tivo_recording
    to: "on"
actions:
  - action: notify.notify
    data:
      message: >-
        TiVo is recording
        {{ state_attr('sensor.living_room_tivo_active_recordings', 'recordings')
           | map(attribute='title') | join(', ') }}
```

## Troubleshooting

- **"Network Remote Control is off" repair:** the box answered but refused port 31339, which it does when **Allow Network Remote Control** is off (see "You need" at the top for where the setting lives). Home Assistant raises the repair after about 90 seconds of refusals, so a box that's still booting doesn't trip it. It keeps retrying, reconnects once the setting is back on, and clears the repair on its own. An unreachable or unplugged box times out instead and doesn't raise this repair.
- **Diagnostics:** Settings → Devices & services → TiVo, then ⋮ on the entry → **Download diagnostics**. It starts with a `capabilities` summary (model, firmware, whether port 31339 and port 1502 answer, and the box's `maxMindVersion`), then device model/firmware, favorites options, port-31339 and Mind WebSocket state, and the last 50 raw port-31339 lines, with the host/IP, MAK, TSN, `body_id`, and unique ID redacted.
  Without a MAK, downloading diagnostics opens and closes a bare WebSocket to port 1502 (no MAK is sent) to see whether the box offers it.
- **"This TiVo doesn't offer the Mind service on port 1502":** the box answered on port 31339 but refused port 1502, or something other than the Mind WebSocket answered there. Leave the MAK blank. A [device support report](https://github.com/eklundjon/ha-tivo/issues/new?template=device_support.yml) with the model and firmware helps fill in the table above.
- **Debug log:**

  ```yaml
  logger:
    logs:
      custom_components.tivo: debug
  ```

- **Bugs:** use the [bug report form](https://github.com/eklundjon/ha-tivo/issues/new?template=bug_report.yml) and attach the diagnostics file.

## Known limitations

- **Single TCP client on port 31339:** port 31339 accepts one controller at a time - a second connection gets an immediate EOF while the first stays open, and the Premiere needs ~100 ms after close before freeing the slot (the client retries transient busy-EOF briefly on start/reload). Port 1502 (Mind WebSocket) accepts multiple concurrent clients.
- **No network volume or discrete power state:** TiVo passes volume to the TV or AVR over IR only, and `STANDBY` is an IR toggle rather than discrete power state (`bodyConfigSearch.state` remains `"active"` in standby).
- **No cloud EPG:** guide data comes purely from the TiVo's local guide cache over port 1502 when a MAK is configured; Zap2It/Schedules Direct lookups are intentionally out of scope.
- **Non-Live-TV silence (without MAK):** connecting on port 31339 alone while the box is in TiVo Central, Standby, or recording playback succeeds silently with no `CH_STATUS` until Live TV is entered.
- **On-screen modals:** prompts like the end-of-recording delete dialog can temporarily block port-31339 control until dismissed or timed out.

## Removing the integration

1. Settings → Devices & services → TiVo, then ⋮ on each entry → **Delete**. That removes the device, its entities and favorite buttons. Deleting the last entry also deletes the logo cache (`config/.tivo_logos/`) and the card's dashboard resource.
2. Remove any `custom:tivo-remote-card` cards from your dashboards; they show an error once the card is gone.
3. Uninstall it from the Marketplace or HACS (or delete `custom_components/tivo`), then restart Home Assistant.

Left alone: the TiVo's **Network Remote Control** setting (turn it off if nothing else uses it) and any logos you put under `config/www/` yourself.

## Related projects

- [BookCatKid/ha-tivo](https://github.com/BookCatKid/ha-tivo): port-31339 config-flow integration with Zap2It cloud artwork; shares the `tivo` domain.
- [groupwhere/homeassistant-tivo](https://github.com/groupwhere/homeassistant-tivo): archived YAML-era integration (HA 0.92 era); shares the `tivo` domain.
- [wmcbrine/tivoremote](https://github.com/wmcbrine/tivoremote): standalone Python reference client for the port-31339 protocol.

## Contributing

Bug reports, device reports, and pull requests are welcome. Open an issue before starting anything larger than a small fix.

<!-- ha-marketplace:exclude-start -->
[docs/PLAN.md](docs/PLAN.md) covers architecture and ADRs; [docs/LOCAL_APIS.md](docs/LOCAL_APIS.md) documents the empirically verified port-1502 Mind WebSocket and port-443 TiVoConnect protocols. The read-only bench probes in `scripts/` (`probe_tivo.py`, `probe_mind_ws.py`, `probe_tivoconnect.py`) can be used against a live box.

The two jobs use different test packages: pytest-homeassistant for HA latest (it needs Python 3.14.2 or later) and pytest-homeassistant-custom-component for the 2025.4 minimum. Keep them in separate venvs, since installing one on top of the other quietly swaps the Home Assistant version.

```bash
# HA latest (Python 3.14.2+)
python3.14 -m venv .venv
.venv/bin/python -m pip install -r requirements_ha_latest.txt -r requirements_test.txt
.venv/bin/ruff check .
.venv/bin/pytest

# HA 2025.4 minimum (Python 3.13)
python3.13 -m venv .venv-min
.venv-min/bin/python -m pip install pytest-homeassistant-custom-component==0.13.236 -r requirements_test.txt
.venv-min/bin/pytest

# Bundled card JS tests (Node 24+)
node --test "tests/js/*.test.mjs"
```
<!-- ha-marketplace:exclude-end -->

## License

[MIT](https://github.com/eklundjon/ha-tivo/blob/main/LICENSE)
