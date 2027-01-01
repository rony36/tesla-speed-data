#!/usr/bin/env python3
"""Stage 1.5 offline geometric audit (zero API keys, uses cached taiwan-latest.osm.pbf).

Closes the two main blind spots of Stage 1 (which only checked whether a camera
sits on ONE named road):
  A. Junction Two-Road Audit (`desc` names Road A × Road B):
     Checks whether Road A and Road B actually intersect near the camera's
     coordinates. Catches along-road drift where the camera sits on Road A
     hundreds of metres away from the stated cross street Road B.
  B. Provincial Highway Milestone Audit (公路局 7040 `highway=milestone` nodes):
     Checks provincial-highway (`台N線 XX.XK`) cameras for:
       1. Along-road km drift vs nearby OSM milestones.
       2. 180° opposite bearing vs the local km-increasing vector of milestones.

Usage:
    uv run --project /home/antigravity/tw-speed-trap/pipeline --with osmium \
        python3 scripts/stage1_5_geom_audit.py review/local_cache/taiwan-latest.osm.pbf
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import review_cameras as rc  # noqa: E402

NUMERALS = {
    n: str(i)
    for i, n in enumerate(
        "零 一 二 三 四 五 六 七 八 九 十 十一 十二 十三 十四 十五 十六 十七 十八 十九 二十".split()
    )
}

HIGHWAY_TYPES = {
    "motorway",
    "motorway_link",
    "trunk",
    "trunk_link",
    "primary",
    "primary_link",
    "secondary",
    "secondary_link",
    "tertiary",
    "tertiary_link",
    "unclassified",
    "residential",
    "living_street",
}

# Unambiguous Taiwan provincial highway monotonicity:
# odd N->S (km grows southward), even W->E (km grows eastward).
# Intentionally excludes curved/loop routes like 台2, 台7, 台12, 台26, 台74.
ODD_NS_ROUTES = {
    "1", "1甲", "1乙", "1丙", "1丁", "1戊", "1己",
    "3", "3甲", "3乙", "3丙",
    "9", "9甲", "9乙", "9丙", "9丁", "9戊",
    "11", "11甲", "11乙", "11丙",
    "13", "13甲",
    "15", "15甲",
    "17", "17甲", "17乙",
    "19", "19甲",
    "21", "21甲",
    "27", "27甲",
    "29", "31", "37", "39", "61", "63", "65",
}
EVEN_WE_ROUTES = {
    "4", "6", "8", "10", "14", "14甲", "14乙", "14丙", "14丁",
    "16", "18", "20", "20甲", "20乙", "22", "24", "28", "30",
    "62", "64", "66", "68", "72", "76", "78", "82", "84", "86", "88",
}

ROAD_SUFFIX = r"(?:大道|快速道路|快速公路|聯絡道|外環道|公路|馬路|道路|路|街|橋)"
CITY_PREFIX_RE = re.compile(
    r"^(?:[\u4e00-\u9fff]{1,3}(?:縣|市))?(?:[\u4e00-\u9fff]{1,3}(?:區|鄉|鎮|市))?"
)


def angle_diff(a: float, b: float) -> float:
    d = abs(a - b) % 360.0
    return min(d, 360.0 - d)


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def street_base(name: str) -> str:
    s = re.sub(r"\s+", "", name.replace("臺", "台").strip())
    s = re.sub(r"(?:[一二三四五六七八九十]+|[0-9]+)段$", "", s)
    return s


def parse_provincial_ref_km(desc: str) -> tuple[str | None, float | None]:
    text = re.sub(r"\s+", "", desc.replace("臺", "台"))
    m_ref = re.search(
        r"台([0-9]+|[一二三四五六七八九十]+)([甲乙丙丁戊己庚])?(?:線|(?=[0-9.]+[kK公里]))",
        text,
    )
    if not m_ref:
        return None, None
    ref = NUMERALS.get(m_ref[1], m_ref[1]) + (m_ref[2] or "")
    # Parse 123K+450 or 123.45K or 123.45公里
    after = text[m_ref.end() :]
    m_kp = re.search(r"^[^0-9]{0,6}(\d+)[kK]\+(\d+)", after)
    if m_kp:
        km = float(m_kp[1]) + float(m_kp[2]) / 1000.0
        return ref, km
    m_kd = re.search(r"^[^0-9]{0,6}(\d+(?:\.\d+)?)\s*(?:[kK]|公里)", after)
    if m_kd:
        return ref, float(m_kd[1])
    return ref, None


def parse_milestone_distance(raw: str) -> float | None:
    s = raw.strip().upper().replace(" ", "")
    m = re.match(r"^0*(\d+)K\+(\d+)$", s)
    if m:
        return float(m[1]) + float(m[2]) / 1000.0
    m = re.match(r"^0*(\d+(?:\.\d+)?)(?:KM)?$", s)
    if m:
        return float(m[1])
    return None


def parse_milestone_network(net: str) -> str | None:
    s = re.sub(r"\s+", "", net.replace("臺", "台"))
    m = re.match(r"^台([0-9]+)([甲乙丙丁戊己庚])?線?$", s)
    if not m:
        return None
    return m[1] + (m[2] or "")


def parse_junction_pair(desc: str) -> tuple[str, str] | None:
    """Extract (road_a_base, road_b_base) from clear 2-road intersection descriptions."""
    text = desc.replace("臺", "台")
    # Strip parenthetical notes & brackets
    text = re.sub(r"[\(（\[【][^\)\）\]】]*[\)）\]】]", "", text)
    text = re.sub(r"\s+", "", text)
    # Strip leading city/district (only if followed by a road name)
    m_pfx = re.match(
        r"^(?:[\u4e00-\u9fff]{2,3}[縣市])?(?:[\u4e00-\u9fff]{1,3}[區鄉鎮市])?", text
    )
    if m_pfx and m_pfx.end() > 0:
        rest = text[m_pfx.end() :]
        if len(rest) >= 4:
            text = rest
    sep_m = re.search(r"(.+?)(?:與|、|/|／|及|(?<=[路街道段橋線])和)(.+)", text)
    if not sep_m:
        return None
    left_raw, right_raw = sep_m[1], sep_m[2]

    def extract_road(s: str, side: str) -> str | None:
        # Remove trailing direction/position suffixes
        s = re.sub(
            r"(?:交叉口|岔路口|三叉路口|叉路口|前|旁|北上|南下|東向|西向|北向|南向|雙向).*$",
            "",
            s,
        )
        # Strip 路口 ONLY after 路/街/道/段/橋/線, otherwise strip just 口
        # so 中山路口 -> 中山路, while 慈音街路口 -> 慈音街
        s = re.sub(r"(?<=[路街道段橋線])路口$", "", s)
        s = re.sub(r"口$", "", s)
        if re.search(r"[巷弄號]", s):
            return None
        matches = list(
            re.finditer(
                r"([\u4e00-\u9fff]{1,8}(?:大道|快速道路|快速公路|聯絡道|外環道|公路|馬路|道路|路|街)(?:[一二三四五六七八九十0-9]+段)?)",
                s,
            )
        )
        if not matches:
            return None
        token = matches[-1][1] if side == "left" else matches[0][1]
        base = street_base(token)
        if len(base) < 3:
            return None
        if base in {
            "快速道路",
            "快速公路",
            "高架道路",
            "平面道路",
            "環河道路",
            "堤外便道",
            "聯外道路",
            "防汛道路",
        }:
            return None
        return base

    ra = extract_road(left_raw, "left")
    rb = extract_road(right_raw, "right")
    if not ra or not rb or ra == rb:
        return None
    return ra, rb


def cluster_points(pts: list[tuple[float, float]], radius_m: float = 120.0) -> list[tuple[float, float]]:
    clusters: list[list[tuple[float, float]]] = []
    for p in pts:
        placed = False
        for cl in clusters:
            if rc.haversine_m(p[0], p[1], cl[0][0], cl[0][1]) <= radius_m:
                cl.append(p)
                placed = True
                break
        if not placed:
            clusters.append([p])
    return [
        (sum(x[0] for x in cl) / len(cl), sum(x[1] for x in cl) / len(cl))
        for cl in clusters
    ]


def load_osm_index(pbf: Path, needed_road_bases: set[str]):
    """Single-pass load of milestones + node sets for all needed road names."""
    import osmium

    # 1. Milestones (nodes with highway=milestone)
    milestones: dict[str, list[tuple[float, float, float]]] = defaultdict(list)
    for n in osmium.FileProcessor(str(pbf), osmium.osm.NODE).with_filter(
        osmium.filter.TagFilter(("highway", "milestone"))
    ):
        if not n.location.valid():
            continue
        net = n.tags.get("network", "")
        dist_raw = n.tags.get("distance", "")
        ref = parse_milestone_network(net)
        km = parse_milestone_distance(dist_raw)
        if ref is not None and km is not None:
            milestones[ref].append((km, n.location.lat, n.location.lon))
    for ref in milestones:
        milestones[ref].sort(key=lambda x: x[0])

    # 2. Named road nodes for junction audit
    road_nodes: dict[str, dict[int, tuple[float, float]]] = defaultdict(dict)
    reader = (
        osmium.FileProcessor(str(pbf), osmium.osm.NODE | osmium.osm.WAY)
        .with_locations()
        .with_filter(osmium.filter.EntityFilter(osmium.osm.WAY))
        .with_filter(osmium.filter.KeyFilter("highway"))
    )
    way_count = 0
    for way in reader:
        if way.tags["highway"] not in HIGHWAY_TYPES:
            continue
        name = way.tags.get("name", "")
        if not name:
            continue
        base = street_base(name)
        if base not in needed_road_bases:
            continue
        way_count += 1
        bucket = road_nodes[base]
        for n in way.nodes:
            if n.location.valid():
                bucket[n.ref] = (n.location.lat, n.location.lon)

    return milestones, road_nodes, way_count


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage 1.5 intersection + milestone audit")
    parser.add_argument("pbf", type=Path, help="Path to taiwan-latest.osm.pbf")
    parser.add_argument(
        "--out-json",
        type=Path,
        default=ROOT / "review/local_cache/stage1_5_results.json",
    )
    parser.add_argument(
        "--write-ledger",
        action="store_true",
        help="Write Stage 1.5 `geom` checks into review/camera_reviews.jsonl",
    )
    args = parser.parse_args()

    cameras = [c for c in rc.load_cameras().values() if c["type"] == "fixed"]
    stage1_path = ROOT / "review/local_cache/stage1_osm_results.json"
    stage1_map = (
        {r["id"]: r for r in json.loads(stage1_path.read_text(encoding="utf-8"))}
        if stage1_path.exists()
        else {}
    )

    # Pre-parse junction pairs
    junc_targets: dict[str, tuple[str, str]] = {}
    needed_bases: set[str] = set()
    for c in cameras:
        pair = parse_junction_pair(c.get("desc") or "")
        if pair:
            junc_targets[c["id"]] = pair
            needed_bases.update(pair)

    print(
        f"Stage 1.5: {len(cameras)} fixed cameras, {len(junc_targets)} 2-road junctions "
        f"({len(needed_bases)} distinct road names). Loading OSM...",
        file=sys.stderr,
    )
    milestones, road_nodes, way_count = load_osm_index(args.pbf, needed_bases)
    ms_total = sum(len(v) for v in milestones.values())
    print(
        f"Loaded {ms_total} provincial milestones across {len(milestones)} routes, "
        f"and {way_count} matching named road ways.",
        file=sys.stderr,
    )

    # --- Audit A: Junction two-road intersection check ---
    junc_stats = Counter()
    junc_drifts = []
    geom_records: dict[str, dict] = {}
    for c in cameras:
        pair = junc_targets.get(c["id"])
        if not pair:
            continue
        ra, rb = pair
        na = road_nodes.get(ra)
        nb = road_nodes.get(rb)
        if not na or not nb:
            junc_stats["osm_road_missing"] += 1
            continue
        lat, lon = float(c["lat"]), float(c["lng"])
        shared_ids = na.keys() & nb.keys()
        shared_pts = [
            na[nid]
            for nid in shared_ids
            if rc.haversine_m(lat, lon, na[nid][0], na[nid][1]) <= 15000.0
        ]
        if not shared_pts:
            near_a = [
                p for p in na.values() if rc.haversine_m(lat, lon, p[0], p[1]) <= 120.0
            ]
            near_b = [
                p for p in nb.values() if rc.haversine_m(lat, lon, p[0], p[1]) <= 120.0
            ]
            if near_a and near_b:
                junc_stats["verified_grade_sep"] += 1
                geom_records[c["id"]] = {
                    "status": "verified",
                    "method": "osm_junction_grade_sep",
                }
                continue
            junc_stats["no_osm_intersection_15km"] += 1
            continue

        clusters = cluster_points(shared_pts, radius_m=120.0)
        dists = sorted(
            (rc.haversine_m(lat, lon, cl[0], cl[1]), cl) for cl in clusters
        )
        best_dist, best_cl = dists[0]
        if best_dist <= 120.0:
            junc_stats["verified_exact"] += 1
            geom_records[c["id"]] = {
                "status": "verified",
                "method": "osm_junction",
                "junc_dist_m": round(best_dist, 1),
            }
        else:
            junc_stats["drift"] += 1
            s1 = stage1_map.get(c["id"], {})
            junc_drifts.append(
                {
                    "id": c["id"],
                    "city": c.get("city"),
                    "desc": c.get("desc"),
                    "src": c.get("src"),
                    "limit": c.get("limit"),
                    "dir": c.get("dir"),
                    "stage1_status": s1.get("status"),
                    "roads": [ra, rb],
                    "cam_lat": lat,
                    "cam_lng": lon,
                    "osm_junc_lat": round(best_cl[0], 6),
                    "osm_junc_lng": round(best_cl[1], 6),
                    "drift_m": round(best_dist, 1),
                    "cluster_count_15km": len(clusters),
                }
            )
            geom_records[c["id"]] = {
                "status": "needs_human",
                "method": "osm_junction",
                "note": f"JUNCTION_DRIFT({best_dist:.0f}m from {ra}x{rb}@{best_cl[0]:.5f},{best_cl[1]:.5f})",
            }

    junc_drifts.sort(key=lambda x: -x["drift_m"])

    # --- Audit B: Provincial highway milestone check ---
    ms_stats = Counter()
    ms_anomalies = []
    # First collect per-route km offsets to detect renumbered corridors
    route_cam_records = []
    for c in cameras:
        ref, cam_km = parse_provincial_ref_km(c.get("desc") or "")
        if not ref or cam_km is None:
            continue
        pts = milestones.get(ref)
        if not pts:
            ms_stats["no_route_milestones"] += 1
            continue
        lat, lon = float(c["lat"]), float(c["lng"])
        # Nearest milestone spatially within 5km
        near_ms = sorted(
            (rc.haversine_m(lat, lon, mlat, mlon), mkm, mlat, mlon)
            for mkm, mlat, mlon in pts
            if abs(mlat - lat) < 0.06 and abs(mlon - lon) < 0.06
        )
        near_ms = [x for x in near_ms if x[0] <= 5000.0]
        if not near_ms:
            ms_stats["no_nearby_milestone"] += 1
            continue
        nearest_dist, nearest_km, nlat, nlon = near_ms[0]
        km_offset = cam_km - nearest_km
        route_cam_records.append((c, ref, cam_km, near_ms, km_offset))

    # Local neighbor km_offset per route (handles piecewise renumbering like 台9 蘇花改/南迴改)
    by_route_km: dict[str, list[tuple[float, float, str]]] = defaultdict(list)
    for c, ref, cam_km, near_ms, off in route_cam_records:
        by_route_km[ref].append((near_ms[0][1], off, c["id"]))

    for c, ref, cam_km, near_ms, km_offset in route_cam_records:
        ms_stats["checked"] += 1
        nearest_dist, nearest_km, nlat, nlon = near_ms[0]
        lat, lon = float(c["lat"]), float(c["lng"])
        desc = c.get("desc") or ""
        flags = []

        # 1. Position km drift: flag only if raw |km_offset| > 1.5km AND differs >1.5km
        # from the nearest 2 same-route cameras within 30km along the highway
        neighbors = sorted(
            (abs(nkm - nearest_km), noff)
            for nkm, noff, nid in by_route_km[ref]
            if nid != c["id"] and abs(nkm - nearest_km) <= 30.0
        )[:2]
        local_ref_off = (
            sum(x[1] for x in neighbors) / len(neighbors)
            if neighbors
            else 0.0
        )
        if abs(km_offset) > 1.5 and abs(km_offset - local_ref_off) > 1.5:
            stated = min(milestones[ref], key=lambda x: abs(x[0] - cam_km))
            stated_dist = rc.haversine_m(lat, lon, stated[1], stated[2])
            flags.append(
                f"KM_DRIFT(stated={cam_km}K, near_ms={nearest_km}K@{nearest_dist:.0f}m, "
                f"local_off={local_ref_off:+.1f}K, stated_ms_dist={stated_dist:.0f}m)"
            )

        # 2. Bearing flip check against local milestone km-increasing vector
        cam_dir = c.get("dir")
        m_dir_word = re.search(r"([南北東西])(?:向|下|上|行)|往([南北東西])", desc)
        if cam_dir is not None and m_dir_word and (ref in ODD_NS_ROUTES or ref in EVEN_WE_ROUTES):
            dch = m_dir_word[1] or m_dir_word[2]
            expected_sign = None
            if ref in ODD_NS_ROUTES and dch in {"南", "北"}:
                expected_sign = 1 if dch == "南" else -1
            elif ref in EVEN_WE_ROUTES and dch in {"東", "西"}:
                expected_sign = 1 if dch == "東" else -1

            if expected_sign is not None:
                pts = milestones[ref]
                lo_cands = [
                    p for p in pts
                    if 0.2 <= (nearest_km - p[0]) <= 3.0
                    and rc.haversine_m(lat, lon, p[1], p[2]) <= 4000.0
                ]
                hi_cands = [
                    p for p in pts
                    if 0.2 <= (p[0] - nearest_km) <= 3.0
                    and rc.haversine_m(lat, lon, p[1], p[2]) <= 4000.0
                ]
                if lo_cands and hi_cands:
                    ms_stats["bearing_checked"] += 1
                    p_lo = max(lo_cands, key=lambda p: p[0])
                    p_hi = min(hi_cands, key=lambda p: p[0])
                    inc_brg = bearing_deg(p_lo[1], p_lo[2], p_hi[1], p_hi[2])
                    exp_brg = inc_brg if expected_sign == 1 else (inc_brg + 180.0) % 360.0
                    diff = angle_diff(cam_dir, exp_brg)
                    if diff > 120.0:
                        flags.append(
                            f"BEARING_180_FLIP(dir={cam_dir:.0f}, ms_exp={exp_brg:.0f}, diff={diff:.0f}deg)"
                        )
                    elif diff > 60.0:
                        flags.append(
                            f"BEARING_SKEW(dir={cam_dir:.0f}, ms_exp={exp_brg:.0f}, diff={diff:.0f}deg)"
                        )

        if flags:
            ms_stats["flagged"] += 1
            s1 = stage1_map.get(c["id"], {})
            ms_anomalies.append(
                {
                    "id": c["id"],
                    "city": c.get("city"),
                    "desc": desc,
                    "src": c.get("src"),
                    "limit": c.get("limit"),
                    "dir": cam_dir,
                    "ref": f"台{ref}線",
                    "cam_km": cam_km,
                    "nearest_ms_km": nearest_km,
                    "nearest_ms_dist_m": round(nearest_dist, 1),
                    "stage1_status": s1.get("status"),
                    "lat": lat,
                    "lng": lon,
                    "flags": flags,
                }
            )
            geom_records[c["id"]] = {
                "status": "needs_human",
                "method": "osm_milestone_7040",
                "note": "; ".join(flags),
            }
        else:
            ms_stats["ok"] += 1
            if c["id"] not in geom_records:
                geom_records[c["id"]] = {
                    "status": "verified",
                    "method": "osm_milestone_7040",
                }

    out = {
        "junction_stats": dict(junc_stats),
        "junction_drifts": junc_drifts,
        "milestone_stats": dict(ms_stats),
        "milestone_anomalies": ms_anomalies,
    }
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n=== Audit A: 2-Road Junction Check ===")
    print(f"  stats: {dict(junc_stats)}")
    print(f"  drifts (>120m from true OSM junction): {len(junc_drifts)}")
    for d in junc_drifts:
        tag = "NEW(passed S1!)" if d["stage1_status"] == "verified" else f"S1={d['stage1_status']}"
        print(
            f"  [{tag:<15}] {d['id']:<14} {d['city']:<4} drift={d['drift_m']:>7.0f}m "
            f"(cl={d['cluster_count_15km']}) {d['roads']} | {d['desc']}"
        )

    print(f"\n=== Audit B: Provincial Highway Milestone Check (7040) ===")
    print(f"  stats: {dict(ms_stats)}")
    print(f"  anomalies: {len(ms_anomalies)}")
    for m in ms_anomalies:
        tag = "NEW(passed S1!)" if m["stage1_status"] == "verified" else f"S1={m['stage1_status']}"
        print(
            f"  [{tag:<15}] {m['id']:<14} {m['city']:<4} {m['ref']:<6} {m['desc']} | {m['flags']}"
        )

    if args.write_ledger:
        ledger = rc.load_ledger()
        date_str = rc.today_iso()
        updated = 0
        for cid, gchk in geom_records.items():
            rec = ledger.get(cid)
            if not rec:
                continue
            rec.setdefault("checks", {})["geom"] = {**gchk, "at": date_str}
            updated += 1
        rc.save_ledger(ledger)
        print(f"\nUpdated `geom` check for {updated} cameras in review/camera_reviews.jsonl")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
