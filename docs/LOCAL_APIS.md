# Local TiVo Network APIs (Series 4 / Premiere)

Empirical reference for the local network interfaces exposed by a TiVo Series 4 (Premiere) running OTA firmware `20.7.4d.RC15-746-2-746` (`mindversion=7/25`), verified live in December 2026. It should be useful for anyone extending `ha-tivo` past Phase 1 or debugging local TiVo automation without cloud dependencies.

*Note:* Everything below was confirmed directly against one Series 4 Premiere (OTA, 2 tuners). Roamio, Bolt, and Edge are expected to share the same protocols (unverified for port `1502`), though schema ceilings (`maxMindVersion`), tuner counts, and channel-number formatting vary by model and cable/Virgin lineup.

---

## Interface comparison

| Interface | Port | Auth | Concurrency | Latency | Push events | Best used for |
|---|---|---|---|---|---|---|
| **TCP Remote** | `31339` | None (enable in UI) | **Single client** (~100 ms release cooldown) | 0.01–0.05 s | `CH_STATUS` (foreground tuner only) | Direct channel tuning (`SETCH` / `FORCECH`), zero-auth IR/teleport control |
| **Mind WebSocket** | `1502` | **MAK only** (`bodyAuthenticate`) | **Multi-client** (verified 2+ concurrent) | 0.04–1.2 s | `tunerStateEventRegister`, `whatsOnSearch`, `videoPlaybackInfoEventRegister`, `recordingSearch` | Live EPG/now-playing, recording playback state + seeking, both tuners, My Shows/To-Do, disk usage, scheduling, launching recordings |
| **Mind RPC (mTLS)** | `1413` | MAK + TiVo-signed `.p12` client cert | Multi-client | Similar to 1502 | Same RPC layer as 1502 | Only needed if a model/firmware lacks port 1502; carries `.p12` cert expiration and distribution friction |
| **TiVoConnect** | `443` (HTTPS) | **MAK only** (HTTP Digest, user `tivo`) | Multi-client | 1.1 s top-level; ~5 s recursive (951 items) | None (polling only, `LastChangeDate` token) | Legacy XML listing and video download URLs; eclipsed by port 1502 for Home Assistant metadata |

Port `1502` is the headline finding here: on `20.7.4d`, it speaks the full local Mind RPC (`MRPC/2`) protocol over plain LAN WebSocket using **only the 10-digit MAK** - no `cdata.p12` client certificate, no OpenSSL 3 cipher workarounds, and no `PartnerId` blocks on guide or recording queries.

---

## Channel-number formatting across interfaces

The three interfaces disagree on how OTA subchannels are formatted. Normalize at every boundary:

| Context | Format for channel 7.1 | Example |
|---|---|---|
| `ha-tivo` canonical | `<major>.<minor>` | `7.1` |
| Port `31339` inbound (`CH_STATUS`) | 4-digit zero-padded, space-separated | `CH_STATUS 0007 0001 LOCAL` |
| Port `31339` outbound (`SETCH`/`FORCECH`) | Unpadded, space-separated | `SETCH 7 1` |
| Port `1502` Mind WS (`channelNumber`) | Hyphen-separated | `7-1` |
| Port `443` TiVoConnect (`SourceChannel`) | Hyphen-separated | `7-1` |

---

## Port 1502 - Local Mind WebSocket (`MRPC/2`)

### Transport and framing

- **URL:** `ws://<host>:1502/` (unencrypted WebSocket; intended for local LAN use).
- **Required subprotocol:** `Sec-WebSocket-Protocol: com.tivo.mindrpc.2`.
- **Concurrency:** verified two independent WebSocket clients authenticating and querying in parallel while Home Assistant also held port `31339` open. WebSocket `ping` frames are accepted cleanly.
- **Message framing:** each WebSocket text frame carries one `MRPC/2` message (binary frames, if ever received, decode the same way):

