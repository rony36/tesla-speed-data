---
name: tesla-camera-review
description: Stateful Taiwan speed-camera verification workflow, L0-L4 position/direction evidence grading, and upstream PR gating for rony36/tesla-speed-data and rony36/tw-speed-trap. Use whenever reviewing speed cameras, checking camera review progress/evidence levels, syncing upstream updates, running Stage 1/1.5 OSM/milestone audits, running Stage 2 Street View verification, or deciding whether verified camera fixes should be submitted to gde-pass/tw-speed-trap.
---
# Tesla Speed Camera Review Workflow

This skill governs how we audit, track, and verify Taiwan speed cameras across:
- **Review ledger & app data repo**: `/home/antigravity/tesla-speed-data` (`rony36/tesla-speed-data`)
- **Upstream fork repo**: `/home/antigravity/tw-speed-trap` (`rony36/tw-speed-trap`, forked from `gde-pass/tw-speed-trap`)
- **Android app repo**: `/home/antigravity/tesla-speed-app` (`rony36/tesla-speed-app`)

## Core Files
- `tw_speed_cameras.json`: Clean runtime camera feed consumed by the Android app (NEVER add review metadata here).
- `camera_overrides.json`: Verified app-side overrides (`is_highway`, temporary fixes before upstream merge).
- `review/camera_reviews.jsonl`: Committed 1-line-per-camera sorted review ledger tracking upstream snapshots + per-stage checks.
- `review/local_cache/` & `review/pending_report.md`: **Gitignored** local scratch cache (`taiwan-latest.osm.pbf`, `gmaps.env`, raw audit JSONs, temporary Street View sheets).
- `scripts/review_cameras.py`: Main CLI (`sync`, `status`, `queue`, `mark`, `inherit`, `report`).
- `scripts/stage1_osm_audit.py`: Stage 1 offline Geofabrik OSM road-name & true road-axis (`axis_deg`) audit.
- `scripts/stage1_5_geom_audit.py`: Stage 1.5 offline 2-road intersection (`osm_junction`) & provincial highway 7040 milestone (`osm_milestone_7040`) audit.
- `scripts/stage2_gsv_fetch.py`: Stage 2 Street View Static API `±35m` forward+backward 2x2 contact sheet fetcher (hard monthly cap 9,000/10,000 free).

## Three Mandatory Verification Pillars (for every Stage 2 L3 verification)

Every camera verified at Stage 2 MUST verify **all three** dimensions with zero guesswork:
1. **Exact Physical Position (位置)**: Confirm the actual physical speed-camera pole exists at/near the coordinate (or find the exact physical pole coordinate if government data drifted/swapped). Note: Taiwan intersection cameras typically stand 40–70m upstream of the junction center behind the stop line.
2. **True Calculated Road Bearing (道路實軸)**: NEVER rely on coarse cardinal text (`北=0 / 東=90 / 南=180 / 西=270`). Always compute the exact OSM road tangent (`axis_deg` or `axis_deg + 180°`) at the pole's actual road segment (e.g. 德芳路二段 westbound = `250°`, not `270°`; 新北環快 northbound = `343°`, not `0°`).
3. **True Enforced Direction (方向)**: Visually verify from Street View:
   - Which side of the road / median edge the yellow-black striped pole stands on,
   - The lane arrows and vehicle travel direction on that carriageway, and
   - **Which way the camera box front lens/visor faces** (Taiwan fixed speed cameras shoot rear plates -> **lens facing direction = enforced traffic travel direction `dir`**; flag front-shooting exceptions explicitly).

## Evidence Levels (`pos_level` / `dir_level`: `L0`–`L4`)

Every active `fixed` camera is graded independently on **position (`pos_level`)** and **direction (`dir_level`)** by `evidence_levels()` in `scripts/review_cameras.py`:

| Level | `pos_level` (位置證據力) | `dir_level` (方向證據力) |
|---|---|---|
| **`L0`** | Unreviewed, `needs_human`, or `stale` | Unreviewed, `needs_human`, or `stale` |
| **`L1`** | Stage 1 OSM verified on named road (<=35m) | Stage 1 OSM road-axis aligned (<=45°) for directed camera (**180° flip NOT yet ruled out**) |
| **`L2`** | Stage 1.5 verified 2-road OSM junction (<=120m), **國道 95016 里程數 (`freeway_km`)**, or **省道 7040 里程數 (`geom: osm_milestone_7040`)** | **國道 95016 里程數遞增方向吻合 (`freeway_km`)** OR OSM-verified bidirectional fail-safe (`dir=null`, never misses) |
| **`L3`** | Stage 2 Google Street View verified physical pole location | Stage 2 Google Street View verified lens orientation + lane direction + true calculated OSM road bearing |
| **`L4`** | Stage 3 real-world `trip_trace` drive verified | Stage 3 real-world `trip_trace` drive verified (direction, limit, zero false alert) |

## Stage 2 Street View Capture Strategy (`stage2_gsv_fetch.py`)
- Always check FREE Street View Metadata API first (`source=outdoor`).
- Use the Taiwan-calibrated **`±35m` forward + backward 4-shot sweep** (covers `-80m..+80m` around the coordinate, stays on viaduct deck, immune to sun-glare on at least one direction, directly views rear-shooting camera lenses facing toward the intersection).
- When a pole is visible in the wide sheet, take a `fov=35` zoomed shot if needed to confirm lens face orientation with 100% certainty.
- If a camera is flagged drifted by Stage 1 / 1.5, shoot BOTH the current government coordinate AND the candidate true OSM junction/milestone coordinate.

## Ironclad Rules

1. **Street View Confirmation Gate (街景確認才決定 upstream)**:
   - NEVER modify coordinates or bearings in `tw-speed-trap` (`overrides.yaml` / PR) or `camera_overrides.json` based solely on OSM/text suspicion.
   - Every coordinate drift, coordinate swap, or bearing flip flagged by Stage 1 / 1.5 MUST be verified via **Stage 2 Street View (`L3`)** or **Stage 3 real drive (`L4`)** BEFORE deciding whether to submit an upstream PR.
2. **Never Auto-Delete on Missing Street View Pole**:
   - Street View imagery can be 1–3+ years old. Not seeing a pole in Street View NEVER proves a camera doesn't exist; mark `skipped` or `needs_human`, never drop.
3. **Never Narrow Rotatable Bidirectional Poles**:
   - New Taipei / Taoyuan rotatable poles look single-sided in a single Street View frame. Do not turn a `dir=null` pole into one-way just because the box faced one direction on capture day.
4. **Public Repo & Google Maps ToS Hygiene**:
   - NEVER commit Street View images or raw Google Maps API responses to Git (keep scratch under gitignored `review/local_cache/` and run `stage2_gsv_fetch.py --cleanup` after inspection).
   - Keep only compact review status metadata (`status`, `at`, `method`, `confidence`) in `review/camera_reviews.jsonl`.
5. **Upstream vs Local Boundary**:
   - Keep `review/camera_reviews.jsonl` and review workflow scripts in `tesla-speed-data` only (do NOT push the ledger to `gde-pass/tw-speed-trap`).
   - Only contribute clean, Street-View-verified government data fixes (`overrides.yaml` `drop:`/`patch:`) and zero-API-key offline OSM tools upstream.
6. **One Step at a Time + Diff Before Commit**:
   - Always show the user the exact summary/camera diff before committing or pushing data changes.