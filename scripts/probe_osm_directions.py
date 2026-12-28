#!/usr/bin/env python3
"""Dry-run probe: test how many remaining missing-direction Taiwan cameras can get bearings from OSM Overpass API.

Never modifies tw_speed_cameras.json. Designed to run in GitHub Actions (workflow_dispatch).
"""

from __future__ import annotations

import csv
import io
import json
import math
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_FILE = ROOT / "tw_speed_cameras.json"
NPA_7320_CSV_URL = (
    "https://opdadm.moi.gov.tw/api/v1/no-auth/resource/api/dataset/"
    "EA5E6FCD-B82D-43B7-A5CF-E9893253187E/resource/"
    "9FC3D995-8F1D-4BC8-B1F1-3BAA7848C699/download"
)
OVERPASS_URL = "https://overpass-api.de/api/interpreter"
TARGET_IDS = {"6be214cac424", "953446b28786"}  # 桃園市 中豐北路與大圳路一段口


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(max(0.0, a)), math.sqrt(max(0.0, 1 - a)))


def point_to_seg_dist(plat: float, plng: float, lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    cosl = math.cos(math.radians(plat))
    mx = (lng2 - lng1) * 111_320 * cosl
    my = (lat2 - lat1) * 110_540
    px = (plng - lng1) * 111_320 * cosl
    py = (plat - lat1) * 110_540
    denom = mx * mx + my * my
    if denom == 0:
        return math.hypot(px, py)
    t = max(0.0, min(1.0, (px * mx + py * my) / denom))
    return math.hypot(px - t * mx, py - t * my)


def fetch_npa_lookup() -> dict[tuple[float, float], str]:
    req = urllib.request.Request(NPA_7320_CSV_URL, headers={"User-Agent": "tesla-speed-data-osm-probe/1.0"})
    with urllib.request.urlopen(req, timeout=25) as resp:
        text = resp.read().decode("utf-8-sig", errors="replace")
    lookup: dict[tuple[float, float], str] = {}
    for row in csv.reader(io.StringIO(text)):
        if len(row) < 9:
            continue
        try:
            lng, lat = float(row[5].strip()), float(row[6].strip())
        except ValueError:
            continue
        if 20.0 <= lat <= 27.0 and 117.0 <= lng <= 123.5:
            lookup[(round(lat, 4), round(lng, 4))] = row[7].strip()
    return lookup


def query_overpass_batch(points: list[dict]) -> dict:
    clauses = []
    for p in points:
        lat, lng = p["lat"], p["lng"]
        clauses.append(f'node["highway"="speed_camera"](around:30,{lat},{lng});')
        clauses.append(
            f'way["highway"~"^(motorway|trunk|primary|secondary|tertiary|unclassified|residential|motorway_link|trunk_link|primary_link)$"](around:20,{lat},{lng});'
        )
    q = "[out:json][timeout:45];(\n" + "\n".join(clauses) + "\n);out geom;"
    data = urllib.parse.urlencode({"data": q}).encode("utf-8")
    for attempt in range(3):
        try:
            req = urllib.request.Request(
                OVERPASS_URL,
                data=data,
                headers={"User-Agent": "tesla-speed-data-osm-probe/1.0"},
            )
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            wait_s = 5 * (attempt + 1)
            print(f"WARN: Overpass attempt {attempt+1} failed ({exc}), retrying in {wait_s}s...", file=sys.stderr)
            time.sleep(wait_s)
    return {"elements": []}


def main() -> int:
    cams = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    npa = fetch_npa_lookup()

    candidates = []
    for c in cams:
        if c["type"] != "fixed" or c.get("dir") is not None:
            continue
        raw_dir = npa.get((round(c["lat"], 4), round(c["lng"], 4)), "")
        if "雙" in raw_dir:
            continue
        c_copy = dict(c)
        c_copy["raw_dir"] = raw_dir
        candidates.append(c_copy)

    print(f"Total non-bidirectional missing-dir fixed cameras to probe: {len(candidates)}")

    # Ensure our Zhongfeng N Rd test pair are first
    candidates.sort(key=lambda c: (0 if c["id"] in TARGET_IDS else 1, c["city"], c["id"]))

    stats = {"speed_camera_dir": 0, "oneway_road": 0, "twoway_road": 0, "no_road": 0}
    samples: list[str] = []
    target_reports: list[str] = []

    batch_size = 15
    for i in range(0, len(candidates), batch_size):
        batch = candidates[i : i + batch_size]
        print(f"Querying batch {i // batch_size + 1}/{(len(candidates) + batch_size - 1) // batch_size} ({len(batch)} cams)...")
        res = query_overpass_batch(batch)
        elems = res.get("elements", [])
        nodes = [e for e in elems if e.get("type") == "node"]
        ways = [e for e in elems if e.get("type") == "way"]

        for c in batch:
            lat, lng = c["lat"], c["lng"]
            # 1) Check OSM speed_camera node with explicit direction tag
            best_sc = None
            best_sc_d = 999.0
            for n in nodes:
                d = haversine_m(lat, lng, n["lat"], n["lon"])
                if d <= 30.0 and d < best_sc_d:
                    tags = n.get("tags") or {}
                    if tags.get("direction") is not None:
                        best_sc = (d, tags.get("direction"))
                        best_sc_d = d

            # 2) Check nearest road way
            best_way = None
            best_way_d = 999.0
            for w in ways:
                geom = w.get("geometry") or []
                for j in range(len(geom) - 1):
                    a, b = geom[j], geom[j + 1]
                    d = point_to_seg_dist(lat, lng, a["lat"], a["lon"], b["lat"], b["lon"])
                    if d < best_way_d:
                        best_way_d = d
                        brg = bearing_deg(a["lat"], a["lon"], b["lat"], b["lon"])
                        tags = w.get("tags") or {}
                        best_way = (d, brg, tags.get("oneway", "no"), tags.get("name", ""), tags.get("highway", ""))

            if best_sc is not None:
                stats["speed_camera_dir"] += 1
                line = f"[SC_TAG] {c['id']} {c['city']} {c['desc']} raw={c['raw_dir']!r} -> dir={best_sc[1]} ({best_sc[0]:.1f}m)"
            elif best_way is not None and best_way[0] <= 20.0:
                d, brg, ow, wname, hw = best_way
                if ow in ("yes", "1", "true", "-1"):
                    eff_brg = (brg + 180.0) % 360.0 if ow == "-1" else brg
                    stats["oneway_road"] += 1
                    line = f"[ONEWAY] {c['id']} {c['city']} {c['desc']} raw={c['raw_dir']!r} -> {eff_brg:.1f}° ({d:.1f}m, {hw}, {wname})"
                else:
                    stats["twoway_road"] += 1
                    line = f"[TWOWAY] {c['id']} {c['city']} {c['desc']} raw={c['raw_dir']!r} -> {brg:.1f}°/{(brg+180)%360:.1f}° ({d:.1f}m, {hw}, {wname})"
            else:
                stats["no_road"] += 1
                line = f"[NOROAD] {c['id']} {c['city']} {c['desc']} raw={c['raw_dir']!r}"

            if c["id"] in TARGET_IDS:
                target_reports.append(line)
            elif len(samples) < 25 and not line.startswith("[NOROAD]"):
                samples.append(line)

        time.sleep(1.5)

    print("\n=== OSM PROBE SUMMARY ===")
    total = len(candidates)
    resolved = stats["speed_camera_dir"] + stats["oneway_road"]
    print(f"Probed:           {total}")
    print(f"speed_camera tag: {stats['speed_camera_dir']} ({stats['speed_camera_dir']/max(total,1)*100:.1f}%)")
    print(f"oneway=yes road:  {stats['oneway_road']} ({stats['oneway_road']/max(total,1)*100:.1f}%)")
    print(f"TOTAL RESOLVED:   {resolved} ({resolved/max(total,1)*100:.1f}%)")
    print(f"twoway (needs landmark): {stats['twoway_road']}")
    print(f"no road <20m:     {stats['no_road']}")

    print("\n=== TARGET CASE (中豐北路與大圳路一段口) ===")
    for r in target_reports:
        print(" ", r)

    print("\n=== SAMPLE MATCHES ===")
    for s in samples:
        print(" ", s)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
