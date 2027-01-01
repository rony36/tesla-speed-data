---
name: gsv-pole-hunter
description: Autonomous, iterative Google Street View speed-camera pole hunting protocol for Taiwan (`rony36/tesla-speed-data`). Use whenever dispatching or running a hunter subagent to locate an exact physical speed-camera pole, compute its true OSM road axis, and prove its enforced direction with dual-angle Street View verification (`L3`) using `scripts/gsv_hunter.py`.
---
# GSV Pole Hunter (v1.6.1 — Tunable Subagent Skill)

Autonomous Street View hunting SOP for locating Taiwan speed-camera poles (`fixed`, `red_light`, `tech`) accurately in ONE pass with zero guesswork.

## Hard Constraints & Hygiene
1. **Never edit repo data files** (`tw_speed_cameras.json`, `camera_overrides.json`, `review/camera_reviews.jsonl`) from inside a hunter subagent — return a structured verdict for the parent agent to merge.
2. **Always use `/home/antigravity/tesla-speed-data/scripts/gsv_hunter.py`** for all Street View calls (parallel-safe `fcntl.flock` quota accounting under the 9,000/mo cap, isolated temp dirs under `review/local_cache/gsv_hunt/<cid>/`).
3. **Per-camera budget**: Target **≤ 20 Static API calls** (hard stop at **28** Static calls per camera). Free `probe` (Metadata API) and `osm-lookup` calls are unlimited and MUST be used BEFORE spending image calls.
4. **Mandatory Cleanup**: ALWAYS run `python3 scripts/gsv_hunter.py cleanup --cid <cid>` before returning your final report (Google Maps ToS hygiene).
5. **Strict Honesty & Ironclad "雙頭怪" (Bidirectional) Protection Rule**:
   - NEVER fabricate seeing a pole, and NEVER guess front vs back of a box from a single backlit photo.
   - **Taiwan has TWO types of bidirectional ("雙頭怪") fixed speed cameras**:
     1. **Raised-median manual-swivel type** (中央分隔島人工轉向): police manually rotate the turret periodically — it looks one-way on any single Street View capture!
     2. **Curbside no-median simultaneous dual-direction type** (無分隔島路邊單機雙向, e.g., `c8c42c07dfb1` 早月橋, `4144878b6481` 屏東187乙): even though lenses appear on ONLY ONE face of the box in Street View, it captures **BOTH** directions simultaneously (同向拍車尾 + 對向拍車頭)!
   - **IRONCLAD RULE**: **NEVER narrow an official `雙向` camera (or any `dir=null` record unless official police text explicitly specifies ONE direction) into a single `enforced_dir`!** You may ONLY output a single numeric `enforced_dir` when **BOTH**: (a) official police docs/gov.tw specify a single direction (NOT `雙向`), AND (b) dual-angle Street View proves fixed non-swivel one-way mounting + single-direction `警 52`.

---

## Hunting Protocol (5 Phases)

### Phase 0 — Exact Anchor Resolution (Before ANY Street View Call!)
Never blindly hunt around a drifted government coordinate. Resolve the true anchor first (**run `osm-lookup`, `google_search`, and initial `probe` in parallel** to mask PBF scan latency!):
1. **Check Duplicate Twins First**: Search `tw_speed_cameras.json` for same-city cameras matching the same road/junction/pier/house-number. If a verified twin already exists (e.g., `cfa80ae1e162` vs `ed76a7bfd78d` P171), verify both and return `DUP_TWIN`.
2. **Fast Offline OSM Address + `speed_camera` Lookup (`gsv_hunter.py osm-lookup`)**:
   - Taiwan's local `taiwan-latest.osm.pbf` contains exact MOI house-number nodes (`addr:housenumber` + `addr:street`) AND community `highway=speed_camera` nodes!
   - Run `python3 scripts/gsv_hunter.py osm-lookup --lat <lat> --lng <lng> --radius-m 1200 --street "<road>" --houseno "<num>"` (separates exact main-road nodes from `<road><num>巷` lane nodes and auto-brackets missing house numbers with same-parity neighbors).
   - For 2-road or road×lane (`巷`) intersections, match exact main-road `name == "<road>"` (exclude `巷`/`弄` when matching the main road so you never hit a side alley like `陸橋南路5巷`!).
   - **Parcel-Centroid / Truncated-Coord Check**: Large industrial lots (e.g. `中正路四段353號`) geocode to parcel centroids 50–100 m off-road; always project the MOI node onto the road centerline before probing! If lat/lng ends in `000` (e.g. `25.130000`), project along the unchanged axis first.
