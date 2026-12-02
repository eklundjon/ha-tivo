# TiVo

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://hacs.xyz)
[![Home Assistant 2025.4+](https://img.shields.io/badge/Home%20Assistant-2025.4%2B-blue.svg)](https://www.home-assistant.io)
[![Release](https://img.shields.io/github/v/release/eklundjon/ha-tivo)](https://github.com/eklundjon/ha-tivo/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Local-only Home Assistant integration for TiVo DVRs over the TiVo TCP Network Remote Control protocol (port 31339). It keeps a persistent connection so channel and tuner state push straight from the box without polling or any cloud EPG dependency.

*Work in progress:* this repository is at the initial scaffold stage. See [docs/PLAN.md](docs/PLAN.md) for the Phase 1 roadmap (remote control, manual channel favorites with logos, channel/recording sensors, Zeroconf discovery, and diagnostics).

**You need:**

- Home Assistant **2025.4** or later.
- A TiVo DVR on the same LAN with **Allow Network Remote Control** turned on. On the box: *TiVo button → Settings & Messages → Settings → Network → View Network Details* (or *Remote, CableCARD, & Devices → Network Remote Control*), then enable **Network Remote Control**. Without that setting, port 31339 refuses connections.
- A static IP or DHCP reservation for the box is recommended if you set it up manually.

> **Already using another custom `tivo` integration (such as `BookCatKid/ha-tivo` or `groupwhere/homeassistant-tivo`)?** They install into the same `custom_components/tivo` domain, so only one can be installed at a time. Remove the existing integration and its config entry before installing this one.

## Supported hardware

**Verified:**

None yet - Series 4 (Premiere) testing is next on the Phase 1 roadmap.

**Expected to work, not yet tested:**

| Model | Why |
|---|---|
| TiVo Series 4 (Premiere) | Primary development target; implements the official TiVo TCP Network Remote Control Protocol v1.1 on port 31339. |
| TiVo Series 3, Roamio, Bolt, Edge | Same documented port-31339 TCP remote protocol family. Channel formatting and mDNS fields may vary slightly by firmware. |

If you test on one of these once the first release lands, a [device support report](https://github.com/eklundjon/ha-tivo/issues/new?template=device_support.yml) with a diagnostics download is how it moves to the Verified table.

## Installation

### Marketplace or HACS

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=eklundjon&repository=ha-tivo&category=integration)

Until this repository is in the default catalog, add it as a custom repository: `https://github.com/eklundjon/ha-tivo`, category **Integration**. Then download it.

- On Home Assistant 2026.11 and later, a first install needs no restart; a new `brand/` icon folder still needs a restart to appear on the integration page.
- With HACS on earlier versions, restart Home Assistant after downloading.

### Manual

Copy `custom_components/tivo` from the [latest release](https://github.com/eklundjon/ha-tivo/releases) into your configuration's `custom_components/` directory, then restart Home Assistant.

## Known limitations

- **Single TCP client:** TiVo's port-31339 server typically accepts one controller connection at a time. Another app holding the socket open can block Home Assistant.
- **No network volume or true power state:** TiVo DVRs pass volume to your TV or AVR over IR and stay powered on (`STANDBY` is an IR toggle, not power state).
- **No cloud EPG:** guide data and Zap2It/Schedules Direct lookups are intentionally out of scope. Channel artwork comes from user-configured logo URLs or `/local/` paths.

## Troubleshooting

- **Debug log:**

  ```yaml
  logger:
    logs:
      custom_components.tivo: debug
  ```

- **Bugs:** use the [bug report form](https://github.com/eklundjon/ha-tivo/issues/new?template=bug_report.yml).

## Contributing

Bug reports, device reports, and pull requests are welcome. Open an issue before starting anything larger than a small fix.

[docs/PLAN.md](docs/PLAN.md) covers the protocol details, architecture, and build plan.

```bash
python3.14 -m venv .venv
.venv/bin/python -m pip install -r requirements_test.txt
.venv/bin/ruff check .
.venv/bin/pytest
```

## License

[MIT](LICENSE)
