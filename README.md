# tesla-speed-data

Auto-updated Taiwan EV charging station dataset for **Tesla 測速提醒** (Android).

- **Sources**:
  - MOTC TDX EV Charging v1 (all 6 domains: 21 Cities, Freeway Service Areas, Tourism Sites, Rail Stations, Ship Ports, Airports)
  - Taipei City Parking Management & Development Office (`TCMSV_alldesc.json`) for garage entrance coordinates
- **Schedule**: Updated weekly via GitHub Actions (every Monday 04:00 Taiwan time)
- **App URLs**:
  - Dataset: `https://raw.githubusercontent.com/rony36/tesla-speed-data/main/tw_cheap_ev.json`
  - Manifest: `https://raw.githubusercontent.com/rony36/tesla-speed-data/main/manifest.json`

## Speed Camera Dataset (Mirror)

- **Source**: [gde-pass/tw-speed-trap](https://github.com/gde-pass/tw-speed-trap) (MIT License; built from Taiwan `data.gov.tw` & `opendata.e-land.gov.tw` open data), cross-checked with NPA dataset 7320 count.
- **Schedule**: Updated weekly via GitHub Actions (every Monday 04:20 Taiwan time).
- **App URLs**:
  - Dataset: `https://raw.githubusercontent.com/rony36/tesla-speed-data/main/tw_speed_cameras.json`
  - Manifest: `https://raw.githubusercontent.com/rony36/tesla-speed-data/main/cameras_manifest.json`

