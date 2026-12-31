import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  computeRenderSignature,
  discoverDeviceEntities,
  esc,
  favoriteLabel,
  formatChannelSummary,
  formatPlaybackBadge,
  isOwnRemoteEntity,
  isTivoRemoteEntity,
} from "../../custom_components/tivo/www/tivo-remote-card.js";

function makeHass() {
  return {
    entities: {
      "remote.living_room_hypnotoad": {
        device_id: "dev-tivo-1",
        platform: "tivo",
      },
      "sensor.living_room_hypnotoad_active_recordings": {
        device_id: "dev-tivo-1",
        platform: "tivo",
        translation_key: "active_recordings",
      },
      "sensor.living_room_hypnotoad_disk_usage": {
        device_id: "dev-tivo-1",
        platform: "tivo",
        translation_key: "disk_usage",
      },
      "sensor.living_room_hypnotoad_channel": {
        device_id: "dev-tivo-1",
        platform: "tivo",
        translation_key: "channel",
      },
      "binary_sensor.living_room_hypnotoad_recording": {
        device_id: "dev-tivo-1",
        platform: "tivo",
      },
      "button.living_room_hypnotoad_wgn": {
        device_id: "dev-tivo-1",
        platform: "tivo",
      },
      "button.living_room_hypnotoad_abc_7": {
        device_id: "dev-tivo-1",
        platform: "tivo",
      },
      "button.living_room_hypnotoad_disabled": {
        device_id: "dev-tivo-1",
        platform: "tivo",
        disabled_by: "user",
      },
      "remote.apple_tv": {
        device_id: "dev-atv",
        platform: "apple_tv",
      },
    },
    states: {
      "remote.living_room_hypnotoad": {
        entity_id: "remote.living_room_hypnotoad",
        state: "on",
        attributes: { friendly_name: "Hypnotoad" },
      },
      "sensor.living_room_hypnotoad_channel": {
        entity_id: "sensor.living_room_hypnotoad_channel",
        state: "7.1",
        attributes: {
          reason: "LOCAL",
          channel_name: "ABC 7",
          entity_picture: "/local/abc7.png",
        },
      },
      "binary_sensor.living_room_hypnotoad_recording": {
        entity_id: "binary_sensor.living_room_hypnotoad_recording",
        state: "off",
        attributes: {},
      },
      "button.living_room_hypnotoad_wgn": {
        entity_id: "button.living_room_hypnotoad_wgn",
        state: "unknown",
        attributes: { friendly_name: "Hypnotoad WGN", channel: "9.1" },
      },
      "button.living_room_hypnotoad_abc_7": {
        entity_id: "button.living_room_hypnotoad_abc_7",
        state: "unknown",
        attributes: {
          friendly_name: "Hypnotoad ABC 7",
          channel: "7.1",
          entity_picture: "/local/abc7.png",
        },
      },
      "remote.apple_tv": {
        entity_id: "remote.apple_tv",
        state: "on",
        attributes: { friendly_name: "Apple TV" },
      },
    },
  };
}

describe("esc", () => {
  it("escapes HTML special characters and nullish inputs", () => {
    assert.equal(esc('<a title="x">&'), "&lt;a title=&quot;x&quot;&gt;&amp;");
    assert.equal(esc(null), "");
    assert.equal(esc(undefined), "");
  });
});

describe("entity filters", () => {
  it("filters TiVo remotes in the picker and strict card-picker suggestions", () => {
    const hass = makeHass();
    assert.equal(isTivoRemoteEntity(hass, hass.states["remote.living_room_hypnotoad"]), true);
    assert.equal(isTivoRemoteEntity(hass, hass.states["remote.apple_tv"]), false);
    assert.equal(
      isTivoRemoteEntity(hass, hass.states["sensor.living_room_hypnotoad_channel"]),
      false
    );

    assert.equal(isOwnRemoteEntity(hass, "remote.living_room_hypnotoad"), true);
    assert.equal(isOwnRemoteEntity(hass, "remote.apple_tv"), false);
    assert.equal(isOwnRemoteEntity(hass, "sensor.living_room_hypnotoad_channel"), false);
  });

  it("degrades gracefully in the picker when hass.entities is unavailable", () => {
    const hass = { states: makeHass().states };
    assert.equal(isTivoRemoteEntity(hass, hass.states["remote.apple_tv"]), true);
    assert.equal(isOwnRemoteEntity(hass, "remote.apple_tv"), false);
  });
});