```text
MRPC/2 <header_bytes> <body_bytes>\r\n
Type: request\r\n
RpcId: <monotonic int>\r\n
SchemaVersion: 17\r\n
Content-Type: application/json\r\n
RequestType: <operation>\r\n
ResponseCount: single|multiple\r\n
BodyId: <tsn:...> (or empty / "-")\r\n
X-ApplicationName: Quicksilver\r\n
X-ApplicationVersion: 1.2\r\n
X-ApplicationSessionId: 0x<hex>\r\n
\r\n
{"type":"<operation>", ...}
```

- `<header_bytes>` is the UTF-8 byte length of the header block **plus 2** (counting the separating `\r\n`).
- `<body_bytes>` is the UTF-8 byte length of the JSON body.
- Responses arrive as `MRPC/2` text frames with `Type: response`, `RpcId: <id>`, `Content-Type: application/json`, and `IsFinal: true|false`. Split on the first `\r\n\r\n` only (JSON bodies may contain newlines).
- **Schema versions (verified on `20.7.4d`, `mindversion=7/25`):** `14`, `17`, and `25` all succeed; `26` and above return `{"type": "error", "code": "routingError", "text": "Unsupported schema version"}`. Using `17` (matching `kmttg`) avoids newer-grammar behavior changes while supporting every operation below. `bodyConfigSearch` reports the ceiling itself as `maxMindVersion` (`25` here, matching mDNS), but only when asked at schema `19` or later: at `17` and `18` the field is simply missing, which `kmttg`'s `MindVersionQuery` also notes (a Bolt on `21.11.1` answers `42`). The integration asks at `19` once, the first time it connects after loading, and reports the answer in diagnostics.
- **Partner identity:** port `1502` runs under `PartnerId 3787`. Unknown or unauthorized operations return `{"type": "error", "code": "routingError", "text": "PartnerId 3787 does not have access to operation <op>."}`.

### Authentication (`bodyAuthenticate`)

Must be the first request on each WebSocket connection.

Request:
```json
{
  "type": "bodyAuthenticate",
  "credential": {
    "type": "makCredential",
    "key": "<10-digit MAK>"
  }
}
```

- **Success (`~0.04 s`):** `{"type": "bodyAuthenticateResponse", "status": "success", ...}`.
  - *Security note:* the box echoes the MAK back in the success payload (`mediaAccessKey`). Never log raw `bodyAuthenticate` responses.
- **Bad MAK:** `{"type": "bodyAuthenticateResponse", "status": "failure", "message": "Authentication failed", "mediaAccessKey": ""}`.

### Push subscriptions (`ResponseCount: multiple`)

Requests sent with `ResponseCount: multiple` return an initial snapshot with `IsFinal: false` and continue pushing asynchronous updates on the same `RpcId` until the socket closes. All four below were verified live:

#### 1. `tunerStateEventRegister` - live tuner channels and EPG offers
- **Request:** `{"bodyId": "tsn:<TSN>"}` (latency `~1.15 s` initial push).
- **Pushes on:** channel changes, foreground/background tuner swaps (e.g. pressing `liveTv`), recording start/stop.
- **Payload:** `{"type": "tunerStateEvent", "state": [ ... ]}` with one entry per tuner (`tunerId: "foreground"` and `"background"`):
  - `channel`: `channelNumber` (`"7-1"`), `callSign` (`"KTBCDT"`), `channelId`, `stationId`, `isHdtv`, `isDigital`, `logoIndex`, `sourceType` (`"terrestrial"`).
  - `offer`: full currently-airing guide entry - `title`, `description`, `startTime` (UTC `"YYYY-MM-DD HH:MM:SS"`), `duration` (seconds), `offerId`, `collectionId`, `contentId`, `category[]`, `videoResolution`, `cc`, `isNew`.
- **Caveat:** `tunerState` entries only contain `["channel", "offer", "tunerId", "type"]` - they do **not** include an `isRecording` flag. Use a `recordingSearch` monitor to track active recordings.

