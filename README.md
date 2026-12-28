# Tado Local Server

[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](LICENSE)
[![Version](https://img.shields.io/badge/Version-v2.5.3-blue.svg)](tado_local/__version__.py)
[![Docker](https://img.shields.io/badge/Docker-Compatible-blue.svg)](Dockerfile)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![IoT Class: Local Push](https://img.shields.io/badge/IoT_Class-Local_Push-orange.svg)](https://www.home-assistant.io/blog/2016/02/12/classifying-the-internet-of-things/)
[![HA Integration](https://img.shields.io/badge/Home_Assistant-Integration_v1.8.0-brightgreen.svg)](https://github.com/ExcaliburDk/tado-local-homeassistant)

A high-performance local REST API bridge and Material 3 Web UI for **Tado smart heating and cooling systems**.

Communicates directly with your local Tado Internet Bridge over your LAN via the Apple HomeKit protocol (HAP) — **100% local routine heating control, instant response times, adaptive thermal intelligence, energy analytics, and full resilience against internet outages or Tado Cloud API limits.**

---

## ☕ Credits & Attribution

This project is a modernized, extended fork of [AmpScm/TadoLocal](https://github.com/AmpScm/TadoLocal) by **Bert Huijben (@AmpScm)**.

All foundational HomeKit reverse-engineering, local protocol communication, and core bridge architecture originate from AmpScm's work.

---

## ✨ Key Features

### 🎨 Material 3 ("Google Mist") Web UI & Interactive Controls
- **Modern Responsive Interface**: Lifted pill room cards, light **Google Mist** & **Dark** themes, inline temperature/boost controls, live valve opening badges (`%`), control-source badges (`Local Server` vs. `Tado Server`), and visual 24h schedule timeline bars.
- **Schedule Guide & Test Mode**: Built-in interactive Setup/Schedule Guide and **Test Mode without Bridge** (`Skip setup`) for exploring the UI and testing automations safely.
- **Physical Device Identify ("Blink")**: Flash radiator thermostat (VAxxx) LED displays from the Web UI or REST API (`/devices/{id}/identify`, `/zones/{id}/identify`).

### 📅 100% Local Scheduling, Presets & Presence
- **Local Schedule Engine & Cloud Overrule**: Build custom **Weekdays / Weekend** or **Individual Per-Day** heating schedules per room and overrule Tado Cloud with a single switch.
- **Named Schedule Profiles**: Save and switch whole-house schedule presets (e.g., *Normal Winter*, *Work From Home*) via Web UI, API, or Home Assistant.
- **Dedicated Away Schedules, Per-Room Presence & Guest Mode**: Configure separate per-room **Away** schedules, override rooms (`Follow Home/Away`, `Always Occupied`, `Unoccupied Setback`), and exempt guest bedrooms when Away Mode activates.
- **Timed Boost & Overrides**: One-click `30m` / `60m` Boost, custom timed holds, or *Until Next Block* overrides with optional presence-aware auto-clear.
- **Holiday Mode**: Scheduled frost-protection vacation temperatures with automatic preheat return timestamps.
- **Temperature Limits & Hardware Child Lock**: Enforce per-zone min/max temperature limits locally and toggle physical Tado hardware child lock.

### 🧠 Adaptive Thermal Learning & Efficiency Skills
- **Adaptive Early Start & Optimal Stop**: Continuously learns each room's heating (`°C/h`) and cooling rates from real history (including weather-compensated preheat lookahead and coast-in before cooler schedule blocks), with full heating & cooling reset (`POST /api/skills/early_start/{zone_id}/reset`).
- **Smart Valve Control & Radiators**: Real-time estimated valve opening (`0–100%`), **Summer Flush (Valve Exercise)** for inactive valves, and **Smart Action Guard** (suppresses redundant HomeKit writes + 24h drift self-heal).
- **Opt-In External Sensors**: Forward external HA window/door contacts (with open/close delays) and room thermometers (`Offset Sync ±10°C` via Cloud or 100% local HomeKit `valve_target` compensation preserved automatically by `LocalScheduler`).

### 🍃 Air Comfort, Mould Index, Ventilation & Energy Analytics
- **Dynamic Finnish VTT Mould Growth Index `[0..6]` & Operative Temperature ($T_{\text{op}}$)**: Tracks sustained condensation risk on cold exterior walls (ignoring brief shower spikes) and optionally applies up to `+0.5 °C` operative comfort compensation.
- **Smart Air Comfort v2 & Weather Integration**: Calculates dew point, indoor vs. outdoor absolute humidity (`g/m³`), and condensation risk using Open-Meteo (auto geolocation) or pushed outdoor sensors.
- **Ventilation / Air-Exchange Tracker ("Sidst udluftet")**: Automatically logs $\ge 3$ minute window openings (or manual *Mark Aired* presses), counts daily airings, and warns when rooms are overdue.
- **Energy & Consumption Estimator + Meter Auto-Calibration**: Computes live radiator thermal demand (`W`), today / 24h / 7-day `kWh`, `m³` gas equivalent, and tariff cost (`radiator_watts` per room), with 2-point utility meter reading auto-calibration.

### 🛡️ Diagnostics, Quota Management & DevOps
- **Home Health Score (`0–100`) & Actionable Insights**: Deduplicates low batteries, offline thermostats, stale valves, mould risks, and overdue airing with severity escalation and 7-day digest stats.
- **Cloud Quota & Sync Manager**: Monitors Tado API call budgets (`100` or `1000` calls/day), configurable dynamic/static polling, **Night Economy Window**, auto-learned UTC quota reset detection, and **Auto-Throttle Protection**.
- **Operations & Observability**: Full JSON configuration **Backup & Restore** (`/api/backup`, `/api/restore`), CSV/JSON history export (`/api/export/history`), Prometheus metrics (`/metrics`), OpenAPI docs (`/docs`), SSE live push (`/events`), and automatic SQLite history purging.

---

## 📸 Web Interface Preview

| Main Dashboard Overview | Expanded Room Card & Timeline |
|:---:|:---:|
| ![Zone Overview](docs/images/zone-overview.png) | ![Zone Expanded](docs/images/zone-expanded.png) |

| Room Controls, Early Start, VTT Mould, Ventilation & Watts | 24h History & Heating Analytics |
|:---:|:---:|
| ![Zone Control](docs/images/zone-control.png) | ![Visual History Chart](docs/images/history-chart.png) |

| Energy, Tariff, Meter Calibration & Demand |
|:---:|
| ![Energy Estimator](docs/images/energy-estimator.png) |

---

## 🏠 Companion Home Assistant Integration

Use our custom HACS integration built specifically for this server:

👉 **[ExcaliburDk/tado-local-homeassistant](https://github.com/ExcaliburDk/tado-local-homeassistant)** (`v1.8.0+`)
- Climate entities with live `hvac_action` (`heating / idle / cooling / off`), presets, limits & control-source attributes
- Hub & per-room sensors: **Home Health Score**, **Active Insights**, **Active Heat Demand (W)**, **Energy Today (kWh)**, **VTT Mould Index**, **Dew Point**, **Hours Since Last Aired**, **Learned Heating Rate**, **Estimated/Cloud Valve Opening (%)**, and **Cloud Quota Safe Syncs/Day**
- Controls & Actions: Skill switches, **Operative Comfort $T_{\text{op}}$** switches, **Guest Mode / Away Schedule**, **Room Presence (`select`)**, **Valve Control Mode (`select`)**, **Identify / Boost / Flush / Mark Aired** buttons, and 17+ Home Assistant services with instant SSE push

---

## 🐳 Quick Start & Deployment

### Option 1: Docker Compose (Recommended)

```yaml
services:
  tado-local:
    image: ghcr.io/excaliburdk/tado-local-server:latest
    build:
      context: .
      dockerfile: Dockerfile
    container_name: tado-local
    restart: unless-stopped
    ports:
      - "4407:4407"
    environment:
      - EXTERNAL_PORT=4407
      - PURGE_DAYS=30
      # Optional: specify IP if mDNS discovery is restricted across subnets
      # - TADO_BRIDGE_IP=192.168.1.100
      # - TADO_BRIDGE_PIN=123-45-678
    volumes:
      - tado-data:/data

volumes:
  tado-data:
    name: tado-local-data
```

```bash
docker compose up -d
```

### Option 2: QNAP NAS (Container Station / SSH)

Use [qnap-setup.sh](qnap-setup.sh) or [qnap-update.sh](qnap-update.sh) — see [QNAP-UPDATE.md](QNAP-UPDATE.md) for zero-downtime QNAP deployment instructions.

### Option 3: Docker Run CLI

```bash
docker run -d \
  --name tado-local \
  --restart unless-stopped \
  -p 4407:4407 \
  -e EXTERNAL_PORT=4407 \
  -e PURGE_DAYS=30 \
  -v tado-local-data:/data \
  ghcr.io/excaliburdk/tado-local-server:latest
```

---

## ⚙️ Configuration (Environment Variables)

| Variable | Default | Description |
|---|---|---|
| `HOME_NAME` | `Tado Local Server` | Display name for your home in the Web UI (editable in the header). |
| `EXTERNAL_PORT` | `4407` | Host port mapped to the container (used for accurate mDNS zeroconf advertisement). |
| `PURGE_DAYS` | `30` | Auto-purges history data older than this number of days from SQLite. |
| `TADO_BRIDGE_IP` | *auto* | IP address of your Tado Internet Bridge (optional; auto-discovered via mDNS). |
| `TADO_BRIDGE_PIN` | *none* | 8-digit HomeKit pairing PIN printed on your Tado bridge (`XXX-XX-XXX`). |
| `TADO_PORT` | `4407` | Internal listening port. |

---

## 📡 REST API Reference

Interactive Swagger/OpenAPI documentation is available directly at **`http://<SERVER-IP>:4407/docs`**.

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/status`, `/health` | Healthcheck, version, Cloud quota & Action Guard stats |
| `GET` | `/zones`, `/devices` | All zones (states, schedules, hygrothermal, energy, ventilation) & devices |
| `POST` | `/zones/{zone_id}/set_temperature` | Set target temperature (`{"temperature": 21.5}`) |
| `POST` | `/zones/{zone_id}/boost`, `/override/cancel` | Timed Boost / Hold or resume active schedule |
| `POST` | `/zones/{zone_id}/schedule`, `/schedule/toggle` | Save Weekdays/Weekend/Per-Day or Away schedules and toggle Local Server mode |
| `GET/POST` | `/api/schedules/profiles` | List, create, and apply whole-house schedule profiles |
| `POST` | `/zones/{zone_id}/limits`, `/presence` | Min/max temperature limits, Child Lock, Room Presence & Guest Exemption |
| `POST` | `/zones/{zone_id}/external/config`, `/temperature`, `/window` | Opt-in external thermometer (`offset` / local `valve_target`) and window contact |
| `GET/POST` | `/api/skills`, `/early_start/{id}/reset`, `/balancing` | Manage skills, adaptive Early Start reset, and hydronic balancing |
| `GET/POST` | `/api/energy`, `/energy/config`, `/energy/meter`, `/zones/{id}/energy` | Watt demand, kWh/m³/cost report, tariffs, meter calibration & radiator watts |
| `GET/POST` | `/api/ventilation`, `/zones/{id}/ventilation/aired` | Ventilation tracking & mark room freshly aired |
| `GET` | `/api/insights`, `/api/export/history`, `/metrics` | Health Score insights, CSV/JSON history export, and Prometheus metrics |
| `GET/POST` | `/api/backup`, `/api/restore` | Export or restore complete server configuration, schedules, and profiles |
| `POST` | `/zones/{zone_id}/identify`, `/refresh/cloud` | Blink TRV display LED or trigger on-demand Cloud battery/quota sync |
| `GET` | `/events` | Server-Sent Events (SSE) live push stream |

---

## 📜 License

This project is licensed under the **GNU General Public License v3.0 (GPL-3.0)**. See [LICENSE](LICENSE) for details.