describe("discoverDeviceEntities", () => {
  it("finds sibling channel, recording, and sorted favorite buttons by device_id", () => {
    const hass = makeHass();
    const siblings = discoverDeviceEntities(hass, "remote.living_room_hypnotoad");
    assert.equal(siblings.channelEntityId, "sensor.living_room_hypnotoad_channel");
    assert.equal(siblings.recordingEntityId, "binary_sensor.living_room_hypnotoad_recording");
    // Sorted numerically by channel (7.1 before 9.1), excluding disabled entities.
    assert.deepEqual(siblings.favoriteButtonIds, [
      "button.living_room_hypnotoad_abc_7",
      "button.living_room_hypnotoad_wgn",
    ]);
  });

  it("falls back to object_id prefix matching when hass.entities is absent", () => {
    const hass = { states: makeHass().states };
    const siblings = discoverDeviceEntities(hass, "remote.living_room_hypnotoad");
    assert.equal(siblings.channelEntityId, "sensor.living_room_hypnotoad_channel");
    assert.equal(siblings.recordingEntityId, "binary_sensor.living_room_hypnotoad_recording");
    assert.deepEqual(siblings.favoriteButtonIds, [
      "button.living_room_hypnotoad_abc_7",
      "button.living_room_hypnotoad_wgn",
    ]);
  });

  it("prefers translation_key === 'channel' even when the channel sensor is renamed", () => {
    const hass = makeHass();
    delete hass.entities["sensor.living_room_hypnotoad_channel"];
    hass.entities["sensor.tivo_tuner_custom"] = {
      device_id: "dev-tivo-1",
      platform: "tivo",
      translation_key: "channel",
    };

    const siblings = discoverDeviceEntities(hass, "remote.living_room_hypnotoad");
    assert.equal(siblings.channelEntityId, "sensor.tivo_tuner_custom");
  });

  it("caches registry scans by hass.entities object identity and invalidates on replacement", () => {
    const base = makeHass();
    let ownKeysCalls = 0;
    const proxiedEntities = new Proxy(base.entities, {
      ownKeys(target) {
        ownKeysCalls += 1;
        return Reflect.ownKeys(target);
      },
    });
    const hass = { entities: proxiedEntities, states: base.states };

    const first = discoverDeviceEntities(hass, "remote.living_room_hypnotoad");
    const second = discoverDeviceEntities(hass, "remote.living_room_hypnotoad");
    assert.equal(ownKeysCalls, 1);
    assert.equal(second.channelEntityId, first.channelEntityId);

    // Replacing hass.entities (as HA does on registry update) rescans cleanly.
    const nextEntities = {
      ...base.entities,
      "sensor.tivo_renamed": {
        device_id: "dev-tivo-1",
        platform: "tivo",
        translation_key: "channel",
      },
    };
    const third = discoverDeviceEntities(
      { entities: nextEntities, states: base.states },
      "remote.living_room_hypnotoad"
    );
    assert.equal(third.channelEntityId, "sensor.tivo_renamed");
  });
});

describe("favoriteLabel and formatChannelSummary", () => {
  it("strips the device friendly-name prefix from favorite labels", () => {
    const hass = makeHass();
    assert.equal(
      favoriteLabel(hass.states["button.living_room_hypnotoad_abc_7"], "Hypnotoad"),
      "ABC 7"
    );
    assert.equal(
      favoriteLabel({ attributes: { friendly_name: "PBS", channel: "11.1" } }, "Hypnotoad"),
      "PBS"
    );
  });

  it("formats live channel, idle, and offline summaries", () => {
    const hass = makeHass();
    assert.deepEqual(
      formatChannelSummary(
        hass.states["remote.living_room_hypnotoad"],
        hass.states["sensor.living_room_hypnotoad_channel"]
      ),
      { text: "Ch 7.1 · ABC 7", logo: "/local/abc7.png", unavailable: false }
    );
    assert.deepEqual(
      formatChannelSummary(
        hass.states["remote.living_room_hypnotoad"],
        { state: "unknown", attributes: {} }
      ),
      { text: "Menu / Idle", logo: null, unavailable: false }
    );
    assert.deepEqual(
      formatChannelSummary(
        { state: "off", attributes: {} },
        hass.states["sensor.living_room_hypnotoad_channel"]
      ),
      { text: "Standby", logo: null, unavailable: false }
    );
    assert.deepEqual(
      formatChannelSummary(
        { state: "unavailable", attributes: {} },
        hass.states["sensor.living_room_hypnotoad_channel"]
      ),
      { text: "Offline", logo: null, unavailable: true }
    );
  });

  it("formats Mind WS live program, recording playback, and playback speed badges", () => {
    const remote = { state: "on", attributes: {} };
    assert.deepEqual(
      formatChannelSummary(remote, {
        state: "7.1",
        attributes: {
          channel_name: "Fox 7",
          program_title: "Good Day Austin",
          playback_type: "liveCache",
          playback_speed: 100,
          entity_picture: "/local/fox7.png",
        },
      }),
      { text: "Good Day Austin · Ch 7.1 (Fox 7)", logo: "/local/fox7.png", unavailable: false }
    );
    assert.deepEqual(
      formatChannelSummary(remote, {
        state: "7.1",
        attributes: {
          program_title: "Community",
          program_subtitle: "Pilot",
          playback_type: "recording",
          playback_speed: 0,
        },
      }),
      { text: "Community · Pilot", logo: null, unavailable: false }
    );
    assert.deepEqual(
      formatChannelSummary(remote, {
        state: "7.1",
        attributes: { playback_type: "loopset" },
      }),
      { text: "Menu / Idle", logo: null, unavailable: false }
    );

    assert.deepEqual(
      formatPlaybackBadge({ attributes: { playback_type: "liveCache", playback_speed: 0 } }),
      { label: "PAUSED", cls: "led-paused" }
    );
    assert.deepEqual(
      formatPlaybackBadge({ attributes: { playback_type: "recording", playback_speed: 1800 } }),
      { label: "FF 18x", cls: "led-trick" }
    );
    assert.deepEqual(
      formatPlaybackBadge({ attributes: { playback_type: "recording", playback_speed: 20 } }),
      { label: "SLOW", cls: "led-trick" }
    );
    assert.equal(
      formatPlaybackBadge({ attributes: { playback_type: "liveCache", playback_speed: 100 } }),
      null
    );
    assert.equal(
      formatPlaybackBadge({ attributes: { playback_type: "idle", playback_speed: 0 } }),
      null
    );
  });
});