#### 2. `whatsOnSearch` - what is actually on screen
- **Request:** `{"bodyId": "tsn:<TSN>"}` (`ResponseCount: multiple`, latency `~1.06 s`).
- **Pushes on:** switching between Live TV, menus, and recording playback; channel changes; starting a recording on the foreground tuner.
- **Observed `playbackType` values:**
  - `"liveCache"` - watching Live TV. Includes `channelIdentifier` (`channelNumber`, `stationId`, `sourceType`), `offerId`, `collectionId`, `contentId`, `activeAudioStream`, `availableAudioStream`. If the foreground live channel is actively being recorded, `recordingId` is also populated.
  - `"recording"` - playing back a recorded show from My Shows / Suggestions. Includes **`recordingId`** (`"tivo:rc.<id>"`), `collectionId`, `contentId`, `offerId`, `channelIdentifier`, and audio streams. Follow up with `recordingSearch` by `recordingId` for full title/episode/description metadata.
  - `"loopset"` - TiVo menu background video loop or standby screen.
  - `"idle"` - non-video UI screen (e.g. TiVo Central, My Shows).

#### 3. `videoPlaybackInfoEventRegister` - real-time transport state and position
- **Request:** `{"throttleDelay": 1000}` (`ResponseCount: multiple`, no `bodyId` required).
- **Payload:**
```json
{
  "type": "videoPlaybackInfoEvent",
  "begin": "0",
  "end": "1801397",
  "position": "180000",
  "speed": 100,
  "virtualPosition": "1796220416818",
  "streamPosition": "181689"
}
```
- `begin`, `end`, `position` are **stringified milliseconds**.
  - During recording playback: `begin="0"`, `end` = total recording duration in ms, `position` = current playback cursor in ms.
  - During Live TV (`liveCache`): `end` grows up to `"1800000"` (the 30-minute live buffer); `position == end` at the live edge and drops behind when paused or rewound.
  - In menus / standby (`loopset` / `idle`): `begin="0"`, `end="0"`, `position="0"`, `speed=0`.
- **Verified `speed` values (integer percent of 1x):**
  - `0` - paused / stopped / idle
  - `20` - slow motion (`0.2x`)
  - `100` - normal play (`1x`)
  - `300` - fast forward 1 (`3x`)
  - `1800` - fast forward 2 (`18x`)
  - `6000` - fast forward 3 (`60x`)
  - *(Note: pressing `reverse` from `slow` stepped to `0`; multi-step rewind speeds from `play` were not tested separately.)*
- **Chatty:** pushes roughly every 1 s during active playback (and bursts on trick-play/channel switches). Throttle or coalesce before writing Home Assistant entity state.

#### 4. `recordingSearch` (`state: ["inProgress"]`) - live active recordings
- **Request:** `{"bodyId": "tsn:<TSN>", "state": ["inProgress"], "count": 10, "levelOfDetail": "medium"}` with `ResponseCount: multiple`.
- **Verified behavior:** pushes an empty `recordingList` when idle, pushes a 1-item list when Tuner 1 starts recording, pushes a 2-item list when Tuner 2 starts recording simultaneously, and pushes back down to empty when recordings stop. Each item carries `recordingId`, `title`, `description`, `channel`, `actualStartTime`, `actualEndTime`, `duration`, `offerId`, `subscriptionIdentifier`.
- **TiVo Suggestions caveat:** `recordingSearch(state=["inProgress"])` excludes background TiVo Suggestions (`subscriptionType: "suggestions"`), even though the front-panel red recording LED lights up while a Suggestion is recording (it still appears under `recordingSearch(offerId=...)` and inside the `TiVo Suggestions` folder with `recordingStatusType: "inProgressRecording"`).

### On-demand read queries (`ResponseCount: single`)