3. **Web Intelligence (`google_search`)**:
   - Search `"<road>" "<house/km>" <city> 測速` to uncover:
     - Official type (`測速` vs `闖紅燈` vs `科技執法`), multi-year direction evolution (e.g. upgraded to `雙向`), and police install or road-opening/demolition dates (e.g. `屏2-1線` opened `2024-12` + camera `2025-10`),
     - Road aliases (`東勢街` = `基福公路` = `台2丙`; `新台五路` = `明德二路`), cross-street aliases (`深澳坑路118號前即86巷口`),
     - Approximate coordinate hints (`doitwell.tw/speedCameras/<lat4><lng6>`),
     - **Provincial Highway Legal-Direction Note**: Highway cardinal labels (`北向南` / `南向北`) follow legal route direction, NOT necessarily compass N/S! E.g. `台3線` legal `北向南` runs **East→West (`275.8°`)** at 石岡豐勢路 (`2881fb96a924`).
     - For **county roads** (`187乙`, `112`, `114`): check Wikipedia's county-road milestone table + county police PDFs for exact km anchors and DMS-typo clues.

### Phase 1 — Free Metadata Corridor Map (`probe`)
Run `gsv_hunter.py probe` along the resolved road axis (`--range 150 --step 25 --lateral 0,12,-12`):
- **Early Exit for Outlying Islands / New Roads / Pre-Install Imagery Freeze**:
  - If official news/police docs show an install date **newer** than 100% of `[G]` panos on the host road (e.g. Kinmen `27622fdf4568`: `2017-05` vs `2013/2016`; Pingtung `c93620ced23a`: `2025-10` vs `2024-04`), SKIP `sweep`, check only whether any post-install `[CAoS]` panos cover the site, and return **`STUCK_OLD_IMAGERY`** in ≤ 12 calls!
- **Inspect pano dates & sources FIRST**:
  - Prioritize shooting FROM **`2025+`/`2026+` `[G]`** panos!
  - **Contributor Pano (`[CAoS]`) Warning**: User-uploaded 360 panos (`[CAoS]`) frequently have **40–60 m GPS drift** AND can hijack location-based `sweep`/`zoom` queries when sitting closer than `[G]` car tracks! Whenever `probe` shows `[CAoS]` clutter, use **`gsv_hunter.py shot --cid <cid> --tag <t> --pano-id <G_pano_id> --heading <h> --fov 70`** (wide for scouting, `35` only for zooming a confirmed target!).
- **Multi-Carriageway / Frontage-Lane / Viaduct Trap (`--radius 6` Rule)**:
  - On 4-carriageway boulevards or elevated expressways (`台61`/`台64`/`台74`/`台78`), default `--radius 25` snaps into slow lanes, under-viaduct surface roads, or back alleys! Project onto the exact elevated/main carriageway and use **`--radius 6`** or exact `[G]` elevated pano IDs from `probe`!
- **Curved-Road Blind-Sweep Prevention**:
  - Never extend straight-line `probe`/`sweep` > 150 m along a single bearing on curved county/mountain roads (`桃7`, `縣112`) — straight projection drifts into side yards/alleys! Re-anchor onto the local road bend coordinates before extending.

### Phase 2 — Iterative Visual Hunt (`sweep` → `shot` → `chase`)
1. **Scout (`sweep` at `fov=70` + Perpendicular Anchor-Curb Check + Nearest-Junction `警 52` Check)**:
   - Start with `gsv_hunter.py sweep --cid <cid> --tag scout1 --offsets -90,-30,30,90 --direction inward --fov 70` (use `--radius 6` on multi-carriageway / elevated roads).
   - **Perpendicular Anchor-Curb Shots (`axis ± 90°`)**: Along-road sweeps compress roadside poles into ~15 pixels against utility poles, parked cars, tree-sapling stakes, and colorful billboards (`6b4044edc88a`, `4144878b6481`)! Whenever you resolve an exact house-number or junction anchor and `scout1` does not immediately show the pole, shoot **2 perpendicular/oblique curb shots (`axis + 90°` & `axis - 90°`, `fov=75`, only 2 Static calls!)** directly from the anchor pano! That magnifies curb poles **5×** right in front of the storefront/railing!
   - **Nearest-Major-Junction `警 52` Shortcut**: If no pole is seen right at the anchor on a road with sparse signage (like `d737d645f0c5` 龍園三路), jump to the **nearest major upstream junction / entrance (`100–300 m` away)** to check for `警 52` first — police almost always place `警 52` right after a major junction/ramp entry!
   - **Never Scout with Narrow `fov < 65` or Off-Axis Headings**: Reserve `fov=30–35` ONLY for zooming an already-spotted object!
   - **Overlap Rule**: When chaining adjacent sweeps along a long corridor, **overlap adjacent sweeps by ≥ 50 m** so two back-to-back inward sweeps never leave a blind gap!
