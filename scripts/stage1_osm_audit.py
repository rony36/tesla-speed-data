#!/usr/bin/env python3
"""Stage 1 offline OSM audit for fixed speed cameras.

Uses Geofabrik's `taiwan-latest.osm.pbf` (via `osmium`) to check every active
`fixed` camera in `tw_speed_cameras.json`:
  1. Computes exact host road centerline distance (`dist_m`) and tangent axis
     (`axis_deg` in [0, 180)) for BOTH directed and undirected cameras (used
     downstream by Stage 2 Street View heading selection).
  2. Flags coordinate anomalies:
       - `NO_ROAD_NEARBY`: no drivable OSM road within 40m
       - `ROAD_NAME_MISMATCH`: description names a road/route, but no OSM way
         within 90m matches any road/route mentioned in description
       - `FAR_FROM_HOST_ROAD`: matched named host road is >35m away
  3. Flags bearing anomalies (for directed cameras):
       - `BEARING_OFF_ROAD`: camera `dir` deviates >45° from matched host road
         axis (and no cross-street at a junction explains it within 45°)

Run via uv with osmium:
    uv run --project /home/antigravity/tw-speed-trap/pipeline --with osmium \
        python3 scripts/stage1_osm_audit.py review/local_cache/taiwan-latest.osm.pbf
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import review_cameras as rc  # noqa: E402

HOST_RADIUS_M = 90.0
ANY_RADIUS_M = 40.0
CROSS_RADIUS_M = 50.0
SPREAD_M = 15.0
TANGENT_M = 45.0
FAR_ROAD_M = 35.0
BEARING_WARN_DEG = 45.0
_CELL = 0.0015

RANK = {
    "motorway": 6,
    "trunk": 5,
    "primary": 4,
    "secondary": 3,
    "tertiary": 2,
    "unclassified": 1,
    "residential": 1,
    "living_street": 0,
    "service": 0,
}

NUMERALS = {
    n: str(i)
    for i, n in enumerate(
        "零 一 二 三 四 五 六 七 八 九 十 十一 十二 十三 十四 十五 十六 十七 十八 十九 二十 二十一 二十二 二十三 二十四 二十五 二十六".split()
    )
}

# Road-like name token in a camera description (used to tell whether description
# actually names a street/bridge/tunnel/route vs only a landmark or km marker).
NAMED_ROAD_RE = re.compile(
    r"[\u4e00-\u9fff]{1,8}(?:大道|快速道路|快速公路|聯絡道|外環道|環河路|公路|馬路|道路|路|街|橋|隧道)"
)

# Strictly 1-to-1 official Taiwan expressway/viaduct name aliases between
# police descriptions and OSM `name` tags (never masks cross-road swaps).
ROAD_ALIASES: list[tuple[str, tuple[str, ...]]] = [
    ("中彰快速道路", ("快官霧峰線", "台74")),
    ("快速道路86線", ("台南關廟線",)),
    ("台62甲", ("基隆港東岸聯外道路",)),
    ("市民高架道", ("市民大道高架道路",)),
    ("建國高架道", ("建國快速道路",)),
    ("基隆高架道", ("基隆路高架道路",)),
    ("水源快道路", ("水源快速道路",)),
    ("大中高架道路", ("高雄都會區快速道路",)),
    ("新生高架道路", ("高雄港聯外高架道路",)),
    ("中山高架橋", ("中山高架道路",)),
    ("西岸高架橋", ("基隆港西高架橋",)),
    ("西濱快速公路", ("西濱路", "西部濱海快速公路")),
    ("濱海公路", ("西部濱海公路",)),
    ("中正路三坑", ("中正路三坑段",)),
    ("景觀大道", ("茄苳景觀大道",)),
    ("環港南路", ("環港路",)),
    ("安平港路聯外道路", ("安平港聯外道路",)),
    ("南科高雄園區中山高聯絡道", ("中山高南科高雄園區聯絡道",)),
    ("金福路之高架聯絡道", ("三國通道",)),
    ("復興北路", ("復北地下道",)),
]

TOWNSHIP_REF_RE = re.compile(
    r"([北桃竹苗中彰投雲嘉南高屏宜花東澎金馬])\s*([0-9]{1,3}(?:-[0-9]+)?)\s*(?:線|鄉道|縣道|市道|區道|[0-9.]+\s*[kK])?"
)


@dataclass
class Way:
    kind: str
    link: bool
    name: str
    refs: frozenset[str]
    points: list[tuple[float, float]]
    numbered: bool = False


def angle(a: float, b: float) -> float:
    d = abs(a - b) % 360.0
    return min(d, 360.0 - d)


def axis_diff(dir_deg: float, axis_deg: float) -> float:
    return min(angle(dir_deg, axis_deg), angle(dir_deg, (axis_deg + 180.0) % 360.0))


def street_base(name: str) -> str:
    s = name.replace("臺", "台").strip()
    s = re.sub(r"\s+", "", s)
    s = re.sub(r"(?:[一二三四五六七八九十]+|[0-9]+)段$", "", s)
    return s


def freeway_ref(description: str) -> str | None:
    m = re.search(
        r"國道\s*([0-9]+|[一二三四五六七八九十]+)\s*號?\s*([甲乙])?", description
    )
    return NUMERALS.get(m[1], m[1]) + (m[2] or "") if m else None


def numbered_roads(description: str) -> list[str]:
    text = re.sub(r"\s+", "", description.replace("臺", "台"))
    refs: list[str] = []
    for m in re.finditer(
        r"台([0-9]+|[一二三四五六七八九十]+)([甲乙丙丁戊己庚])?(?:線|[0-9.]+[kK公里]|快速)",
        text,
    ):
        r = NUMERALS.get(m[1], m[1]) + (m[2] or "")
        if r not in refs:
            refs.append(r)
    for m in re.finditer(
        r"(?:縣道|市道)([0-9]{2,3})([甲乙丙丁])?|(?<![0-9])([0-9]{3})([甲乙丙丁])?(?:縣道|市道|線)",
        text,
    ):
        r = (m[1] or m[3]) + (m[2] or m[4] or "")
        if r not in refs:
            refs.append(r)
    for m in TOWNSHIP_REF_RE.finditer(text):
        r = f"{m[1]}{m[2]}"
        if r not in refs:
            refs.append(r)
    if "中彰快速道路" in text and "74" not in refs:
        refs.append("74")
    if "快速道路86線" in text and "86" not in refs:
        refs.append("86")
    return refs


def is_junction(description: str) -> bool:
    return (
        re.search(r"[與、/／]|[路街道段巷線]\s*[和及]|[路街]\s*口|交叉|交流道", description)
        is not None
    )


def _cells_of(points: list[tuple[float, float]]):
    for (a, b), (c, d) in zip(points, points[1:]):
        n = max(1, int(max(abs(a - c), abs(b - d)) / _CELL) + 1)
        for i in range(n + 1):
            yield int((a + (c - a) * i / n) // _CELL), int(
                (b + (d - b) * i / n) // _CELL
            )


def load_ways(pbf: Path, coords: list[tuple[float, float]]) -> list[Way]:
    import osmium

    cells: set[tuple[int, int]] = set()
    for lat, lon in coords:
        r, c = int(lat // _CELL), int(lon // _CELL)
        cells.update((r + i, c + j) for i in (-1, 0, 1) for j in (-1, 0, 1))

    route_refs: dict[int, set[str]] = defaultdict(set)
    for rel in osmium.FileProcessor(str(pbf), osmium.osm.RELATION):
        if (
            rel.tags.get("route") == "road"
            and rel.tags.get("network", "").startswith("TW")
            and rel.tags.get("ref")
        ):
            for member in rel.members:
                if member.type == "w":
                    route_refs[member.ref].add(rel.tags["ref"])

    ways: list[Way] = []
    reader = (
        osmium.FileProcessor(str(pbf), osmium.osm.NODE | osmium.osm.WAY)
        .with_locations()
        .with_filter(osmium.filter.EntityFilter(osmium.osm.WAY))
        .with_filter(osmium.filter.KeyFilter("highway"))
    )
    for way in reader:
        kind = way.tags["highway"]
        link = kind.endswith("_link")
        kind = kind.removesuffix("_link")
        if kind not in RANK:
            continue
        points = [
            (n.location.lat, n.location.lon)
            for n in way.nodes
            if n.location.valid()
        ]
        if len(points) < 2 or not any(cell in cells for cell in _cells_of(points)):
            continue
        raw_refs = set(filter(None, re.split(r"[;,]", way.tags.get("ref", ""))))
        # Normalize refs like "台1線" -> "1" as well as keeping raw ref
        norm_refs = set(route_refs.get(way.id, set())) | raw_refs
        for rr in list(raw_refs):
            m = re.match(r"^[台臺]([0-9]+[甲乙丙丁戊己庚]?)(?:線)?$", rr.strip())
            if m:
                norm_refs.add(m.group(1))
        ways.append(
            Way(
                kind=kind,
                link=link,
                name=way.tags.get("name", ""),
                refs=frozenset(norm_refs),
                points=points,
                numbered=way.id in route_refs,
            )
        )
    return ways


def local_bearing(
    points: list[tuple[float, float]], lat: float, lon: float
) -> tuple[float, float]:
    kx, ky = 111_320.0 * math.cos(math.radians(lat)), 110_540.0
    flat = [((lo - lon) * kx, (la - lat) * ky) for la, lo in points]
    along, best, at = [0.0], math.inf, 0.0
    for (x1, y1), (x2, y2) in zip(flat, flat[1:]):
        dx, dy = x2 - x1, y2 - y1
        length = math.hypot(dx, dy)
        t = (
            0.0
            if length == 0
            else max(0.0, min(1.0, -(x1 * dx + y1 * dy) / (length * length)))
        )
        distance = math.hypot(x1 + t * dx, y1 + t * dy)
        if distance < best:
            best, at = distance, along[-1] + t * length
        along.append(along[-1] + length)

    def position(s: float) -> tuple[float, float]:
        s = max(0.0, min(along[-1], s))
        for i in range(1, len(along)):
            if s <= along[i] or i == len(along) - 1:
                span = along[i] - along[i - 1]
                t = 0.0 if span == 0 else (s - along[i - 1]) / span
                (x1, y1), (x2, y2) = flat[i - 1], flat[i]
                return x1 + t * (x2 - x1), y1 + t * (y2 - y1)
        raise AssertionError("polyline with fewer than two points")

    (xa, ya), (xb, yb) = position(at - TANGENT_M), position(at + TANGENT_M)
    return best, math.degrees(math.atan2(xb - xa, yb - ya)) % 360.0


class RoadIndex:
    def __init__(self, ways: list[Way]):
        self.ways = ways
        self.cells: dict[tuple[int, int], set[int]] = defaultdict(set)
        for k, way in enumerate(ways):
            for cell in _cells_of(way.points):
                self.cells[cell].add(k)

    def near(
        self, lat: float, lon: float, radius: float
    ) -> list[tuple[float, float, Way]]:
        r, c = int(lat // _CELL), int(lon // _CELL)
        found: set[int] = set()
        for i in (-1, 0, 1):
            for j in (-1, 0, 1):
                found |= self.cells.get((r + i, c + j), set())
        hits = []
        for k in found:
            distance, local = local_bearing(self.ways[k].points, lat, lon)
            if distance <= radius:
                hits.append((distance, local, self.ways[k]))
        return sorted(hits, key=lambda h: h[0])


def normalize_desc_for_match(desc: str) -> str:
    s = desc.replace("臺", "台")
    s = re.sub(r"\s+", "", s)
    return s


def audit_camera(index: RoadIndex, cam: dict) -> dict:
    lat, lon = float(cam["lat"]), float(cam["lng"])
    desc = cam.get("desc") or ""
    text = normalize_desc_for_match(desc)
    cam_dir = cam.get("dir")

    near = index.near(lat, lon, HOST_RADIUS_M)
    fwy = freeway_ref(desc)
    refs = numbered_roads(desc)
    desc_names_road = bool(fwy or refs or NAMED_ROAD_RE.search(text))

    # Nearest non-service roads for diagnostics
    nearest_labels: list[str] = []
    seen_lbl: set[str] = set()
    for d, _, w in near:
        if w.kind == "service":
            continue
        lbl = w.name or (",".join(sorted(w.refs)) if w.refs else w.kind)
        if lbl and lbl not in seen_lbl:
            seen_lbl.add(lbl)
            nearest_labels.append(f"{lbl}({d:.0f}m)")
        if len(nearest_labels) >= 3:
            break

    how = "none"
    matched_hits: list[tuple[float, float, Way]] = []

    if fwy is not None:
        mways = [h for h in near if h[2].kind == "motorway" and not h[2].link]
        fwy_hits = [h for h in mways if fwy in h[2].refs] or mways
        if fwy_hits:
            how = "freeway"
            matched_hits = [h for h in fwy_hits if h[0] <= fwy_hits[0][0] + SPREAD_M]
        else:
            # Also check motorway_link (e.g. ramp cameras)
            links = [h for h in near if h[2].kind == "motorway"]
            if links:
                how = "freeway_link"
                matched_hits = [h for h in links if h[0] <= links[0][0] + SPREAD_M]
    else:
        alias_targets: list[str] = []
        for desc_kw, osm_kws in ROAD_ALIASES:
            if desc_kw in text:
                alias_targets.extend(osm_kws)
        by_road: dict[str, list[tuple[float, float, Way]]] = defaultdict(list)
        for h in near:
            w = h[2]
            w_name_norm = street_base(w.name)
            if refs:
                for r in refs:
                    if r in w.refs or (r and r in w_name_norm):
                        by_road[f"ref:{r}"].append(h)
            if len(w_name_norm) >= 2 and w_name_norm in text:
                by_road[w_name_norm].append(h)
            elif w_name_norm and any(ak in w_name_norm for ak in alias_targets):
                by_road[f"alias:{w_name_norm}"].append(h)
        # Drop lanes (巷/弄) if main streets matched
        lanes = {k for k in by_road if re.search(r"[巷弄]", k)}
        if lanes and len(lanes) < len(by_road):
            for k in lanes:
                del by_road[k]
        if by_road:
            how = "named"
            for hits in by_road.values():
                main = [h for h in hits if not h[2].link] or hits
                matched_hits.extend(
                    h for h in main if h[0] <= main[0][0] + SPREAD_M
                )
            matched_hits.sort(key=lambda h: h[0])

    flags: list[str] = []
    if not matched_hits:
        any_hits = [
            h for h in near if h[0] <= ANY_RADIUS_M and h[2].kind != "service"
        ]
        if not any_hits:
            flags.append("NO_ROAD_NEARBY")
            return {
                "id": cam["id"],
                "city": cam.get("city") or "",
                "desc": desc,
                "lat": lat,
                "lng": lon,
                "dir": cam_dir,
                "limit": cam.get("limit"),
                "src": cam.get("src"),
                "how": "none",
                "dist_m": round(near[0][0], 1) if near else None,
                "axis_deg": None,
                "matched_road": "",
                "nearest_roads": nearest_labels,
                "flags": flags,
                "status": "needs_human",
            }
        how = "any"
        matched_hits = any_hits
        if desc_names_road:
            flags.append("ROAD_NAME_MISMATCH")

    primary = matched_hits[0]
    dist_m = round(primary[0], 1)
    # If camera has a dir, pick the matched road whose axis best aligns with dir
    if cam_dir is not None:
        # At junctions, allow cross streets within CROSS_RADIUS_M to explain dir
        candidate_hits = list(matched_hits)
        if is_junction(desc):
            top_rank = max(RANK[h[2].kind] for h in matched_hits)
            candidate_hits.extend(
                h
                for h in near
                if h[0] <= CROSS_RADIUS_M
                and not h[2].link
                and RANK[h[2].kind] >= max(1, top_rank - 1)
            )
        best_dir_hit = min(candidate_hits, key=lambda h: axis_diff(cam_dir, h[1]))
        off_deg = round(axis_diff(cam_dir, best_dir_hit[1]), 1)
        chosen = best_dir_hit
    else:
        off_deg = None
        chosen = primary

    axis_deg = round(chosen[1] % 180.0, 1)
    matched_label = (
        chosen[2].name
        or (",".join(sorted(chosen[2].refs)) if chosen[2].refs else chosen[2].kind)
    )

    if how in {"freeway", "freeway_link", "named"} and dist_m > FAR_ROAD_M:
        flags.append(f"FAR_FROM_HOST_ROAD({dist_m}m)")

    if off_deg is not None and off_deg > BEARING_WARN_DEG:
        flags.append(f"BEARING_OFF_ROAD({off_deg}deg)")

    status = "needs_human" if flags else "verified"
    return {
        "id": cam["id"],
        "city": cam.get("city") or "",
        "desc": desc,
        "lat": lat,
        "lng": lon,
        "dir": cam_dir,
        "limit": cam.get("limit"),
        "src": cam.get("src"),
        "how": how,
        "dist_m": dist_m,
        "axis_deg": axis_deg,
        "off_deg": off_deg,
        "matched_road": matched_label,
        "nearest_roads": nearest_labels,
        "flags": flags,
        "status": status,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage 1 offline OSM camera audit")
    parser.add_argument("pbf", type=Path, help="Path to taiwan-latest.osm.pbf")
    parser.add_argument(
        "--type", default="fixed", choices=["fixed", "all"], help="Camera type scope"
    )
    parser.add_argument(
        "--write-ledger",
        action="store_true",
        help="Update review/camera_reviews.jsonl with Stage 1 osm results",
    )
    parser.add_argument(
        "--out-json",
        type=Path,
        default=ROOT / "review/local_cache/stage1_osm_results.json",
    )
    args = parser.parse_args()

    cameras = list(rc.load_cameras().values())
    scoped = [
        c for c in cameras if args.type == "all" or c["type"] == args.type
    ]
    print(f"Loading OSM ways near {len(scoped)} cameras from {args.pbf} ...", file=sys.stderr)
    ways = load_ways(args.pbf, [(float(c["lat"]), float(c["lng"])) for c in scoped])
    print(f"Indexed {len(ways)} OSM ways.", file=sys.stderr)
    index = RoadIndex(ways)

    results = [audit_camera(index, c) for c in scoped]
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    status_counts = Counter(r["status"] for r in results)
    how_counts = Counter(r["how"] for r in results)
    flag_counts = Counter(
        f.split("(")[0] for r in results for f in r["flags"]
    )
    print(
        f"Stage 1 OSM audit complete: total={len(results)}, "
        f"verified={status_counts['verified']}, needs_human={status_counts['needs_human']}"
    )
    print(f"  match mode: {dict(how_counts)}")
    print(f"  flag counts: {dict(flag_counts)}")

    if args.write_ledger:
        ledger = rc.load_ledger()
        date_str = rc.today_iso()
        updated = 0
        for r in results:
            rec = ledger.get(r["id"])
            if not rec:
                continue
            chk: dict[str, object] = {
                "status": r["status"],
                "at": date_str,
                "method": "geofabrik_osm",
                "how": r["how"],
            }
            if r["dist_m"] is not None:
                chk["dist_m"] = r["dist_m"]
            if r["axis_deg"] is not None:
                chk["axis_deg"] = r["axis_deg"]
            if r["flags"]:
                chk["note"] = "; ".join(r["flags"])
                if r["nearest_roads"]:
                    chk["note"] = f"{chk['note']} | near: {', '.join(r['nearest_roads'][:2])}"
            rec.setdefault("checks", {})["osm"] = chk
            updated += 1
        rc.save_ledger(ledger)
        print(f"Updated `osm` check for {updated} cameras in review/camera_reviews.jsonl")
    else:
        print(f"(Dry run — full results written to {args.out_json.relative_to(ROOT)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