| Operation | Verified parameters | Latency | Returns |
|---|---|---|---|
| `bodyConfigSearch` | `{"bodyId": "-"}` | `0.04 s` | `bodyId` (`tsn:<TSN>`), `softwareVersion`, `userDiskSize`, `userDiskUsed` (KB; e.g. `267909120 / 1922744016` = 13.9%), `timeZoneName`, `secondsFromGmt`, `networkInterface[]`, `imageFetchingInfo.baseImageUrl`, `state`. *Caveat:* `state: "active"` reflects TiVo service status, **not** power standby (it stays `"active"` after `keyEventSend("standby")`). |
| `channelSearch` | `{"bodyId": ..., "isReceived": true, "noLimit": true, "levelOfDetail": "high"}` | `0.20 s` | Full OTA received lineup (57 total, 56 digital on test box): `channelNumber`, `callSign`, `affiliate`, `isHdtv`, `isDigital`, `isFavorite`, `isHidden`, `stationId`, `channelId`, `logoIndex`. |
| `offerSearch` | `{"bodyId": ..., "stationId": ["tivo:st...."], "minEndTime": ..., "maxStartTime": ..., "levelOfDetail": "high", "count": N}` | `0.17 s` | Guide offers for the filtered station/window. Requires at least one refserver filter (`stationId`, `title`, etc. - unfiltered calls fail with `badArgument: No refserver filters provided`). `levelOfDetail: "high"` includes category `imageUrl`s under `http://i.tivo.com/images-production/...`. |
| `gridRowSearch` | `{"bodyId": ..., "minEndTime": ..., "maxStartTime": ..., "orderBy": ["channelNumber"], "anchorChannel": "7-1", "count": 50, "offset": 0, "levelOfDetail": "low"\|"medium"}` | `0.19 s` | Multi-channel EPG grid rows (`count` 1–50 per page, paginate with `offset`; `rowCount` is ignored and defaults to 1 row). `anchorChannel` must be a plain string and `orderBy` is required. Also exposes friendly `name` (e.g. `"KTBC HDTV"`) and `standardChannelNumber`. |
| `collectionSearch` / `contentSearch` | `{"bodyId": ..., "collectionId": ...}` / `{"bodyId": ..., "contentId": ...}` | `<0.2 s` | Full series/episode metadata and category/show `image[]` URLs. |
| `recordingFolderItemSearch` | Top-level: `{"bodyId": ..., "flatten": false, "count": 50, "levelOfDetail": "medium"}`<br>Inside folder: `{"bodyId": ..., "parentRecordingFolderItemId": "tivo:rf.<id>", "count": 50, "levelOfDetail": "medium"}` | `0.04 s` | Fast My Shows folder hierarchy (`count` must be 1–50; >50 returns `Count field is out of range (1-50)`): `recordingFolderItemId`, `childRecordingId`, `title`, `folderType` (`"series"`, `"suggestion"`), `folderItemCount`, `newItems`, `percentWatched`, `recordingStatusType`. Filtering out `folderType == "suggestion"` cleanly hides TiVo Suggestions. |
| `recordingSearch` | `{"bodyId": ..., "state": ["complete"\|"inProgress"\|"scheduled"\|"deleted"], "count": N, "levelOfDetail": "low"\|"medium"}` | `0.10 s` | Flat recording list by state (`scheduled` = To-Do list; `deleted` = Recently Deleted). Note: omit `orderBy: ["-startTime"]` (returned empty on `20.7.4d`). |
| `subscriptionSearch` | `{"bodyId": ..., "levelOfDetail": "medium", "count": N}` | `~0.1 s` | Season Passes / OnePasses (`subscriptionId`, `title`, `priority`, `idSetSource`, `keepBehavior`, `showStatus`, padding). |
| `uiDestinationInstanceSearch` | `{"bodyId": ..., "uiDestinationType": "classicui", "noLimit": true, "levelOfDetail": "medium"}` | `~0.1 s` | Lists the 19 `x-tivo:classicui:*` URIs supported on the box (`livetv`, `playback`, `standby`, `todolist`, `seasonpass`, `suggestions`, `settings`, `systeminfo`, `wishlist`, `history`, etc.). |

