---
name: gsv-pole-hunter
description: Autonomous, iterative Google Street View speed-camera pole hunting protocol for Taiwan (`rony36/tesla-speed-data`). Use whenever dispatching or running a hunter subagent to locate an exact physical speed-camera pole, compute its true OSM road axis, and prove its enforced direction with dual-angle Street View verification (`L3`) using `scripts/gsv_hunter.py`.
---
# GSV Pole Hunter (v1.9 — Tunable Subagent Skill)

Autonomous Street View hunting SOP for locating Taiwan speed-camera poles (`fixed`, `red_light`, `tech`) accurately in ONE pass with zero guesswork.

## Hard Constraints & Hygiene
1. **Never edit repo data files** (`tw_speed_cameras.json`, `camera_overrides.json`, `review/camera_reviews.jsonl`) from inside a hunter subagent — return a structured verdict for the parent agent to merge.
2. **Always use `/home/antigravity/tesla-speed-data/scripts/gsv_hunter.py`** for all Street View calls (parallel-safe `fcntl.flock` quota accounting under the 9,000/mo cap, isolated temp dirs under `review/local_cache/gsv_hunt/<cid>/`).
3. **Per-camera budget**: Target **≤ 16–20 Static API calls** (hard stop at **22–28** Static calls per camera). Free `probe` (Metadata API) calls are unlimited and MUST be used BEFORE spending image calls.
4. **Mandatory Cleanup**: ALWAYS run `python3 scripts/gsv_hunter.py cleanup --cid <cid>` before returning your final report (Google Maps ToS hygiene).
5. **Strict Honesty & Ironclad "雙頭怪" (Bidirectional) Protection Rule**:
   - NEVER fabricate seeing a pole, and NEVER guess front vs back of a box from a single backlit photo.
   - **Taiwan has TWO types of bidirectional ("雙頭怪") fixed speed cameras**:
     1. **Raised-median manual-swivel type** (中央分隔島人工轉向): police manually rotate the turret periodically — it looks one-way on any single Street View capture!
     2. **Curbside no-median simultaneous dual-direction type** (無分隔島路邊單機雙向, e.g., `c8c42c07dfb1` 早月橋, `4144878b6481` 屏東187乙): even though lenses appear on ONLY ONE face of the box in Street View, it captures **BOTH** directions simultaneously (同向拍車尾 + 對向拍車頭)!
   - **IRONCLAD RULE**: **NEVER narrow an official `雙向` camera (or any `dir=null` record unless official police text explicitly specifies ONE direction) into a single `enforced_dir`!** You may ONLY output a single numeric `enforced_dir` when **BOTH**: (a) official police docs/gov.tw specify a single direction (NOT `雙向`), AND (b) dual-angle Street View proves fixed non-swivel one-way mounting + single-direction `警 52` (or clear one-way carriageway alignment).
   - **Front-vs-Rear Conflict Safety Rule (`bfbe`, `e46a`, `17bc`, `cf45`)**: When a pole on an undivided road or raised median has lenses facing **180° opposite** to the official direction text AND no single-direction `警 52` proves one-way front-shooting enforcement, flag it clearly and output `enforced_dir: null` (bidirectional fail-safe).

---

## Hunting Protocol (5 Phases)

### Phase 0 — Exact Anchor Resolution (Before ANY Street View Call!)
1. **Check Duplicate / Paired Twins First**: Search `tw_speed_cameras.json` for same-city cameras within `< 80 m` or matching the same road/junction/pier/house-number. Two opposite-direction `gov.tw:7320` entries `< 80 m` apart on a divided road may share **ONE raised-median manual-swivel pole** (`58d4+7a2c` 明德二路, `03f0+d2cb` 基金一路 → merge as `dir=null` + `DUP_TWIN`), OR be **TWO separate physical poles** (`497d` vs `4c9d` 基金三路 63.5 m apart). Always verify visually!
2. **Fast Start (`probe` + `google_search` FIRST; Skip `osm-lookup` When `dist_m < 15 m`)**:
   - Running `osm-lookup` scans the full Taiwan PBF (~600 MB) and takes 2–5 min under concurrent hunters.
   - If the raw coordinate is already close to the named host road (`dist_m < 15 m`), **start immediately with free `probe` + `google_search`** and ONLY run `osm-lookup` if you don't spot the pole near the raw coordinate!
   - When `osm-lookup` IS needed (large drift / missing house number / `dist_m >= 15 m`): `python3 scripts/gsv_hunter.py osm-lookup --lat <lat> --lng <lng> --radius-m 1200 --street "<road>" --houseno "<num>"`. Project large parcel centroids (50–100 m off-road) onto the road centerline before probing.