2. **Inspect every tile via `view_file`** hunting for:
   - Yellow-black striped pole + white/grey rectangular radar box (2-lens or 3-lens) — **watch carefully for 4 real-world Taiwan camouflages**:
     1. Small canal/bridge concrete abutments with yellow-black bridge corner posts (`c8c42c07dfb1` 早月橋),
     2. Short poles tucked between parked cars & concrete utility poles in front of used-car lots / shops (`6b4044edc88a` 民族雙連168),
     3. Poles standing inside wooden tree-sapling tripod stakes (`樹苗支撐木架`) in front of colorful billboards (`4144878b6481` 屏東187乙),
     4. Rear-shooting poles eclipsed behind an upstream traffic-signal mast + utility pole cluster (`9cd5652b750b` 中正四353)!
   - Swivel-mount K-band radar box on sidewalk/median,
   - Overhead grey tech-enforcement cantilever mast-arm / dual bullet lenses (watch out for non-speed littering tech signs `取締亂丟垃圾`, CCTV `監視器` bullet poles, and **Science Park LPR gantries**!),
   - **High-value clues**: triangular **`警 52`** sign, yellow **「前方路口設有科技執法」** sign, or **`越線受罰`** markings.
3. **Rule: Verify Distant Sign with 1-Tile `shot` → Then `chase` (BOTH `_fwd` AND `_back`!)**:
   - In Taiwan, `警 52` warning signs stand **100–300 m UPSTREAM** of the camera!
   - If a distant triangular sign is blurry at `fov=70`, use **`gsv_hunter.py shot --pano-id <pid> --heading <h+10° toward shoulder> --fov 30`** (1 call!) to confirm it really is `警 52` BEFORE spending 8 calls on `chase`.
   - Once confirmed facing heading `H`, IMMEDIATELY run `gsv_hunter.py chase --cid <cid> --tag chase1 --lat <sign_lat> --lng <sign_lng> --sign-faces <H> --dists 60,120,180,240 --fov 60` and inspect **BOTH `_fwd.jpg` AND `_back.jpg`**!
   - **Upstream Pole-Cluster Eclipse Rule**: A rear-shooting curb pole tucked behind a signal/utility cluster is ~90% invisible looking forward from upstream, yet jumps out at full size on the **reverse-looking (`_back`) `fov=70–75` tile** from downstream!
4. **Rule: Viaduct Pier Numbering**:
   - If a pier number (e.g. `P175`) does not match the description (`P171`), check **BOTH** increasing & decreasing directions along the viaduct!
5. **Rule: Mandatory `NO_POLE_FOUND` Both-Curbs + Perpendicular Gate + Active Roadwork Cross-Check**:
   - **Before EVER returning `NO_POLE_FOUND` or `SIGN_ONLY`**, confirm you have visually inspected **BOTH the left curb AND right curb** from **BOTH forward AND reverse directions** PLUS **perpendicular (`axis ± 90°`) shots at the exact resolved anchor** at **`fov ≥ 70`** with zero truck occlusion!
   - Cross-check pre-construction `2022–2024` `[G]` imagery when active construction appears, AND check whether a median was only partially demolished (`6fbe6cd584c0`).

### Phase 3 — Mandatory Dual-Angle Anti-Flip Lock (`zoom` / `shot`) & 3-Step Geometry Proof
**NEVER declare a pole's direction from a single backlit or frontal shot!**
Once you spot a candidate pole at `(cand_lat, cand_lng)`:
1. Run `gsv_hunter.py zoom --cid <cid> --tag lock --lat <cand_lat> --lng <cand_lng> --axis <axis_deg> --dist 35 --lateral 12 --fov 35` (auto-deduplicates repeated panos; or use `shot --pano-id` on bracketing `[G]` panos when `[CAoS]` clutter exists).
2. **Perpendicular Side-Profile Shot (`fov=45–55`) for Median/Curb Poles**: Adding 1 perpendicular cross-track `shot --pano-id` simultaneously gives sub-meter cross-track triangulation (`<1 m` RMS), unmistakable front-visor vs rear-backplate geometry, and visual proof of mounting type.
3. Inspect via `view_file` and explicitly verify all **3 Geometry Steps**:
   - **Step 1 (Landmark & Pano Bearing)**: State pano coord, date, `[G]`/`[CAoS]` source, heading, and visible landmark/street sign.
   - **Step 2 (Traffic Flow on Each Carriageway)**: Confirm lane arrows (`↑`/`↓`), upright vs upside-down pavement text (`禁行機車`/`50`), and vehicle front/rear orientation on BOTH carriageways.
   - **Step 3 (Front Lens vs Back Bracket from 2 Opposing Angles)**: Confirm which side shows the dark 2- or 3-lens face vs plain rear housing/mounting bracket:
     - **NEVER narrow official `雙向` / curbside no-median simultaneous dual-direction ("雙頭怪") / swivel-mount / dual-`警 52` poles — ALWAYS keep `dir = null`!**
     - Only assign single `enforced_dir` when official police listing explicitly specifies ONE direction AND dual-angle Street View proves fixed non-swivel one-way mounting (rear-shooting fixed poles: **lens facing direction = enforced traffic travel direction (`dir`)**).
     - Triangulate exact pole `(new_lat, new_lng)` to ±2 m from bracketing `[G]` panos.