describe("computeRenderSignature", () => {
  it("ignores unrelated entity updates and changes on TiVo state and Mind program updates", () => {
    const hass = makeHass();
    const cfg = { entity: "remote.living_room_hypnotoad" };
    const sig1 = computeRenderSignature(hass, cfg, "");

    hass.states["light.kitchen"] = { state: "on", attributes: {} };
    assert.equal(computeRenderSignature(hass, cfg, ""), sig1);

    hass.states["sensor.living_room_hypnotoad_channel"].state = "9.1";
    const sig2 = computeRenderSignature(hass, cfg, "");
    assert.notEqual(sig2, sig1);

    hass.states["sensor.living_room_hypnotoad_channel"].attributes.program_title = "News";
    const sig3 = computeRenderSignature(hass, cfg, "");
    assert.notEqual(sig3, sig2);

    hass.states["sensor.living_room_hypnotoad_channel"].attributes.playback_speed = 0;
    assert.notEqual(computeRenderSignature(hass, cfg, ""), sig3);
  });
});

describe("remote buttons", () => {
  it("sends the same key as the IR remote for the TiVo, Live TV, Guide and My Shows buttons", async (t) => {
    const defined = new Map();
    const stubs = {
      HTMLElement: class {
        attachShadow() {
          let buttons = [];
          this.shadowRoot = {
            set innerHTML(html) {
              buttons = [...html.matchAll(/data-cmd="([^"]*)" aria-label="([^"]*)"/g)].map(
                ([, cmd, label]) => ({
                  label,
                  dataset: { cmd },
                  addEventListener(_type, handler) {
                    this.click = handler;
                  },
                })
              );
            },
            querySelector: () => null,
            querySelectorAll: (selector) => (selector === "button[data-cmd]" ? buttons : []),
          };
        }
      },
      customElements: {
        get: (tag) => defined.get(tag),
        define: (tag, cls) => defined.set(tag, cls),
        whenDefined: async (tag) => defined.get(tag),
      },
      window: {},
    };
    for (const [name, value] of Object.entries(stubs)) {
      const original = Object.getOwnPropertyDescriptor(globalThis, name);
      Object.defineProperty(globalThis, name, { value, configurable: true, writable: true });
      t.after(() => {
        if (original) Object.defineProperty(globalThis, name, original);
        else delete globalThis[name];
      });
    }
    // The query string loads a second copy, which sees HTMLElement and defines the card.
    await import("../../custom_components/tivo/www/tivo-remote-card.js?with-dom");

    const sent = [];
    const hass = makeHass();
    hass.callService = async (domain, service, data) => {
      sent.push([domain, service, data.command]);
    };
    const card = new (defined.get("tivo-remote-card"))();
    card.setConfig({ entity: "remote.living_room_hypnotoad" });
    card.hass = hass;

    for (const label of ["TiVo Central", "Live TV", "Guide", "My Shows"]) {
      card.shadowRoot
        .querySelectorAll("button[data-cmd]")
        .find((button) => button.label === label)
        .click();
    }
    assert.deepEqual(sent, [
      ["remote", "send_command", "TIVO"],
      ["remote", "send_command", "LIVETV"],
      ["remote", "send_command", "GUIDE"],
      ["remote", "send_command", "NOWSHOWING"],
    ]);
  });
});