3. **Web Intelligence (`google_search`)**:
   - Search `"<road>" "<house/km>" <city> 測速` to uncover:
     - Official type (`測速` vs `闖紅燈` vs `科技執法`), multi-year direction evolution, recent speed-limit changes (e.g. `0e08` raised `50→60` in May 2026), and **install/activation dates** (e.g. `de5c` `2025-07`, `86b5`/`415d` `2026-01`, `89e2` late-2026).
     - Road/cross-street aliases, `doitwell.tw` hints, and **Provincial Highway Legal-Direction** (`台3線` legal `北向南` can run E→W `275.8°`).

### Phase 1 — Free Metadata Corridor Map (`probe`)
Run `gsv_hunter.py probe` along the resolved road axis (`--range 150 --step 25 --lateral 0,12,-12`):
- **Early Exit for Pre-Install Imagery Freeze (`STUCK_OLD_IMAGERY`)**:
  - If official news/police docs show an install/relocation date **newer** than 100% of `[G]` panos on the host road (e.g. `2025-07`/`2026-01` install vs `2024-04`/`2024-07` `[G]`, `CAoS=0`), verify 0–1 anchor check and exit as **`STUCK_OLD_IMAGERY`** in ≤ 10–12 calls!
- **Inspect pano dates & sources FIRST**:
  - Prioritize shooting FROM **`2025+`/`2026+` `[G]`** panos via **`shot --pano-id <G_pano_id>`** whenever `[CAoS]` contributor clutter exists (avoids 40–60 m `[CAoS]` GPS drift).
  - **Exception — Breaking Bus/Truck Occlusion (`09328ea30cae`)**: If `[G]` panos have a bus or box truck parked directly over the candidate curb, explicitly shoot a newer `[CAoS]` pano to see past the vehicle, then return to bracketing `[G]` panos for sub-meter triangulation!
- **Multi-Carriageway / Frontage-Lane / Viaduct Trap (`--radius 6` Rule)**:
  - On 4-carriageway boulevards or elevated viaducts (`台61`/`台68`/`東大高架`/`武陵高架`), always use `--radius 6` and verify whether panos are on the elevated deck vs surface road (check track dates/continuity).
- **Curved-Road Blind-Sweep Prevention**:
  - Never extend straight-line `probe`/`sweep` > 150 m along a single bearing on curved roads — re-anchor onto the local bend coordinates before extending.