### Phase 4 — Cleanup & Structured Verdict Output
1. Run `python3 scripts/gsv_hunter.py cleanup --cid <cid>`.
2. Return a concise structured block:
   - `verdict`: `LOCKED_L3` | `DUP_TWIN` | `SIGN_ONLY` | `STUCK_OLD_IMAGERY` | `STUCK_OCCLUDED` | `NO_POLE_FOUND`
   - `new_lat`, `new_lng`, `axis_deg`, `enforced_dir` (`float` or `null`), `limit_seen`
   - `3_step_proof`: 3 concise bullets citing pano coords/dates/headings
   - `static_calls_used`: count
   - `tuning_notes`: what worked or what made this camera hard (for continuous tuning!)

---

## Golden Anti-Pattern Reference (from Real Taiwan Cases)
- **Nearest-Junction `警 52` Entry (`d737d645f0c5` 龍園三路×梅獅路二段)**: `40 + 警 52` sat right at the Y-junction entry 190 m upstream of the gantry/curve — always check the nearest major upstream junction if no pole is visible at the raw coord!
- **Used-Car-Lot / Utility-Pole Camouflage (`6b4044edc88a` 民族路雙連一段168號前)**: Short yellow-black pole stood right at `168/174號` between parked white cars & a concrete utility pole — unmistakable in perpendicular curb shot (`axis ± 90°`)!
- **Sapling Tripod + Billboard Camouflage (`4144878b6481` 屏東187乙線19.66K)**: Grey housing blended into a colorful billboard behind wooden sapling stakes on the South curb opposite North-curb `警 52` — perpendicular curb shot isolated it cleanly (`0.18 m` RMS!).
- **Upstream Pole-Cluster Eclipse (`9cd5652b750b` 中正路四段353號前)**: Rear-shooting curb pole sat behind a traffic-signal mast + utility pole cluster → popped out at full size on reverse-looking (`_back`) `fov=75` shot from +100 m downstream (`0.80 m` RMS!).
- **Partial Median Demolition + Off-Axis Crop (`6fbe6cd584c0` 和強路58號前 & `11766ccd541b` 和強路127號前)**: Intact median west still held the pole `21.2°` off centerline (`0.07 m` RMS!), while `127號` had `58號`'s coord copy-pasted in the police PDF (251.7 m drift, `0.87 m` RMS!).
- **Curbside No-Median "雙頭怪" (`c8c42c07dfb1` 早月橋, `4144878b6481` 屏東187乙)**: Single-face box on curb of a road with NO raised median captures BOTH directions simultaneously — NEVER narrow official `雙向` into one-way!
- **Near-Anchor Side-Curb Crop + Bridge Parapet Camouflage (`c8c42c07dfb1` 早月橋)**: Pole stood `18.7 m` SE of `517巷口` on SW canal-bridge abutment behind yellow-black posts — always scout exact anchor at `fov=70` + perpendicular curb shots!
- **Backlit Box Flip (`b064ab97838c` 五權西×向上)**: Single frontal backlit shot fooled lens orientation → always lock with opposing/side angle.
- **Science Park LPR Gantry False Positive (`d737d645f0c5` 龍潭園區龍園三路)**: Symmetric twin-arm overhead LPR gantries at park gates with zero traditional pole.
- **Provincial Highway Legal-Direction vs Compass (`2881fb96a924` 石岡豐勢×廣華)**: `台3線` legal `北向南` runs East→West (`275.8°`).
- **Outlying-Island / New-Road Pre-Install Freeze (`27622fdf4568` 金門西海, `c93620ced23a` 屏2-1線)**: Official install date > all `[G]` panos → exit early as `STUCK_OLD_IMAGERY` in ≤ 12 calls.

## Tuning Log
- **v1.0–v1.5 (2027-01-01)**: Built 5-phase protocol, `osm-lookup` with main-road vs lane separation & bracketing, `[G]`/`[CAoS]` tagging, `shot --pano-id`, `fov 50→70`, Both-Curbs Gate, Upstream Pole-Cluster Eclipse Rule, Ironclad "雙頭怪" Rule.
- **v1.6–v1.6.1 (2027-01-01)**: Added **Perpendicular Anchor-Curb Shots (`axis ± 90°`)** rule (5× magnification against used-car-lot/sapling-billboard camouflage) and **Nearest-Major-Junction `警 52` Shortcut** (from `d737d645f0c5` user catch).