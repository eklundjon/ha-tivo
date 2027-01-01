// TiVo Remote Lovelace card (bundled with eklundjon/ha-tivo).
// Skeuomorphic TiVo Premiere "peanut" remote layout (minus the tall number pad
// and TV power/volume controls) with responsive side-by-side dashboard aspect
// ratio, live channel/program status bar, and auto-populated favorite presets.

export const DEFAULT_GRID_OPTIONS = Object.freeze({
  columns: 12,
  rows: "auto",
  min_columns: 9,
});

export function esc(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

// Editor entity-picker filter: show TiVo remote entities (degrading to all
// remotes when the entity registry map isn't exposed on older HA).
export function isTivoRemoteEntity(hass, state) {
  const entityId = state?.entity_id ?? "";
  if (!entityId.startsWith("remote.")) return false;
  const entries = hass?.entities;
  if (!entries) return true;
  const entry = entries[entityId];
  if (!entry) return true;
  return entry.platform === "tivo";
}

// Strict check for HA 2026.6+ "By entity" card-picker suggestions: never
// suggest this card for another integration's remote.
export function isOwnRemoteEntity(hass, entityId) {
  return (
    typeof entityId === "string" &&
    entityId.startsWith("remote.") &&
    hass?.entities?.[entityId]?.platform === "tivo"
  );
}

function channelSortKey(channel) {
  const parts = String(channel ?? "").split(".");
  const major = Number.parseInt(parts[0], 10);
  const minor = parts.length > 1 ? Number.parseInt(parts[1], 10) : 0;
  return [Number.isNaN(major) ? 999999 : major, Number.isNaN(minor) ? 0 : minor];
}

// Cache registry scans per hass.entities object reference (replaced only when
// the entity registry changes) so unrelated state ticks stay O(1).
const _registryScanCache = new WeakMap();

function scanDeviceRegistry(entries, remoteEntityId) {
  let byRemote = _registryScanCache.get(entries);
  if (byRemote && byRemote.has(remoteEntityId)) {
    return byRemote.get(remoteEntityId);
  }

  const remoteEntry = entries[remoteEntityId];
  const deviceId = remoteEntry?.device_id;
  if (!deviceId) {
    return null;
  }

  let channelEntityId = null;
  let recordingEntityId = null;
  const buttonIds = [];

  for (const [entityId, entry] of Object.entries(entries)) {
    if (entry.device_id !== deviceId || entry.platform !== "tivo") continue;
    if (entry.disabled_by) continue;
    if (entityId.startsWith("sensor.")) {
      // The registry has sent translation_key to the frontend since well
      // before the 2025.4 minimum, so the key finds the channel sensor even
      // after a rename, and never picks one of the other sensors.
      if (entry.translation_key === "channel") channelEntityId = entityId;
    } else if (entityId.startsWith("binary_sensor.") && !recordingEntityId) {
      recordingEntityId = entityId;
    } else if (entityId.startsWith("button.")) {
      buttonIds.push(entityId);
    }
  }

  const scanned = {
    channelEntityId,
    recordingEntityId,
    buttonIds,
  };
  if (!byRemote) {
    byRemote = new Map();
    _registryScanCache.set(entries, byRemote);
  }
  byRemote.set(remoteEntityId, scanned);
  return scanned;
}

// Discover sibling TiVo entities belonging to the same device as remoteEntityId.
export function discoverDeviceEntities(hass, remoteEntityId) {
  const result = {
    channelEntityId: null,
    recordingEntityId: null,
    favoriteButtonIds: [],
  };
  if (!hass || !remoteEntityId) return result;

  const entries = hass.entities;
  const states = hass.states ?? {};
  const scanned = entries ? scanDeviceRegistry(entries, remoteEntityId) : null;

  if (scanned) {
    result.channelEntityId = scanned.channelEntityId;
    result.recordingEntityId = scanned.recordingEntityId;
    for (const entityId of scanned.buttonIds) {
      if (states[entityId]) {
        result.favoriteButtonIds.push(entityId);
      }
    }
  } else {
    const prefix = remoteEntityId.replace(/^remote\./, "");
    const chCandidate = `sensor.${prefix}_channel`;
    const recCandidate = `binary_sensor.${prefix}_recording`;
    if (states[chCandidate]) result.channelEntityId = chCandidate;
    if (states[recCandidate]) result.recordingEntityId = recCandidate;
    const btnPrefix = `button.${prefix}_`;
    for (const entityId of Object.keys(states)) {
      if (entityId.startsWith(btnPrefix)) {
        result.favoriteButtonIds.push(entityId);
      }
    }
  }

  result.favoriteButtonIds.sort((a, b) => {
    const sa = states[a];
    const sb = states[b];
    const [majA, minA] = channelSortKey(sa?.attributes?.channel);
    const [majB, minB] = channelSortKey(sb?.attributes?.channel);
    if (majA !== majB) return majA - majB;
    if (minA !== minB) return minA - minB;
    return (sa?.attributes?.friendly_name ?? a).localeCompare(
      sb?.attributes?.friendly_name ?? b
    );
  });

  return result;
}

// Strip the device's friendly name prefix from a favorite button's friendly_name
// ("Hypnotoad ABC 7" -> "ABC 7") so preset tiles stay compact.
export function favoriteLabel(buttonState, deviceName) {
  const full = String(buttonState?.attributes?.friendly_name ?? "");
  const prefix = String(deviceName ?? "").trim();
  if (prefix && full.startsWith(`${prefix} `)) {
    return full.slice(prefix.length + 1).trim() || full;
  }
  return full || String(buttonState?.attributes?.channel ?? "");
}

export function formatPlaybackBadge(channelState) {
  const attrs = channelState?.attributes;
  if (!attrs) return null;
  const playbackType = attrs.playback_type;
  if (playbackType !== "liveCache" && playbackType !== "recording") return null;
  const speed = attrs.playback_speed;
  if (typeof speed !== "number") return null;
  if (speed === 0) return { label: "PAUSED", cls: "led-paused" };
  if (speed === 20) return { label: "SLOW", cls: "led-trick" };
  if (speed > 100) {
    const mult = Math.round(speed / 100);
    return { label: `FF ${mult}x`, cls: "led-trick" };
  }
  if (speed < 0) return { label: "REW", cls: "led-trick" };
  return null;
}

export function formatChannelSummary(remoteState, channelState) {
  const unavailable = !remoteState || remoteState.state === "unavailable";
  if (unavailable) {
    return { text: "Offline", logo: null, unavailable: true };
  }
  if (remoteState.state === "off") {
    return { text: "Standby", logo: null, unavailable: false };
  }

  const attrs = channelState?.attributes ?? {};
  const playbackType = attrs.playback_type;
  const programTitle = attrs.program_title;
  const programSubtitle = attrs.program_subtitle;
  const callSign = attrs.call_sign;
  const logo = attrs.entity_picture ?? null;

  if (playbackType === "recording" && programTitle) {
    const text = programSubtitle
      ? `${programTitle} · ${programSubtitle}`
      : `My Shows · ${programTitle}`;
    return { text, logo, unavailable: false };
  }

  if (playbackType === "idle" || playbackType === "loopset") {
    return { text: "Menu / Idle", logo: null, unavailable: false };
  }

  if (
    !channelState ||
    channelState.state === "unknown" ||
    channelState.state === "unavailable"
  ) {
    return { text: "Menu / Idle", logo: null, unavailable: false };
  }

  const ch = channelState.state;
  const chName = attrs.channel_name;
  if (programTitle) {
    const chLabel = chName || callSign;
    const text = chLabel
      ? `${programTitle} · Ch ${ch} (${chLabel})`
      : `${programTitle} · Ch ${ch}`;
    return { text, logo, unavailable: false };
  }

  const text = chName ? `Ch ${ch} · ${chName}` : `Ch ${ch}`;
  return { text, logo, unavailable: false };
}

export function computeRenderSignature(hass, config, errorMessage) {
  const entityId = config?.entity ?? "";
  const states = hass?.states ?? {};
  const siblings = discoverDeviceEntities(hass, entityId);
  const parts = [
    entityId,
    config?.title ?? "",
    config?.show_header !== false ? "1" : "0",
    config?.show_favorites !== false ? "1" : "0",
    errorMessage ?? "",
    states[entityId]?.state ?? "",
    states[entityId]?.attributes?.friendly_name ?? "",
  ];
  const ch = siblings.channelEntityId ? states[siblings.channelEntityId] : null;
  if (ch) {
    parts.push(
      ch.state ?? "",
      ch.attributes?.channel_name ?? "",
      ch.attributes?.entity_picture ?? "",
      ch.attributes?.reason ?? "",
      ch.attributes?.program_title ?? "",
      ch.attributes?.program_subtitle ?? "",
      ch.attributes?.call_sign ?? "",
      ch.attributes?.playback_type ?? "",
      String(ch.attributes?.playback_speed ?? "")
    );
  }
  const rec = siblings.recordingEntityId ? states[siblings.recordingEntityId] : null;
  if (rec) {
    parts.push(rec.state ?? "");
  }
  for (const bid of siblings.favoriteButtonIds) {
    const bs = states[bid];
    parts.push(
      bid,
      bs?.state ?? "",
      bs?.attributes?.friendly_name ?? "",
      bs?.attributes?.channel ?? "",
      bs?.attributes?.entity_picture ?? ""
    );
  }
  return parts.join("|");
}

// Inline SVG glyphs matching TiVo's peanut remote iconography.
const ICONS = {
  tv: `<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M21 3H3a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h5v2h8v-2h5a2 2 0 0 0 2-2V5a2 2 0 0 0-2-2Zm0 14H3V5h18v12Z"/></svg>`,
  // Authentic TiVo bubble wordmark + smile vector paths (tight viewBox 608 1120 535 357)
  tivoWordmark: `<svg viewBox="608 1120 535 357" class="tivo-wordmark" aria-hidden="true">
    <path fill="#ED1B2F" d="M635.668,1164.003c5.986-0.847,27.38-1.264,51.736-5.542c20.079-3.472,40.639-4.685,52.195-4.259 c11.527,0.426,21.356,0.426,22.652,7.686c1.283,7.25,2.13,15.815,0,20.106c-2.13,4.265-4.277,5.973-11.968,7.686 c-7.703,1.741-25.042,3.894-31.241,7.25c-4.842,2.658-7.772,17.648-9.379,29.954c-3.417,25.648-0.287,49.699,0.861,72.723 c0.769,16.186,7.259,31.635,3.416,39.755c-2.948,6.14-11.495,12.228-22.245,10.273c-9.422-1.718-13.245-9.848-16.245-25.667 c-3.005-15.819-0.449-64.569,0-71.857c0.43-7.249-0.856-31.629-4.718-38.912c-3.843-7.259-7.686-16.269-14.107-15.375 c-6.412,0.829-21.819,2.093-29.078-3.865c-6.148-5.015-11.537-10.686-8.121-17.954 C622.857,1168.725,629.683,1164.869,635.668,1164.003z"/>
    <path fill="#34B228" d="M804.591,1160.6c4.703,0,10.56,3.875,11.134,8.973c0.856,7.287-0.421,8.561-2.162,12.417 c-1.694,3.852,1.741,11.958-1.694,17.527c-1.981,3.255-3.436,5.589-18.403,6.417c-14.958,0.871-16.023-12.88-15.389-19.241 c0.87-8.111,4.713-16.245,10.699-20.537C794.762,1161.883,799.887,1160.6,804.591,1160.6L804.591,1160.6z M788.345,1252.976 c6.417-0.87,14.209-1.064,20.088,11.968c7.713,17.111,7.644,30.301,6.871,43.204c-0.876,14.098-3.436,24.811-3.861,27.385 c-0.444,2.532,0.426,7.249-2.569,9.806c-2.996,2.578-8.986,4.708-17.102,0.884c-8.621-4.116-10.278-4.708-13.265-22.26 c-2.981-17.537-2.139-29.074-2.574-35.931c-0.282-4.662-4.745-12.561-3.417-20.931 C773.817,1259.092,781.924,1253.827,788.345,1252.976z"/>
    <path fill="#FFAA16" d="M840.1,1173.859c3.834-3.407,15.398-9.379,26.523,0c11.093,9.407,17.653,31.894,20.065,38.065 c3.439,8.556,9.435,41.051,11.573,50.453c2.121,9.408,8.542,29.061,10.686,32.505c2.135,3.431,2.561,8.964,5.13,6.819 c2.565-2.105,19.228-26.495,23.51-35.027c4.287-8.547,25.671-52.181,29.954-62.454c4.287-10.273,27.787-61.148,29.49-64.556 c1.728-3.436,5.991-13.273,17.528-8.144c11.556,5.116,10.704,11.556,6.852,22.26c-3.861,10.704-23.537,62.833-27.796,73.533 c-4.278,10.699-23.936,59.033-29.973,71.856c-4.172,8.981-24.385,43.626-28.635,49.172c-4.296,5.561-13.25,19.667-19.24,19.667 c-5.986,0-11.478,1.348-18.403-7.703c-8.546-11.084-13.736-24.653-16.681-31.621c-4.708-11.12-11.537-43.223-14.959-60.307 c-3.425-17.115-12.397-49.203-15.814-56.444c-2.949-6.227-15.407-15.814-15.407-25.231 C834.526,1181.989,836.239,1177.28,840.1,1173.859L840.1,1173.859z"/>
    <path fill="#00A9E0" d="M1054.337,1204.638c8.288-1.939,23.436-1.394,36.353,3.416c14.968,5.579,30.973,15.755,34.644,20.982 c5.13,7.25,8.125,11.097,6.848,21.787c-0.815,6.727-12.417,8.986-13.681,11.134c-1.278,2.106-4.727,10.278-7.704,20.093 c-1.639,5.468-6.463,28.806-16.718,35.228c-10.264,6.402-17.074,4.953-29.458,3.671c-11.546-1.134-24.385-4.708-33.366-14.125 c-7.588-7.959-19.223-31.209-17.088-51.728c2.106-20.528,10.25-33.792,19.241-40.213 C1042.36,1208.503,1047.078,1206.354,1054.337,1204.638L1054.337,1204.638z M1065.018,1241.842 c-7.666,3.421-12.389,12.865-13.227,19.685c-1.074,8.449,0.412,11.551,2.561,16.25c2.144,4.709,7.277,8.139,12.407,7.26 c3.796-0.606,11.111-3.838,15.398-8.153c4.703-4.647,4.287-13.657,2.134-17.495c-2.134-3.856-0.847-8.973,0-13.273 c0.871-4.277-2.99-5.977-6.847-6.402C1073.568,1239.295,1072.731,1238.415,1065.018,1241.842L1065.018,1241.842z"/>
    <path fill="#FFFFFF" d="M749.845,1402.657c1.718-2.99,8.551-11.102,18.389-6.848c9.843,4.278,33.361,18.811,46.194,23.51 c12.824,4.723,39.788,18.819,83.39,15.402c43.63-3.43,61.172-9.828,81.695-19.227c20.532-9.426,44.472-27.385,47.473-29.523 c2.99-2.135,10.389-10.926,16.264-2.99c5.056,6.819-7.703,18.861-13.708,24.792c-5.968,5.99-35.056,34.218-71.398,46.213 c-32.478,10.648-52.145,13.689-76.552,12.778c-26.912-0.918-71.084-12.075-103.922-28.19 c-22.662-11.093-28.269-14.731-30.366-21.38C745.488,1411.352,748.146,1405.652,749.845,1402.657z"/>
  </svg>`,
  peanutBgVertical: `<svg class="peanut-bg peanut-bg-v" viewBox="0 0 360 590" preserveAspectRatio="none" aria-hidden="true">
    <defs>
      <linearGradient id="tivo-shell-v" x1="0" y1="0" x2="1" y2="1">
        <stop offset="0%" stop-color="#353942"/>
        <stop offset="48%" stop-color="#1e2127"/>
        <stop offset="100%" stop-color="#121418"/>
      </linearGradient>
      <linearGradient id="tivo-rim-v" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="rgba(255,255,255,0.28)"/>
        <stop offset="50%" stop-color="rgba(255,255,255,0.08)"/>
        <stop offset="100%" stop-color="rgba(0,0,0,0.45)"/>
      </linearGradient>
    </defs>
    <path d="M180 4 C304 4,352 42,352 128 L352 220 C352 274,324 298,324 330 C324 362,346 388,346 438 L346 472 C346 548,286 586,180 586 C74 586,14 548,14 472 L14 438 C14 388,36 362,36 330 C36 298,8 274,8 220 L8 128 C8 42,56 4,180 4 Z" fill="url(#tivo-shell-v)" stroke="url(#tivo-rim-v)" stroke-width="2.5"/>
  </svg>`,
  peanutBgHorizontal: `<svg class="peanut-bg peanut-bg-h" viewBox="0 0 600 350" preserveAspectRatio="none" aria-hidden="true">
    <defs>
      <linearGradient id="tivo-shell-h" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="#353942"/>
        <stop offset="52%" stop-color="#1e2127"/>
        <stop offset="100%" stop-color="#121418"/>
      </linearGradient>
      <linearGradient id="tivo-rim-h" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="rgba(255,255,255,0.28)"/>
        <stop offset="50%" stop-color="rgba(255,255,255,0.08)"/>
        <stop offset="100%" stop-color="rgba(0,0,0,0.45)"/>
      </linearGradient>
    </defs>
    <path d="M140 6 L210 6 C272 6,294 18,328 18 C362 18,384 6,446 6 L460 6 C548 6,594 66,594 175 C594 284,548 344,460 344 L446 344 C384 344,362 326,328 326 C294 326,272 344,210 344 L140 344 C52 344,6 284,6 175 C6 66,52 6,140 6 Z" fill="url(#tivo-shell-h)" stroke="url(#tivo-rim-h)" stroke-width="2.5"/>
  </svg>`,
  triUp: `<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M12 7l-6.5 9h13z"/></svg>`,
  triDown: `<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M12 17l6.5-9h-13z"/></svg>`,
  triLeft: `<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M7 12l9 6.5v-13z"/></svg>`,
  triRight: `<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M17 12l-9-6.5v13z"/></svg>`,
  play: `<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M7.5 4.8v14.4L19.5 12z"/></svg>`,
  pause: `<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M6.5 5h4v14h-4zm7 0h4v14h-4z"/></svg>`,
  rewind: `<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M11.5 18V6L3 12l8.5 6zm.5-6l8.5 6V6L12 12z"/></svg>`,
  forward: `<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M3.5 18l8.5-6-8.5-6v12zm9-12v12L21 12l-8.5-6z"/></svg>`,
  slow: `<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M5 6h2.8v12H5zm5.2 0v12L19 12z"/></svg>`,
  replay: `<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M12 5V1.8L7.2 6.4 12 11V7.6c2.98 0 5.4 2.42 5.4 5.4s-2.42 5.4-5.4 5.4-5.4-2.42-5.4-5.4H4c0 4.42 3.58 8 8 8s8-3.58 8-8-3.58-8-8-8z"/></svg>`,
  advance: `<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M4.5 18l8-6-8-6v12zm9-12v12h2.4V6h-2.4zm3.8 0v12h2.4V6h-2.4z"/></svg>`,
  thumbsUp: `<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M2 21h4V9H2v12zm20-11c0-1.1-.9-2-2-2h-6.1l.92-4.43.03-.32c0-.41-.17-.79-.44-1.06L13.3 1 6.9 7.4C6.55 7.75 6.35 8.23 6.35 8.75V19c0 1.1.9 2 2 2h8.65c.82 0 1.52-.5 1.82-1.22l2.9-6.8c.09-.23.28-.48.28-.75V10z"/></svg>`,
  thumbsDown: `<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M15.65 3H7c-.82 0-1.52.5-1.82 1.22l-2.9 6.8c-.09.23-.18.48-.18.75V14c0 1.1.9 2 2 2h6.1l-.92 4.43-.03.32c0 .41.17.79.44 1.06L10.7 23l6.4-6.4c.35-.35.55-.83.55-1.35V5c0-1.1-.9-2-2-2zm4.35 0v12h4V3h-4z"/></svg>`,
};

const STYLES = `
  :host {
    display: block;
    container-type: inline-size;
  }
  ha-card {
    overflow: hidden;
    height: 100%;
    padding: 0;
  }
  .layout {
    display: flex;
    flex-direction: column;
    gap: 12px;
    padding: 14px;
    box-sizing: border-box;
    color: var(--primary-text-color);
    font-family: var(--paper-font-body1_-_font-family, system-ui, -apple-system, sans-serif);
  }
  .layout.offline .remote-deck {
    opacity: 0.42;
    pointer-events: none;
  }

  /* Compact status header */
  .status-bar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    padding: 7px 10px;
    border-radius: 12px;
    background: var(--secondary-background-color, rgba(127, 127, 127, 0.12));
    border: 1px solid var(--divider-color, rgba(127, 127, 127, 0.2));
  }
  .status-left {
    display: flex;
    align-items: center;
    gap: 10px;
    min-width: 0;
  }
  .status-logo {
    width: 34px;
    height: 34px;
    border-radius: 8px;
    background: rgba(127, 127, 127, 0.12);
    display: flex;
    align-items: center;
    justify-content: center;
    overflow: hidden;
    flex-shrink: 0;
    padding: 3px;
    box-sizing: border-box;
  }
  .status-logo:has(img) {
    background: rgba(241, 245, 249, 0.92);
    padding: 2px;
  }
  .status-logo img {
    width: 100%;
    height: 100%;
    object-fit: contain;
  }
  .status-logo svg {
    width: 20px;
    height: 20px;
    color: var(--secondary-text-color);
  }
  .status-text {
    min-width: 0;
  }
  .status-title {
    font-size: 0.92rem;
    font-weight: 600;
    color: var(--primary-text-color);
    line-height: 1.2;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .status-channel {
    font-size: 0.78rem;
    color: var(--secondary-text-color);
    line-height: 1.25;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .status-badges {
    display: flex;
    align-items: center;
    gap: 6px;
    flex-shrink: 0;
  }
  .led-pill {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    font-size: 0.66rem;
    font-weight: 700;
    letter-spacing: 0.07em;
    padding: 3px 8px;
    border-radius: 999px;
  }
  .led-rec {
    background: rgba(229, 57, 53, 0.18);
    color: #ef5350;
    border: 1px solid rgba(229, 57, 53, 0.5);
  }
  .led-rec::before {
    content: "";
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: #ff3b30;
    box-shadow: 0 0 7px #ff3b30;
  }
  .led-paused {
    background: rgba(206, 179, 82, 0.2);
    color: #d8c064;
    border: 1px solid rgba(206, 179, 82, 0.5);
  }
  .led-trick {
    background: rgba(79, 195, 247, 0.16);
    color: #64b5f6;
    border: 1px solid rgba(79, 195, 247, 0.45);
  }
  .led-offline {
    background: rgba(127, 127, 127, 0.14);
    color: var(--secondary-text-color);
    border: 1px solid var(--divider-color, rgba(127, 127, 127, 0.2));
  }

  /* Sculpted peanut hardware shell floating inside ha-card */
  .peanut-shell {
    position: relative;
    width: 100%;
    max-width: 368px;
    margin: 0 auto;
    padding: 26px 22px 32px;
    box-sizing: border-box;
    filter: drop-shadow(0 6px 14px rgba(0, 0, 0, 0.35));
    color: #f1f3f5;
  }
  .peanut-bg {
    position: absolute;
    inset: 0;
    width: 100%;
    height: 100%;
    pointer-events: none;
    z-index: 0;
  }
  .peanut-bg-h {
    display: none;
  }
  .remote-deck {
    position: relative;
    z-index: 1;
    display: flex;
    flex-direction: column;
    gap: 14px;
  }

  /* Tactile hardware button base */
  button.hw {
    appearance: none;
    border: 1px solid rgba(0, 0, 0, 0.72);
    color: #eceff4;
    font: inherit;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    user-select: none;
    -webkit-tap-highlight-color: transparent;
    transition: filter 90ms ease, transform 70ms ease, box-shadow 70ms ease;
    background: linear-gradient(180deg, #434750 0%, #2a2d34 55%, #1e2127 100%);
    box-shadow:
      0 3px 5px rgba(0, 0, 0, 0.55),
      inset 0 1px 1px rgba(255, 255, 255, 0.24),
      inset 0 -1px 2px rgba(0, 0, 0, 0.5);
  }
  button.hw:hover {
    filter: brightness(1.13);
  }
  button.hw:active {
    transform: translateY(1px) scale(0.97);
    box-shadow:
      0 1px 2px rgba(0, 0, 0, 0.65),
      inset 0 2px 4px rgba(0, 0, 0, 0.65);
  }
  button.hw:focus-visible {
    outline: 2px solid #4fc3f7;
    outline-offset: 2px;
  }
  button.hw svg {
    width: 20px;
    height: 20px;
    flex-shrink: 0;
  }

  /* Contoured arched crown: Live TV / Info (left) | TiVo Bubble (apex) | Guide / My Shows (right) */
  .crown {
    display: grid;
    grid-template-columns: 78px auto 78px;
    align-items: start;
    justify-content: center;
    gap: 8px;
    padding: 0 12px;
  }
  .crown-col {
    display: flex;
    flex-direction: column;
    gap: 7px;
    margin-top: 18px;
  }
  button.crown-btn {
    min-height: 29px;
    padding: 4px 6px;
    font-size: 0.62rem;
    font-weight: 700;
    letter-spacing: 0.03em;
    text-transform: uppercase;
    white-space: nowrap;
  }
  button.crown-tl {
    border-radius: 20px 11px 11px 13px;
    margin-left: 8px;
  }
  button.crown-bl {
    border-radius: 13px 11px 11px 18px;
  }
  button.crown-tr {
    border-radius: 11px 20px 13px 11px;
    margin-right: 8px;
  }
  button.crown-br {
    border-radius: 11px 13px 18px 11px;
  }
  button.tivo-bubble {
    width: 112px;
    height: 70px;
    border-radius: 50% / 44%;
    padding: 5px 9px;
    background: radial-gradient(ellipse at 50% 20%, #3a3e47 0%, #121418 54%, #040506 100%);
    border: 2.5px solid #9aa2ae;
    box-shadow:
      0 5px 12px rgba(0, 0, 0, 0.7),
      inset 0 2px 5px rgba(255, 255, 255, 0.3),
      inset 0 -4px 7px rgba(0, 0, 0, 0.85);
  }
  button.tivo-bubble svg.tivo-wordmark {
    width: 90px;
    height: 56px;
  }

  /* Main two-cluster body */
  .clusters {
    display: flex;
    flex-direction: column;
    gap: 14px;
    align-items: center;
  }
  .cluster {
    width: 100%;
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 14px;
  }

  /* Navigation cluster: Clear/Last | Sculpted Circular D-Pad | Blue CH Rocker */
  .nav-row {
    display: grid;
    grid-template-columns: 52px 182px 52px;
    align-items: center;
    justify-content: center;
    gap: 10px;
  }
  .side-stack {
    display: flex;
    flex-direction: column;
    gap: 12px;
    align-items: stretch;
  }
  button.oval-sm {
    min-height: 36px;
    padding: 4px 5px;
    font-size: 0.64rem;
    font-weight: 700;
    letter-spacing: 0.03em;
    text-transform: uppercase;
  }
  button.side-top {
    border-radius: 18px 14px 12px 16px;
  }
  button.side-bot {
    border-radius: 16px 12px 14px 18px;
  }

  /* Classic TiVo blue Channel seesaw rocker */
  .ch-rocker {
    display: flex;
    flex-direction: column;
    border-radius: 26px;
    padding: 3px;
    background: #101216;
    box-shadow:
      inset 0 2px 6px rgba(0, 0, 0, 0.88),
      0 1px 0 rgba(255, 255, 255, 0.08);
    gap: 1px;
  }
  .ch-rocker button.hw {
    border: 1px solid rgba(8, 28, 54, 0.85);
    background: linear-gradient(180deg, #3f7ec0 0%, #25568d 56%, #1a3f6b 100%);
    min-height: 44px;
    padding: 4px;
    color: #eef6ff;
    box-shadow:
      0 2px 4px rgba(0, 0, 0, 0.5),
      inset 0 1px 1px rgba(255, 255, 255, 0.36);
  }
  .ch-rocker .ch-up {
    border-radius: 23px 23px 5px 5px;
  }
  .ch-rocker .ch-down {
    border-radius: 5px 5px 23px 23px;
  }
  .ch-rocker-mid {
    font-size: 0.6rem;
    font-weight: 800;
    letter-spacing: 0.09em;
    color: #a6cbf4;
    text-align: center;
    line-height: 1.35;
    background: linear-gradient(180deg, #1a3a61 0%, #152e4d 100%);
    padding: 1px 0;
  }

  /* Factory-style continuous circular D-pad ring + brushed-silver SELECT dome */
  .ring-well {
    position: relative;
    width: 182px;
    height: 182px;
    border-radius: 50%;
    background: #0d0f13;
    box-shadow:
      inset 0 3px 9px rgba(0, 0, 0, 0.9),
      0 1px 0 rgba(255, 255, 255, 0.12);
    padding: 6px;
    box-sizing: border-box;
  }
  .ring-petals {
    position: relative;
    width: 100%;
    height: 100%;
    border-radius: 50%;
    overflow: hidden;
    background: #0d0f13;
  }
  .ring-petals button.petal {
    position: absolute;
    inset: 0;
    width: 100%;
    height: 100%;
    border: none;
    border-radius: 50%;
    padding: 0;
    background: radial-gradient(circle at 50% 42%, #3f444e 0%, #282b33 62%, #1b1d23 100%);
    box-shadow: inset 0 2px 3px rgba(255, 255, 255, 0.2), inset 0 -3px 6px rgba(0, 0, 0, 0.65);
  }
  .ring-petals button.petal:active {
    transform: none;
    filter: brightness(0.86);
  }
  .ring-petals button.petal svg {
    width: 21px;
    height: 21px;
    position: absolute;
  }
  .petal-n {
    clip-path: polygon(50% 48%, 2% 0%, 98% 0%);
  }
  .petal-n svg {
    top: 13px;
    left: 50%;
    transform: translateX(-50%);
  }
  .petal-s {
    clip-path: polygon(50% 52%, 98% 100%, 2% 100%);
  }
  .petal-s svg {
    bottom: 13px;
    left: 50%;
    transform: translateX(-50%);
  }
  .petal-w {
    clip-path: polygon(48% 50%, 0% 98%, 0% 2%);
  }
  .petal-w svg {
    left: 13px;
    top: 50%;
    transform: translateY(-50%);
  }
  .petal-e {
    clip-path: polygon(52% 50%, 100% 2%, 100% 98%);
  }
  .petal-e svg {
    right: 13px;
    top: 50%;
    transform: translateY(-50%);
  }
  .ring-well button.select-dome {
    position: absolute;
    top: 50%;
    left: 50%;
    transform: translate(-50%, -50%);
    width: 66px;
    height: 66px;
    z-index: 2;
    border-radius: 50%;
    font-size: 0.68rem;
    font-weight: 800;
    letter-spacing: 0.04em;
    color: #f3f6fa;
    text-shadow: 0 1px 2px rgba(0, 0, 0, 0.55);
    text-transform: uppercase;
    border: 3px solid #101216;
    background: radial-gradient(circle at 38% 30%, #98a0ac 0%, #6d7480 56%, #4b515b 100%);
    box-shadow:
      0 3px 6px rgba(0, 0, 0, 0.7),
      inset 0 1px 2px rgba(255, 255, 255, 0.45),
      inset 0 -2px 4px rgba(0, 0, 0, 0.45);
  }
  .ring-well button.select-dome:active {
    transform: translate(-50%, -48%) scale(0.96);
  }

  /* Contoured factory Thumbs paddles + smaller recessed red REC dot in the waist */
  .thumbs-row {
    display: grid;
    grid-template-columns: 62px 34px 62px;
    align-items: center;
    justify-content: center;
    gap: 16px;
    padding: 2px 0;
  }
  button.thumb-down,
  button.thumb-up {
    min-height: 46px;
    color: #ffffff;
  }
  button.thumb-down svg,
  button.thumb-up svg {
    width: 23px;
    height: 23px;
  }
  button.thumb-down {
    border-radius: 26px 18px 18px 26px / 23px 20px 20px 23px;
    border-color: #5a1210;
    background: linear-gradient(180deg, #e54840 0%, #b8231c 60%, #8c1712 100%);
    box-shadow:
      0 3px 6px rgba(0, 0, 0, 0.55),
      inset 0 1px 1px rgba(255, 255, 255, 0.35);
  }
  button.thumb-up {
    border-radius: 18px 26px 26px 18px / 20px 23px 23px 20px;
    border-color: #124a1e;
    background: linear-gradient(180deg, #43b856 0%, #268937 60%, #1a6627 100%);
    box-shadow:
      0 3px 6px rgba(0, 0, 0, 0.55),
      inset 0 1px 1px rgba(255, 255, 255, 0.35);
  }
  button.rec-dot {
    width: 32px;
    height: 32px;
    border-radius: 50%;
    margin: 0 auto;
    border: 2px solid #591616;
    background: radial-gradient(circle at 38% 30%, #ff5e57 0%, #d41c17 60%, #8e0f0c 100%);
    box-shadow:
      0 2px 4px rgba(0, 0, 0, 0.6),
      inset 0 1px 2px rgba(255, 255, 255, 0.45);
    font-size: 0.52rem;
    font-weight: 800;
    letter-spacing: 0.04em;
    color: #fff;
  }

  /* TiVo Premiere trick-play: circular muted-yellow Pause inside a 4-button squircle footprint */
  .trickplay-wrap {
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 11px;
  }
  .pause-squircle {
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 6px;
    padding: 10px 11px;
    border-radius: 42px;
    background: radial-gradient(circle at 50% 42%, #1d2026 0%, #101216 100%);
    box-shadow:
      inset 0 3px 8px rgba(0, 0, 0, 0.86),
      0 1px 0 rgba(255, 255, 255, 0.1);
  }
  .tp-mid {
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 7px;
  }
  .pause-squircle button.tp-play {
    width: 108px;
    height: 40px;
    border-radius: 24px 24px 10px 10px / 22px 22px 8px 8px;
    color: #5ee074;
  }
  .pause-squircle button.tp-slow {
    width: 108px;
    height: 40px;
    border-radius: 10px 10px 24px 24px / 8px 8px 22px 22px;
    color: #d6dde6;
  }
  .pause-squircle button.tp-rew {
    width: 48px;
    height: 68px;
    border-radius: 26px 10px 10px 26px / 28px 10px 10px 28px;
    color: #e2cb74;
  }
  .pause-squircle button.tp-ffwd {
    width: 48px;
    height: 68px;
    border-radius: 10px 26px 26px 10px / 10px 28px 28px 10px;
    color: #e2cb74;
  }
  /* Concave muted-yellow center Pause button with dark bars (factory TiVo Premiere style) */
  .pause-squircle button.tp-pause {
    width: 64px;
    height: 64px;
    border-radius: 50%;
    color: #1c1a12;
    border: 2px solid #726122;
    background: radial-gradient(circle at 50% 64%, #dec975 0%, #c5ad4e 56%, #9d8630 100%);
    box-shadow:
      0 3px 6px rgba(0, 0, 0, 0.65),
      inset 0 3px 6px rgba(84, 68, 16, 0.52),
      inset 0 -2px 3px rgba(255, 245, 200, 0.35);
  }
  .pause-squircle button.tp-pause svg {
    width: 24px;
    height: 24px;
  }

  /* Contoured Replay / Advance buttons curving along the peanut base */
  .skip-row {
    display: grid;
    grid-template-columns: 94px 94px;
    gap: 14px;
    justify-content: center;
  }
  button.skip-btn {
    min-height: 35px;
    padding: 4px 10px;
    gap: 5px;
    font-size: 0.7rem;
    font-weight: 700;
    letter-spacing: 0.03em;
  }
  button.skip-left {
    border-radius: 16px 18px 14px 24px;
  }
  button.skip-right {
    border-radius: 18px 16px 24px 14px;
  }
  button.skip-btn svg {
    width: 16px;
    height: 16px;
  }

  /* Auto-populated Favorites preset tray */
  .favorites-wrap {
    display: flex;
    flex-direction: column;
    gap: 8px;
    padding-top: 8px;
    border-top: 1px solid var(--divider-color, rgba(127, 127, 127, 0.2));
  }
  .favorites-label {
    font-size: 0.68rem;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.08em;
    color: var(--secondary-text-color);
  }
  /* Flex, because a grid can't center a partly filled last row. The column
     count comes from the card's width and keeps tiles at least 76px wide. */
  .favorites-grid {
    --fav-cols: 2;
    display: flex;
    flex-wrap: wrap;
    justify-content: center;
    gap: 8px;
  }
  @container (min-width: 266px) { .favorites-grid { --fav-cols: 3; } }
  @container (min-width: 350px) { .favorites-grid { --fav-cols: 4; } }
  @container (min-width: 442px) { .favorites-grid { --fav-cols: 5; } }
  @container (min-width: 526px) { .favorites-grid { --fav-cols: 6; } }
  @container (min-width: 610px) { .favorites-grid { --fav-cols: 7; } }
  @container (min-width: 694px) { .favorites-grid { --fav-cols: 8; } }
  @container (min-width: 778px) { .favorites-grid { --fav-cols: 9; } }
  @container (min-width: 862px) { .favorites-grid { --fav-cols: 10; } }
  button.fav-tile {
    box-sizing: border-box;
    /* The 0.1px keeps rounding from wrapping a full row early. */
    flex: 0 0 calc((100% - (var(--fav-cols) - 1) * 8px) / var(--fav-cols) - 0.1px);
    min-width: 0;
    border-radius: 12px;
    flex-direction: column;
    padding: 7px 6px;
    min-height: 62px;
    gap: 4px;
    text-align: center;
  }
  .fav-logo {
    height: 36px;
    max-width: 56px;
    object-fit: contain;
    background: rgba(241, 245, 249, 0.92);
    border-radius: 8px;
    padding: 3px;
    box-sizing: border-box;
  }
  .fav-ch {
    font-size: 0.9rem;
    font-weight: 800;
    line-height: 1.1;
  }
  .fav-name {
    font-size: 0.7rem;
    color: #b4becb;
    max-width: 100%;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  /* Error & empty state */
  .error-banner {
    font-size: 0.78rem;
    padding: 7px 10px;
    border-radius: 10px;
    background: rgba(229, 57, 53, 0.16);
    color: var(--error-color, #ef5350);
    border: 1px solid rgba(229, 57, 53, 0.45);
  }
  .empty-state {
    padding: 20px 12px;
    text-align: center;
    color: var(--secondary-text-color);
    font-size: 0.9rem;
  }

  /* Wide dashboard layout: horizontal dual-pod peanut with Navigation (left) + Trick-Play (right) */
  @container (min-width: 510px) {
    .peanut-shell {
      max-width: 630px;
      padding: 26px 38px 26px;
    }
    .crown-col {
      margin-top: 2px;
    }
    .peanut-bg-v {
      display: none;
    }
    .peanut-bg-h {
      display: block;
    }
    .clusters {
      display: grid;
      grid-template-columns: minmax(0, 1.25fr) minmax(0, 1fr);
      align-items: center;
      gap: 18px;
    }
  }

  @container (max-width: 360px) {
    .layout { padding: 10px; gap: 10px; }
    .peanut-shell { padding: 18px 12px 24px; }
    .crown { grid-template-columns: 70px auto 70px; gap: 6px; padding: 0; }
    button.crown-btn { font-size: 0.58rem; padding: 3px 5px; }
    .nav-row { grid-template-columns: 44px 156px 44px; gap: 6px; }
    .ring-well { width: 156px; height: 156px; }
    .ring-well button.select-dome { width: 56px; height: 56px; font-size: 0.62rem; }
    .pause-squircle { padding: 8px 9px; border-radius: 36px; gap: 5px; }
    .pause-squircle button.tp-play, .pause-squircle button.tp-slow { width: 92px; height: 35px; }
    .pause-squircle button.tp-rew, .pause-squircle button.tp-ffwd { width: 42px; height: 58px; }
    .pause-squircle button.tp-pause { width: 56px; height: 56px; }
    .thumbs-row { grid-template-columns: 54px 30px 54px; gap: 12px; }
    button.thumb-down, button.thumb-up { min-height: 40px; }
    button.rec-dot { width: 28px; height: 28px; font-size: 0.48rem; }
    .skip-row { grid-template-columns: 82px 82px; gap: 10px; }
    button.tivo-bubble { width: 98px; height: 62px; }
    button.tivo-bubble svg.tivo-wordmark { width: 80px; height: 50px; }
  }

  /* The card picker previews at about 290px. The outline stretches with the
     card but the buttons don't, so widen one and tighten the other. */
  @container (max-width: 315px) {
    .peanut-shell { width: auto; margin: 0 -6px; padding: 18px 6px 24px; }
    .crown { grid-template-columns: 76px auto 76px; gap: 5px; }
    button.crown-btn { padding: 3px 2px; letter-spacing: 0; }
    button.tivo-bubble { width: 84px; height: 56px; padding: 4px 6px; }
    button.tivo-bubble svg.tivo-wordmark { width: 70px; height: 44px; }
    .nav-row { grid-template-columns: 44px 144px 44px; gap: 5px; }
    .ring-well { width: 144px; height: 144px; }
    button.oval-sm { padding: 4px 1px; letter-spacing: 0; }
    .ring-well button.select-dome { padding: 0; letter-spacing: 0; }
    button.rec-dot { padding: 0; letter-spacing: 0; }
  }
`;

// ── Browser-only custom element registration ─────────────────────────────────

if (typeof HTMLElement !== "undefined") {
  class TivoRemoteCardEditor extends HTMLElement {
    // Light DOM avoids shadow-DOM isolation issues with ha-entity-picker.

    setConfig(config) {
      this._config = { ...config };
      if (!this._built) {
        this._built = true;
        this._init();
      } else {
        this._syncFields();
      }
    }

    set hass(hass) {
      this._hass = hass;
      if (!this._built) {
        this._built = true;
        this._init();
      } else {
        for (const el of this._fields) {
          el.hass = hass;
        }
      }
    }

    _fire(update) {
      this._config = { ...this._config, ...update };
      this.dispatchEvent(
        new CustomEvent("config-changed", {
          detail: { config: this._config },
          bubbles: true,
          composed: true,
        })
      );
    }

    _syncFields() {
      this._entityPicker.value = this._config?.entity ?? "";
      this._titleField.value = this._config?.title ?? "";
      this._headerField.value = this._config?.show_header !== false;
      this._favoritesField.value = this._config?.show_favorites !== false;
    }

    _init() {
      this._fields = [];

      const picker = document.createElement("ha-entity-picker");
      picker.label = "TiVo remote entity";
      picker.includeDomains = ["remote"];
      picker.entityFilter = (state) => isTivoRemoteEntity(this._hass, state);
      picker.allowCustomEntity = false;
      picker.style.cssText = "display:block;padding:0 16px 16px";
      picker.addEventListener("value-changed", (e) => {
        this._fire({ entity: e.detail.value ?? "" });
      });
      this._entityPicker = picker;
      this._fields.push(picker);
      this.appendChild(picker);

      const title = document.createElement("ha-selector");
      title.label = "Title (optional)";
      title.selector = { text: {} };
      title.style.cssText = "display:block;padding:0 16px 16px";
      title.addEventListener("value-changed", (e) => {
        const val = String(e.detail.value ?? "").trim();
        this._fire({ title: val || undefined });
      });
      this._titleField = title;
      this._fields.push(title);
      this.appendChild(title);

      const addToggle = (label, key) => {
        const el = document.createElement("ha-selector");
        el.label = label;
        el.selector = { boolean: {} };
        el.style.cssText = "display:block;padding:0 16px 16px";
        el.addEventListener("value-changed", (e) => {
          this._fire({ [key]: Boolean(e.detail.value) });
        });
        this._fields.push(el);
        this.appendChild(el);
        return el;
      };

      this._headerField = addToggle("Show status bar", "show_header");
      this._favoritesField = addToggle("Show favorite channels", "show_favorites");

      if (this._hass) {
        for (const el of this._fields) el.hass = this._hass;
      }
      this._syncFields();
    }
  }

  class TivoRemoteCard extends HTMLElement {
    constructor() {
      super();
      this.attachShadow({ mode: "open" });
      this._errorMessage = "";
      this._errorTimer = null;
      this._lastSig = null;
    }

    static getConfigElement() {
      return document.createElement("tivo-remote-card-editor");
    }

    static getStubConfig(hass) {
      let entity = "";
      if (hass?.entities) {
        const match = Object.keys(hass.entities).find((id) => isOwnRemoteEntity(hass, id));
        if (match) entity = match;
      }
      return {
        entity,
        show_header: true,
        show_favorites: true,
      };
    }

    setConfig(config) {
      if (!config) throw new Error("Invalid configuration");
      this._config = {
        show_header: true,
        show_favorites: true,
        ...config,
      };
      this._lastSig = null;
      this._render();
    }

    set hass(hass) {
      this._hass = hass;
      if (!this._config) return;
      const sig = computeRenderSignature(hass, this._config, this._errorMessage);
      if (sig === this._lastSig) return;
      this._lastSig = sig;
      this._render();
    }

    disconnectedCallback() {
      if (this._errorTimer) {
        clearTimeout(this._errorTimer);
        this._errorTimer = null;
      }
    }

    _showError(message) {
      this._errorMessage = String(message || "Command failed");
      if (this._errorTimer) clearTimeout(this._errorTimer);
      this._errorTimer = setTimeout(() => {
        this._errorMessage = "";
        this._errorTimer = null;
        this._lastSig = null;
        this._render();
      }, 4000);
      this._lastSig = null;
      this._render();
    }

    async _sendCommand(command) {
      if (!this._hass || !this._config?.entity) return;
      try {
        await this._hass.callService("remote", "send_command", {
          entity_id: this._config.entity,
          command,
        });
      } catch (err) {
        this._showError(err?.message ?? "Command failed");
      }
    }

    async _pressFavorite(entityId) {
      if (!this._hass || !entityId) return;
      try {
        await this._hass.callService("button", "press", {
          entity_id: entityId,
        });
      } catch (err) {
        this._showError(err?.message ?? "Could not tune favorite channel");
      }
    }

    _render() {
      const entityId = this._config.entity;
      const states = this._hass?.states ?? {};
      const remoteState = entityId ? states[entityId] : null;

      if (!entityId || !remoteState) {
        this.shadowRoot.innerHTML = `
          <style>${STYLES}</style>
          <ha-card>
            <div class="layout">
              <div class="empty-state">
                ${entityId ? `Entity not found: ${esc(entityId)}` : "Select a TiVo remote entity in the card editor."}
              </div>
            </div>
          </ha-card>
        `;
        return;
      }

      const siblings = discoverDeviceEntities(this._hass, entityId);
      const channelState = siblings.channelEntityId ? states[siblings.channelEntityId] : null;
      const recordingState = siblings.recordingEntityId
        ? states[siblings.recordingEntityId]
        : null;

      const deviceName = remoteState.attributes?.friendly_name ?? "TiVo";
      const title = this._config.title || deviceName;
      const summary = formatChannelSummary(remoteState, channelState);
      const playbackBadge =
        summary.unavailable || remoteState.state === "off"
          ? null
          : formatPlaybackBadge(channelState);
      const isRecording = recordingState?.state === "on";
      const showFavorites =
        this._config.show_favorites !== false && siblings.favoriteButtonIds.length > 0;

      const headerHtml =
        this._config.show_header === false
          ? ""
          : `
            <div class="status-bar">
              <div class="status-left">
                <div class="status-logo">
                  ${
                    summary.logo
                      ? `<img src="${esc(summary.logo)}" alt="${esc(summary.text)}" />`
                      : ICONS.tv
                  }
                </div>
                <div class="status-text">
                  <div class="status-title">${esc(title)}</div>
                  <div class="status-channel">${esc(summary.text)}</div>
                </div>
              </div>
              <div class="status-badges">
                ${playbackBadge ? `<span class="led-pill ${esc(playbackBadge.cls)}">${esc(playbackBadge.label)}</span>` : ""}
                ${isRecording ? `<span class="led-pill led-rec" title="Tuner recording">REC</span>` : ""}
                ${summary.unavailable ? `<span class="led-pill led-offline">OFFLINE</span>` : ""}
              </div>
            </div>
          `;

      const favoritesHtml = !showFavorites
        ? ""
        : `
          <div class="favorites-wrap">
            <div class="favorites-label">Favorites</div>
            <div class="favorites-grid" role="group" aria-label="Favorite channels">
              ${siblings.favoriteButtonIds
                .map((bid) => {
                  const bs = states[bid];
                  const label = favoriteLabel(bs, deviceName);
                  const ch = bs?.attributes?.channel ?? "";
                  const logo = bs?.attributes?.entity_picture ?? "";
                  return `
                    <button type="button" class="hw fav-tile" data-fav="${esc(bid)}" title="${esc(label)}${ch ? ` (${esc(ch)})` : ""}" aria-label="Tune ${esc(label)}">
                      ${
                        logo
                          ? `<img class="fav-logo" src="${esc(logo)}" alt="${esc(label)}" />`
                          : `<span class="fav-ch">${esc(ch || label)}</span>`
                      }
                      <span class="fav-name">${esc(label)}</span>
                    </button>
                  `;
                })
                .join("")}
            </div>
          </div>
        `;

      this.shadowRoot.innerHTML = `
        <style>${STYLES}</style>
        <ha-card>
          <div class="layout${summary.unavailable ? " offline" : ""}">
            ${headerHtml}
            ${this._errorMessage ? `<div class="error-banner" role="alert">${esc(this._errorMessage)}</div>` : ""}

            <div class="peanut-shell">
              ${ICONS.peanutBgVertical}
              ${ICONS.peanutBgHorizontal}
              <div class="remote-deck">
                <div class="crown" role="group" aria-label="TiVo screens">
                  <div class="crown-col">
                    <button type="button" class="hw crown-btn crown-tl" data-cmd="LIVETV" aria-label="Live TV">Live TV</button>
                    <button type="button" class="hw crown-btn crown-bl" data-cmd="INFO" aria-label="Info" title="Info">Info</button>
                  </div>
                  <button type="button" class="hw tivo-bubble" data-cmd="TIVO" aria-label="TiVo Central" title="TiVo Central">
                    ${ICONS.tivoWordmark}
                  </button>
                  <div class="crown-col">
                    <button type="button" class="hw crown-btn crown-tr" data-cmd="GUIDE" aria-label="Guide">Guide</button>
                    <button type="button" class="hw crown-btn crown-br" data-cmd="NOWSHOWING" aria-label="My Shows" title="My Shows">My Shows</button>
                  </div>
                </div>

                <div class="clusters">
                  <div class="cluster cluster-nav">
                    <div class="nav-row">
                      <div class="side-stack">
                        <button type="button" class="hw oval-sm side-top" data-cmd="CLEAR" aria-label="Clear" title="Clear / Dismiss">Clear</button>
                        <button type="button" class="hw oval-sm side-bot" data-cmd="ENTER" aria-label="Last channel" title="Enter / Last channel">Last</button>
                      </div>

                      <div class="ring-well" role="group" aria-label="Navigation">
                        <div class="ring-petals">
                          <button type="button" class="hw petal petal-n" data-cmd="UP" aria-label="Up">${ICONS.triUp}</button>
                          <button type="button" class="hw petal petal-w" data-cmd="LEFT" aria-label="Left">${ICONS.triLeft}</button>
                          <button type="button" class="hw petal petal-e" data-cmd="RIGHT" aria-label="Right">${ICONS.triRight}</button>
                          <button type="button" class="hw petal petal-s" data-cmd="DOWN" aria-label="Down">${ICONS.triDown}</button>
                        </div>
                        <button type="button" class="hw select-dome" data-cmd="SELECT" aria-label="Select">Select</button>
                      </div>

                      <div class="ch-rocker" role="group" aria-label="Channel">
                        <button type="button" class="hw ch-up" data-cmd="CHANNELUP" aria-label="Channel up">${ICONS.triUp}</button>
                        <div class="ch-rocker-mid">CH</div>
                        <button type="button" class="hw ch-down" data-cmd="CHANNELDOWN" aria-label="Channel down">${ICONS.triDown}</button>
                      </div>
                    </div>

                    <div class="thumbs-row" role="group" aria-label="Ratings and record">
                      <button type="button" class="hw thumb-down" data-cmd="THUMBSDOWN" aria-label="Thumbs down" title="Thumbs down">${ICONS.thumbsDown}</button>
                      <button type="button" class="hw rec-dot" data-cmd="RECORD" aria-label="Record" title="Record">REC</button>
                      <button type="button" class="hw thumb-up" data-cmd="THUMBSUP" aria-label="Thumbs up" title="Thumbs up">${ICONS.thumbsUp}</button>
                    </div>
                  </div>

                  <div class="cluster cluster-trickplay">
                    <div class="trickplay-wrap">
                      <div class="pause-squircle" role="group" aria-label="Trick-play transport">
                        <button type="button" class="hw tp-play" data-cmd="PLAY" aria-label="Play" title="Play">${ICONS.play}</button>
                        <div class="tp-mid">
                          <button type="button" class="hw tp-rew" data-cmd="REVERSE" aria-label="Rewind" title="Rewind">${ICONS.rewind}</button>
                          <button type="button" class="hw tp-pause" data-cmd="PAUSE" aria-label="Pause" title="Pause">${ICONS.pause}</button>
                          <button type="button" class="hw tp-ffwd" data-cmd="FORWARD" aria-label="Fast forward" title="Fast forward">${ICONS.forward}</button>
                        </div>
                        <button type="button" class="hw tp-slow" data-cmd="SLOW" aria-label="Slow motion" title="Slow motion">${ICONS.slow}</button>
                      </div>

                      <div class="skip-row" role="group" aria-label="Replay and advance">
                        <button type="button" class="hw skip-btn skip-left" data-cmd="REPLAY" aria-label="Instant replay 8 seconds" title="Replay 8s">${ICONS.replay}<span>Replay</span></button>
                        <button type="button" class="hw skip-btn skip-right" data-cmd="ADVANCE" aria-label="Advance 30 seconds" title="Advance 30s"><span>Advance</span>${ICONS.advance}</button>
                      </div>
                    </div>
                  </div>
                </div>
              </div>
            </div>

            ${favoritesHtml}
          </div>
        </ha-card>
      `;

      const headerImg = this.shadowRoot.querySelector(".status-logo img");
      if (headerImg) {
        headerImg.addEventListener("error", () => {
          headerImg.parentElement.innerHTML = ICONS.tv;
        });
      }
      this.shadowRoot.querySelectorAll(".fav-tile img").forEach((img) => {
        img.addEventListener("error", () => {
          const btn = img.closest(".fav-tile");
          const ch = states[btn?.dataset?.fav]?.attributes?.channel ?? "";
          const badge = document.createElement("span");
          badge.className = "fav-ch";
          badge.textContent = ch || img.alt;
          img.replaceWith(badge);
        });
      });

      this.shadowRoot.querySelectorAll("button[data-cmd]").forEach((btn) => {
        btn.addEventListener("click", () => this._sendCommand(btn.dataset.cmd));
      });
      this.shadowRoot.querySelectorAll("button[data-fav]").forEach((btn) => {
        btn.addEventListener("click", () => this._pressFavorite(btn.dataset.fav));
      });
    }

    getCardSize() {
      let size = 9;
      if (this._config?.show_header !== false) size += 1;
      if (this._config?.show_favorites !== false && this._hass && this._config?.entity) {
        const favCount = discoverDeviceEntities(this._hass, this._config.entity).favoriteButtonIds
          .length;
        if (favCount > 0) size += 1 + Math.ceil(favCount / 3);
      }
      return size;
    }

    getGridOptions() {
      return { ...DEFAULT_GRID_OPTIONS };
    }
  }

  // Idempotent define covering both double-loads and HA's scoped custom-element
  // registry polyfill race during bootstrap.
  const defineElement = (tag, cls) => {
    const registry = customElements;
    if (!registry.get(tag)) registry.define(tag, cls);
    registry.whenDefined("home-assistant").then(() => {
      if (customElements !== registry && !customElements.get(tag)) {
        customElements.define(tag, cls);
      }
    });
  };

  defineElement("tivo-remote-card-editor", TivoRemoteCardEditor);
  defineElement("tivo-remote-card", TivoRemoteCard);

  window.customCards ??= [];
  if (!window.customCards.some((c) => c.type === "tivo-remote-card")) {
    window.customCards.push({
      type: "tivo-remote-card",
      name: "TiVo Remote",
      description:
        "Skeuomorphic TiVo peanut remote with D-pad ring, Pause circle, channel rocker, live status bar, and favorite presets.",
      documentationURL: "https://github.com/eklundjon/ha-tivo",
      getEntitySuggestion: (hass, entityId) =>
        isOwnRemoteEntity(hass, entityId)
          ? { config: { type: "custom:tivo-remote-card", entity: entityId } }
          : null,
    });
  }
}