### Phase 2 — Iterative Visual Hunt (`sweep` → `shot` → `chase`)
1. **Scout (`sweep` at `fov=70` + First-Road-Name Axis + Mandatory Reverse-Sweep & Perpendicular Anchor Shots)**:
   - **First-Road-Name Axis Priority (v1.9 — Don't Blindly Trust Official 0/90/180/270°)**: At junctions (`A路×B路`), follow **Road A's true local carriageway tangent** (fit via `gsv_hunter.py axis` from `[G]` panos on Road A), NOT official cardinal `dir` and NOT cross-street B! Official cardinal labels regularly differ by **45°–90°** from local bends (`76d6` 豐原大道 138°/323° vs 90°, `d6f9` 高鐵大道 330° vs 270°, `62c9` 台28線 136° vs 90°, `c9db` 永春南路 E–W vs 180°).
   - Start with `gsv_hunter.py sweep --cid <cid> --tag scout1 --offsets -90,-30,30,90 --direction inward --fov 70` (or explicit `[G]` `shot --pano-id` when `[CAoS]` clutter exists).
   - **Mandatory Full-Corridor Reverse-Sweep (v1.9 — Utility-Pole & Sign-Board Eclipse Breaker)**: Taiwan poles are frequently installed **1–2 m downstream** of a yellow-black striped utility pole (`1695`, `694b`, `addb`), a streetlight sign board (`7874`), a streetlight (`76d6`), or an arcade pillar (`fe1b`), making them **100% invisible from the forward/upstream view**! Always inspect **reverse-looking (`opp_dir`) views** stepping along the corridor — including **1 reverse-looking (`_back`, `fov=75`) shot FROM the intersection/stop-line looking back upstream** (`0932`, `7e6b`)!
   - **Mandatory Perpendicular Anchor-Curb Shots (`axis ± 90°`)**: Along-road sweeps compress roadside & narrow-median poles into ~15 px behind parked cars, utility poles, billboards, or foliage (`8a65`, `0d98`, `dba8` stood right on the median at raw!). Whenever `scout1` does not immediately reveal the pole, ALWAYS take **2 perpendicular curb shots (`axis + 90°` & `axis - 90°`, `fov=75`, only 2 calls!)** right at the anchor (and `-30 m` upstream for intersection cameras).
   - **Nearest-Major-Junction `警 52` Shortcut**: If no pole is seen right at the anchor, check `100–300 m` upstream for `警 52` (and verify the named junction in BOTH directions if raw sits offset from the junction, e.g., `fe1b` was 127 m SW of raw).
2. **Inspect every tile via `view_file` — High-Box-First Scan (v1.9)**:
   - **Scan 2.5–3.5 m height FIRST for a rectangular white/grey/camouflaged camera housing** (even when the pole shaft is hidden behind a yellow-black utility pole, parked cars, or bushes, the high rectangular box pops out sharply against green foliage or dark walls — `1695`, `694b`, `addb`, `527c`), AND also check for **low-mount ~2.0–2.2 m boxes** (`ef13`, `6310`, `c2bf`)!
   - **Watch for Taiwan camouflages**:
     1. **Non-yellow / scenic-area painted housings & poles** (e.g. **tan/khaki-brown** `6135` 澎湖瓦硐, **dusty-pink/terracotta** `9baf` / `d791` / `c530` / `91ec` 澎湖),
     2. **Co-located 30–50 cm beside a yellow-black striped utility pole or streetlight** (`1695`, `addb`, `694b`, `76d6`, `527c`) or **1–2 m behind a streetlight sign board** (`7874`),
     3. **Curbside parked cars + dark retaining walls / arcade pillars** (`7e6b`, `fe1b`) or **double-sided truck eclipse** (`8a65`, `0932`),
     4. **Bridge abutments / chevron signs / mirrors / sapling stakes / used-car lots** (`c8c4`, `0d98`, `4144`, `6b40`).
   - Watch out for false positives: non-speed `取締亂丟垃圾` signs, `駕照考驗路線` yellow signs, `路口監視器` white CCTV bullets, and symmetric twin-arm **Science Park LPR gantries** (`d737`, `96ab`, `6fe4`).
3. **Rule: Verify Distant Sign with 1-Tile `shot` → Chase the FULL `100–300 m` Window (`03f0`)**:
   - Confirm distant triangular signs with 1-call `fov=30` zoom (`警 52` vs `警 1` crossroad / `警 42` `!` / `當心自行車`) BEFORE running `chase`.
   - **Chase Past the Intersection (`03f0747dc5a7` Rule)**: Once `警 52` is confirmed, chase the **FULL `60–300 m` downstream window** (both `_fwd` and `_back`) — DO NOT stop right at the named intersection! Real poles frequently sit **40–60 m past** the junction!
4. **Rule: Mandatory `NO_POLE_FOUND` / `SIGN_ONLY` Gate**:
   - Before returning `NO_POLE_FOUND` or `SIGN_ONLY`, confirm you inspected **BOTH curbs** from **BOTH forward AND reverse** directions PLUS **perpendicular (`axis ± 90°`) shots at the resolved anchor** at `fov ≥ 70` with zero truck/bus occlusion (using `[CAoS]` if `[G]` is vehicle-blocked), AND checked pre-construction imagery when active roadwork/hoarding appears.

### Phase 3 — Mandatory Dual-Angle Anti-Flip Lock (`zoom` / `shot`) & Standardized Geometry Proof
**NEVER declare a pole's direction from a single backlit or frontal shot!**
1. Take opposing upstream + downstream `[G]` shots (`fov=25–35`) PLUS **1 close perpendicular side-profile shot (`fov=45–55`)** for sub-meter triangulation (`< 1 m` RMS) and unmistakable visor vs backplate + mounting type (fixed L-arm vs cylindrical swivel collar).
2. **Standardized Triangulation & Road-Tangent Axis CLI (v1.8 — Mandatory, Zero Hand-Rolled Math)**:
   - **Pole coordinates (`triangulate`)**: Run `python3 scripts/gsv_hunter.py triangulate --ray lat,lng,bearing ...` (or `--ray lat,lng,hdg,fov,x_px[,640]` to auto-convert pixel offset via exact pinhole projection) across 3+ `[G]` panos. Verify `rms_m < 2.0` (target `< 1.0`) and all rays have `"forward": true`.
   - **True road axis (`axis`)**: NEVER take a single Street View car heading (a single car frame may be swerving/lane-changing). Instead, run `python3 scripts/gsv_hunter.py axis --pt lat,lng --pt lat,lng ...` using **3+ ordered same-carriageway `[G]` pano coordinates spanning ±20–40 m around the pole** along traffic flow, and cross-check against OSM. On S-bends or when OSM snaps to a cross-alley (`fd92`, `f0ac`), the continuous same-carriageway `[G]` pano-chain tangent is authoritative.
   - **Optical-Ray Sanity Check**: Standing **downstream** looking **upstream** (`hdg ≈ opp_dir`) and seeing the **front lens** proves the box points **downstream** (`enforced_dir`, rear-shooting `拍車尾`). Never confuse camera viewing heading with box pointing direction!
3. Verify all **3 Geometry Steps**:
   - **Step 1 (Landmark & Pano Bearing)**: Pano coords, dates, `[G]`/`[CAoS]`, headings, landmarks, `triangulate` output `(new_lat, new_lng)` + `rms_m`.
   - **Step 2 (Traffic Flow on Each Carriageway)**: Lane arrows, upright/upside-down pavement text (`50`/`禁行機車`), vehicle orientation, `axis` output, and `警 52` on upstream approach(es).
   - **Step 3 (Front Lens vs Back Bracket from 2+ Opposing Angles)**: Confirm dark lens/radar apertures vs solid rear backplate, and apply the Ironclad "雙頭怪" & Front-vs-Rear Conflict rules.

### Phase 4 — Cleanup & Structured Verdict Output
1. Run `python3 scripts/gsv_hunter.py cleanup --cid <cid>`.
2. Return: `verdict` (`LOCKED_L3` | `DUP_TWIN` | `SIGN_ONLY` | `STUCK_OLD_IMAGERY` | `STUCK_OCCLUDED` | `NO_POLE_FOUND`), `new_lat`, `new_lng`, `axis_deg`, `enforced_dir` (`float` or `null`), `limit_seen`, `3_step_proof` (3 concise bullets), `static_calls_used`, `tuning_notes`.

## Tuning Log
- **v1.0–v1.6.1 (2027-01-01)**: 5-phase protocol, `osm-lookup`, `[G]`/`[CAoS]` tagging, `shot --pano-id`, Both-Curbs Gate, Perpendicular Anchor-Curb Shots, Nearest-Junction `警 52` Shortcut, Ironclad "雙頭怪" Rule.
- **v1.7 (2027-01-02)**: Added `dist_m < 15 m` fast-start (`probe` before `osm-lookup` to avoid PBF contention), Stop-Line Reverse-Look + `[CAoS]` vehicle-occlusion breaker (`0932`, `7e6b`), Full `100–300 m` Chase Past Intersection (`03f0`), Non-Yellow Painted Camouflage (`6135` tan, `9baf` pink), Paired `< 80 m` Swivel-Twin Check (`58d4+7a2c` vs `497d/4c9d`), and Front-vs-Rear Conflict `dir=null` Safety Rule (`bfbe`, `e46a`, `17bc`).
- **v1.8 (2027-01-02)**: Added `scripts/gsv_hunter.py triangulate` (2D ENU least-squares + pinhole pixel-to-bearing) and `axis` (2D PCA road-tangent fit over continuous same-carriageway `[G]` panos, replacing ad-hoc scripts and preventing single-frame heading or OSM cross-alley errors like `fd92`/`f0ac`), plus `uv run --offline` for `osm-lookup` and optical-ray sanity check.
- **v1.9 (2027-01-02)**: Post-review hardening from 10 rescued misses: added **First-Road-Name Axis Priority** (`76d6`, `d6f9`, `62c9`, `c9db` 45°–90° off official cardinal), **Mandatory Full-Corridor Reverse-Sweep** (defeats utility-pole/sign-board/arcade-pillar eclipses `1695`, `7874`, `694b`, `fe1b`), **High-Box-First Scan (2.5–3.5 m) + Utility-Pole Co-Location Alert** (`1695`, `addb`, `527c`, `91ec`), and **Mandatory Anchor Perpendicular Shots** (`dba8`).