*(Note: `settingsGet` requires a `settingGroup` field; left unprobed since HA doesn't need box-settings mutation.)*

### Control and mutation operations (verified)

- **Remote keypresses (`keyEventSend`):**
  - `{"event": "<name>"}` → `{"type": "success"}`.
  - Verified names: `liveTv`, `tivo`, `pause`, `play`, `forward`, `reverse`, `slow`, `channelUp`, `standby`. ASCII digits use `{"event": "ascii", "value": "7"}` (from `kmttg`, not separately probed here).
  - Note: pressing `liveTv` while already on Live TV swaps foreground and background tuners (same as the physical remote).
- **Direct playback launch (`uiNavigate`):**
  ```json
  {
    "uri": "x-tivo:classicui:playback",
    "parameters": {
      "fUseTrioId": "true",
      "recordingId": "tivo:rc.2557429",
      "fHideBannerOnEnter": "true"
    }
  }
  ```
  Starts playing the specified recording immediately (`{"type": "success"}`), pushing `whatsOnSearch` (`playbackType: "recording"`, `recordingId`) and `videoPlaybackInfoEvent` (`end` = duration ms).
- **Seek playback (`videoPlaybackPositionSet`):**
  - `{"offset": 180000}` (integer milliseconds) → `{"type": "success"}`. Verified jumping cleanly to `position="180000"` while paused during recording playback.
- **Schedule or start a single recording (`subscribe`):**
  ```json
  {
    "bodyId": "tsn:<TSN>",
    "idSetSource": {
      "type": "singleOfferSource",
      "offerId": "<offerId>",
      "contentId": "<contentId>"
    },
    "recordingQuality": "best",
    "maxRecordings": 1,
    "ignoreConflicts": false,
    "keepBehavior": "fifo"
  }
  ```
  Returns `{"type": "subscribeResult", "subscription": {"subscriptionId": "tivo:sb.<id>", ...}}`. Verified starting simultaneous live recordings on **both** tuners (foreground + background) and scheduling a future show into To-Do.
- **Stop, cancel, delete, and unsubscribe (`recordingUpdate` / `unsubscribe`):**
  - Stop in-progress recording: `recordingUpdate` with `{"bodyId": ..., "recordingId": ["tivo:rc.<id>"], "state": "complete"}`.
  - Cancel scheduled (To-Do) recording: `recordingUpdate` with `state: "cancelled"`.
  - Soft-delete (move to Recently Deleted): `recordingUpdate` with `state: "deleted"`.
  - Permanent delete: `recordingUpdate` with `state: "contentDeleted"`.
  - Remove single-offer / Season Pass subscription: `unsubscribe` with `{"bodyId": ..., "subscriptionId": "tivo:sb.<id>"}`.

---

## Standby, power, and `uiNavigate` hazards

Bench-tested on Series 4 Premiere (`20.7.4d.RC15-746-2-746`) with both port `31339` and port `1502` held open while observing TV output and front-panel LEDs ("standby" = LEDs off, no video output):

| Action | From | Observed result |
|---|---|---|
| `IRCODE STANDBY` | TiVo Central, Live TV | Enters standby immediately, no prompt |
| `IRCODE STANDBY` | Standby | Wakes to **Live TV** (toggle) |
| `IRCODE TIVO` | Standby | Wakes to TiVo Central |
| `IRCODE LIVETV` | Standby | Wakes to Live TV |
| `IRCODE LIVETV` | Live TV | **Swaps foreground/background tuners** (e.g. `7.1` → `7.3`) |
| `IRCODE LIVETV` | Recording playback | Leaves playback for Live TV (`liveCache` after ~1.9 s) |
| `IRCODE TIVO`, then `IRCODE STANDBY` under ~1 s later | Standby, TiVo Central, Live TV | `STANDBY` is often lost (11 of 16 trials) and the box stays on TiVo Central; see the delay sweep below |
| `IRCODE CLEAR`, `TELEPORT TIVO` | Standby | Ignored |
| `IRCODE GUIDE`, `IRCODE NOWSHOWING` | Standby | Ignored (no Mind transition, and `TELEPORT LIVETV` 5 s later got no `LIVETV_READY`) |
| `IRCODE GUIDE` | TiVo Central | Opens the Guide over live video (`liveCache` after ~3.2 s) |
| `IRCODE NOWSHOWING` | TiVo Central | Opens My Shows, which reports `idle`, same as TiVo Central |
| `TELEPORT LIVETV` | Standby | No `LIVETV_READY`; queued and fires on the *next* wake |
| `SETCH` | Standby, recording playback | `CH_FAILED NO_LIVE` |
| `SETCH` | ~1 s after `IRCODE LIVETV` wake | Succeeds |
| `uiNavigate x-tivo:classicui:standby` | Awake | Enters standby; `IRCODE TIVO` wakes normally afterward |
| `uiNavigate x-tivo:classicui:standby` | **Standby** | Wedges network wake - `IRCODE TIVO`/`STANDBY`/`LIVETV` and `keyEventSend` all fail to wake the box (only `uiNavigate livetv` + `IRCODE TIVO`, or the physical remote, recovers it) |
| `uiNavigate x-tivo:classicui:livetv` | Wedged standby | Reports `liveCache` while LEDs stay off (UI state changes underneath standby) |
| `uiNavigate x-tivo:classicui:playback` | Standby | Starts playing the recording (`playbackType: "recording"`, `speed: 100`) underneath standby while LEDs and HDMI stay off; wake with `IRCODE TIVO` first |
| `uiNavigate x-tivo:classicui:photo` | Awake (Photos app not installed) | Returns `success`, then hangs the box until a watchdog reboot |

Key takeaways and guard rails:

- **Standby visibility:** port `31339` stays connected and silent through standby and wake-to-Central. Port `1502` reports `whatsOn` `loopset` with zeroed playback info (`end=0, position=0, speed=0`) in standby - identical to Settings, To Do List, Season Pass, Wishlist, History, Suggestions, and Music. Waking emits `idle` (TiVo Central) or `liveCache` (Live TV), so transitions *out* of standby are observable while transitions *into* standby (e.g. via the physical remote) are not. That said, `TELEPORT LIVETV` tells the two apart if you don't mind the side effects: an awake box answers `LIVETV_READY` and goes to Live TV, while a box in standby says nothing (and the teleport fires on the next wake).
- **When port `31339` pushes `CH_STATUS`:** only when the channel on screen changes (`SETCH`, a tuner swap, channel up/down), plus once per connection the first time a channel is known - on connect if the box is on Live TV, otherwise on the first arrival at Live TV. After that, waking to Live TV (`IRCODE LIVETV`, the `STANDBY` toggle), going from TiVo Central to Live TV, or leaving recording playback sends nothing as long as the channel is the one last reported. So without a MAK, a wake from the physical remote is invisible until the channel changes. A tuner swap onto a channel being recorded sends `LOCAL`, then `RECORDING` ~0.2 s later.
- **Discrete power sequence:** `IRCODE TIVO` → wait for TiVo Central (`idle` on port `1502`, 1.3-1.5 s after `TIVO` in every trial, or a fixed delay without a MAK) → `IRCODE STANDBY` puts the box into standby reliably from either awake or standby without blindly toggling. Never use `uiNavigate x-tivo:classicui:standby`, because calling it while the box is already in standby wedges network wake. Sending `STANDBY` the moment `idle` arrives worked 6/6. For the fixed delay, `scripts/bench_power.py delay` swept `TIVO` → `STANDBY` gaps (2026-12-03):

  | Gap | From standby | From Live TV | From TiVo Central |
  |---|---|---|---|
  | 0.25-0.5 s | 0/2 | 1/2 | 0/1 |
  | 0.75 s | 3/4 | 1/4 | 0/3 |
  | 1.0 s | 4/4 | 4/4 | 3/3 |
  | 1.25-2.0 s | 6/6 | 6/6 | 3/3 |

  So ~1 s is the floor, with no headroom. Without a MAK the integration waits 2 s, which leaves some room for a busy box (e.g. recording on both tuners), though these trials didn't cover one. With a MAK it waits for `idle` instead, up to 3 s.
- **Confirming standby:** from TiVo Central or My Shows (both `idle`), `STANDBY` shows up on port `1502` as `idle` → `loopset`. `scripts/bench_power.py confirm` (2026-12-31) saw it on 10 of 10 presses that took, 2.25-2.62 s after the press. A lost press leaves the box on `idle`: sending `STANDBY` 0.5 s after `TIVO` lost 3 of 6, and one resend 4 s later worked 3/3. `STANDBY` is a toggle, so a resend has to wait well past 2.6 s, or it'll wake a box that was just slow to report. With a MAK, `remote.turn_off` waits up to 5 s and resends once, but only while the box still reports `idle`.
- **My Shows is `NOWSHOWING`:** as an `IRCODE`, that is; `NOWPLAYING` is the `TELEPORT` name for the same screen. The factory remote doesn't have the button, but the box accepts the key.
- **Message pop-ups might swallow keys:** with a new-message dialog (accept/delete) up over TiVo Central, `IRCODE GUIDE` did nothing visible to Mind, and an `IRCODE STANDBY` was lost ~1.5 s after `idle` arrived. `GUIDE` worked once the dialog was dismissed. We suspect the dialog, but haven't reproduced it. If so, `remote.turn_off` without a MAK could leave the box on while Home Assistant shows it off. With a MAK it reports an error instead, since the dialog would presumably swallow the resend too.
- **Connection lifetime:** a port `1502` connection with `multiple` subscriptions and the client's 30 s WebSocket heartbeat stayed open for 24 hours (2026-12-03 23:12 to 2026-12-04 15:12). It dropped twice, at 03:51 and 03:54, and reconnected and re-subscribed within 6 s each time. Both drops came from the test host (a Mac on Wi-Fi resetting its interface during an internet outage), not the TiVo. So the box doesn't reap idle sessions on any timescale that matters.
- **Only navigate to verified `uiNavigate` URIs:** `uiDestinationInstanceSearch` advertises URIs for uninstalled apps, and navigating to an uninstalled destination (`x-tivo:classicui:photo`) hung the test Premiere until the hardware watchdog rebooted it (followed by a slow multi-cycle startup recovery). `showcase` and `showcasegrid` returned errors; other unverified destinations (`systeminfo`, `messages`, `troubleshooting`, `timechannel`) were not tested. Keep `ha-tivo` restricted to verified URIs (`x-tivo:classicui:playback`) and never expose an arbitrary `uiNavigate` URI service.

---

## Port 443 - TiVoConnect (HTTPS XML)

Verified as a comparison point; not needed for Phase 2 given port `1502`, but documented here in case an older or non-Premiere box ever lacks port `1502`.

- **TLS:** Python 3.14 / OpenSSL 3 fails default handshake with `SSLV3_ALERT_HANDSHAKE_FAILURE`. Disabling cert verification (`CERT_NONE`, self-signed box cert) and setting `DEFAULT:@SECLEVEL=0` (with `OP_LEGACY_SERVER_CONNECT`) negotiates **`TLSv1.2`** (`AES256-GCM-SHA384`) cleanly.
- **Auth:** HTTP Digest (`username="tivo"`, `password=<MAK>`).
- **Endpoints verified (`GET https://<host>/TiVoConnect`):**
  - `Command=QueryContainer&Container=/` (`0.49 s`): lists root containers (`x-tivo-container/tivo-videos`, `x-tivo-container/tivo-videostream`).
  - `Command=QueryContainer&Container=/NowPlaying&ItemCount=10` (`1.09 s`): top-level folders + loose recordings and a `LastChangeDate` hex timestamp (`0x6B0FFC78`) for change detection. Does **not** expose `InProgress` items nested inside folders.
  - `Command=QueryContainer&Container=/NowPlaying&Recurse=Yes&ItemCount=10` (`4.93 s`): flattened recordings with `Title`, `EpisodeTitle`, `Description`, `SourceChannel` (`7-1`), `SourceStation` (`KTBCDT`), `Duration`, `CaptureDate`, `PausePointTime`, `HighDefinition`. Slow on Series 4 when TiVo Suggestions has hundreds of items (942 on test box).
- **Limitations:** read-only, polling-only, no live EPG, no playback state, no disk usage, no To-Do list, and no playback launch.

---

## What this unlocks for `ha-tivo` Phase 2

Keeping port `31339` as the zero-auth Phase 1 core (so users without a MAK still get full remote control, favorites, and `CH_STATUS`) and adding **optional MAK-authenticated port `1502` Mind WebSocket** as an opt-in fail-open enrichment layer (ADR-008) unlocks:

1. **Real `media_player` parity:**
   - True `playing` / `paused` / `idle` state (from `whatsOnSearch` `playbackType` + `videoPlaybackInfoEvent.speed`).
   - Current show title, episode/description, channel callsign, and duration/position progress bar - for **both** Live TV and recorded playback.
   - Real scrubbing via `media_player.media_seek` (`videoPlaybackPositionSet`).
   - Browsing and launching My Shows directly via `async_browse_media` (`recordingFolderItemSearch`) + `async_play_media` (`uiNavigate` `x-tivo:classicui:playback`).
2. **Richer sensors:**
   - Disk usage % (`userDiskUsed / userDiskSize` from `bodyConfigSearch`).
   - Per-tuner live status (foreground + background channel and show) and active/scheduled recording counts + titles (pushed live by `recordingSearch` monitor).
3. **One-click favorite import:**
   - Pull received OTA channels (`channelSearch` with `callSign` + `affiliate` + `isFavorite`) in the Options flow instead of typing channel numbers by hand.
4. **Richer TiVo Remote card:**
   - Show the live program title (or playing recording title) and paused/trick-play badge in the card's status bar when Mind WS data is present, falling back cleanly to channel number + favorite name when MAK isn't configured.

---

## Open questions

- **Model coverage for port `1502`:** confirmed only on Series 4 Premiere (`20.7.4d.RC15-746-2-746`). `lart2150/kmttg` added an opt-in port `1502` mode in its v2.12.0 pre-release (November 2026), with no model list; its only test capture is from a Bolt (`21.11.1.v22-USC-11-849`). Mind RPC itself is Series 4 and later, so Series 3 almost certainly lacks port `1502`. Roamio, Bolt, Edge, Mini and Virgin Media boxes are unverified. If a box refuses port `1502`, Phase 2 should degrade cleanly to port `31339` only (ADR-008).
- **Auto-standby:** TiVo's [Power Saving and Standby Modes](https://tivoidp.tivo.com/tivoCommunitySupport/s/article/Power-Saving-and-Standby-Modes?language=en_US) article lists Power Saving Settings for the Edge, Bolt, 4-tuner Roamio, Roamio Plus and Roamio Pro only, so not the Premiere (which fits the bench: left untouched on Live TV for 24 hours, 2026-12-03 23:12 to 2026-12-04 15:12, the Premiere never left `liveCache`). The setting is under Remote, CableCARD, & Devices > Power Saving Settings, with four levels:

  | Level | Standby after inactivity | Records TiVo Suggestions |
  |---|---|---|
  | Off | never | yes |
  | Low | 4 h | yes |
  | Medium | 4 h | no |
  | High | 2 h | no |

  Unknown, and worth testing on one of those boxes: what the transition looks like on each port (we'd expect `loopset` on port `1502` and nothing on port `31339`, like any other entry into standby, which would leave a no-MAK setup's assumed state showing on), and whether commands over port `31339` or port `1502` count as activity and reset the timer.
- **Direct channel tuning over Mind WS:** `keyEventSend` works for relative keys (`channelUp`, etc.), whereas port `31339` `SETCH` still handles direct atomic subchannel tuning (`7 1`) cleanly. Keeping `SETCH` on port `31339` and metadata/playback/recordings on port `1502` plays to each interface's strength.
- **Standby detection:** confirmed on Series 4 Premiere that neither port `31339` nor port `1502` distinguishes standby from `loopset` submenus (see "Standby, power, and `uiNavigate` hazards" above). Unclear whether Roamio/Bolt/Edge firmware exposes any distinct standby indicator.
