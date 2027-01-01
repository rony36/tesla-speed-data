#!/usr/bin/env python3
"""Mirror, validate, and slim down Taiwan speed camera dataset from gde-pass/tw-speed-trap.

Outputs:
  - tw_speed_cameras.json (compact array with `type` preserved for app-side filtering)
  - cameras_manifest.json (metadata, counts by type, optional NPA 7320 reference count, sha256)

Source license: MIT (gde-pass/tw-speed-trap), underlying data from Taiwan data.gov.tw / opendata.e-land.gov.tw
(政府資料開放授權條款第1版).
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_DATA = ROOT / "tw_speed_cameras.json"
OUT_MANIFEST = ROOT / "cameras_manifest.json"
OVERRIDES_FILE = ROOT / "camera_overrides.json"

UPSTREAM_GEOJSON_URL = (
    "https://raw.githubusercontent.com/gde-pass/tw-speed-trap/main/data/cameras.geojson"
)
NPA_7320_CSV_URL = (
    "https://opdadm.moi.gov.tw/api/v1/no-auth/resource/api/dataset/"
    "EA5E6FCD-B82D-43B7-A5CF-E9893253187E/resource/"
    "9FC3D995-8F1D-4BC8-B1F1-3BAA7848C699/download"
)
OVERPASS_URL = "https://overpass-api.de/api/interpreter"
PUBLIC_DATA_URL = (
    "https://raw.githubusercontent.com/rony36/tesla-speed-data/main/tw_speed_cameras.json"
)

VALID_TYPES = {"fixed", "section", "red_light", "tech"}
MIN_TOTAL = 2000
MIN_SPEED_ENFORCEMENT = 1500  # fixed + section
MAX_DROP_RATIO = 0.20


def http_get_bytes(url: str, timeout: int = 30) -> bytes:
    req = urllib.request.Request(
        url, headers={"User-Agent": "tesla-speed-data-updater/1.0"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if resp.status != 200:
            raise RuntimeError(f"HTTP {resp.status} for {url}")
        return resp.read()


def parse_taiwan_direction(raw: str) -> float | None:
    """Parse explicit one-way compass direction strings from Taiwan NPA 7320 CSV."""
    d = (raw or "").strip()
    if not d or "雙向" in d or "雙" in d:
        return None
    if any(k in d for k in ("西南向東北", "西南往東北", "東北向")):
        return 45.0
    if any(k in d for k in ("東北向西南", "東北往西南", "西南向")):
        return 225.0
    if any(k in d for k in ("西北向東南", "西北往東南", "東南向")):
        return 135.0
    if any(k in d for k in ("東南向西北", "東南往西北", "西北向")):
        return 315.0
    if any(k in d for k in ("北向南", "北往南", "往南", "南下")) or d == "南向":
        return 180.0
    if any(k in d for k in ("南向北", "南往北", "往北", "北上")) or d == "北向":
        return 0.0
    if any(k in d for k in ("西向東", "西往東", "往東")) or d == "東向":
        return 90.0
    if any(k in d for k in ("東向西", "東往西", "往西")) or d == "西向":
        return 270.0
    return None


def fetch_npa_7320_directions() -> tuple[int | None, dict[tuple[float, float], str]]:
    """Best-effort reference count and direct-text lookup from Taiwan NPA dataset 7320."""
    try:
        raw = http_get_bytes(NPA_7320_CSV_URL, timeout=25)
        text = raw.decode("utf-8-sig", errors="replace")
        reader = csv.reader(io.StringIO(text))
        count = 0
        lookup: dict[tuple[float, float], str] = {}
        for row in reader:
            if len(row) < 9:
                continue
            try:
                lng = float(row[5].strip())
                lat = float(row[6].strip())
            except ValueError:
                continue
            if 20.0 <= lat <= 27.0 and 117.0 <= lng <= 123.5:
                count += 1
                lookup[(round(lat, 4), round(lng, 4))] = row[7].strip()
        return count, lookup
    except (urllib.error.URLError, TimeoutError, OSError, RuntimeError) as exc:
        print(f"WARN: NPA 7320 fetch skipped: {exc}", file=sys.stderr)
        return None, {}


_COMPASS_MAP = {
    "N": 0.0,
    "NORTH": 0.0,
    "NE": 45.0,
    "E": 90.0,
    "EAST": 90.0,
    "SE": 135.0,
    "S": 180.0,
    "SOUTH": 180.0,
    "SW": 225.0,
    "W": 270.0,
    "WEST": 270.0,
    "NW": 315.0,
}


def parse_osm_direction_tag(raw: str | None) -> float | None:
    if raw is None:
        return None
    s = str(raw).strip().upper()
    if not s or ";" in s:
        return None
    if s in _COMPASS_MAP:
        return _COMPASS_MAP[s]
    try:
        val = float(s) % 360.0
        return round(val, 1)
    except ValueError:
        return None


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
                headers={"User-Agent": "tesla-speed-data-updater/1.0"},
            )
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            wait_s = 5 * (attempt + 1)
            print(f"WARN: Overpass attempt {attempt + 1} failed ({exc}), retrying in {wait_s}s...", file=sys.stderr)
            time.sleep(wait_s)
    return {"elements": []}


def backfill_osm_directions(candidates: list[dict]) -> tuple[int, int]:
    """Resolve bearings for non-bidirectional cameras still missing `dir` via OSM Overpass."""
    if not candidates:
        return 0, 0
    sc_tag_count = 0
    oneway_count = 0
    batch_size = 15
    total_batches = (len(candidates) + batch_size - 1) // batch_size

    for i in range(0, len(candidates), batch_size):
        batch = candidates[i : i + batch_size]
        print(f"OSM batch {i // batch_size + 1}/{total_batches} ({len(batch)} cams)...")
        res = query_overpass_batch(batch)
        elems = res.get("elements", [])
        nodes = [e for e in elems if e.get("type") == "node"]
        ways = [e for e in elems if e.get("type") == "way"]

        for rec in batch:
            lat, lng = rec["lat"], rec["lng"]
            best_sc_dir: float | None = None
            best_sc_d = 999.0
            for n in nodes:
                d = haversine_m(lat, lng, n["lat"], n["lon"])
                if d <= 30.0 and d < best_sc_d:
                    parsed = parse_osm_direction_tag((n.get("tags") or {}).get("direction"))
                    if parsed is not None:
                        best_sc_dir = parsed
                        best_sc_d = d

            if best_sc_dir is not None:
                rec["dir"] = best_sc_dir
                sc_tag_count += 1
                continue

            best_way = None
            best_way_d = 999.0
            for w in ways:
                geom = w.get("geometry") or []
                ow = (w.get("tags") or {}).get("oneway", "no")
                for j in range(len(geom) - 1):
                    a, b = geom[j], geom[j + 1]
                    d = point_to_seg_dist(lat, lng, a["lat"], a["lon"], b["lat"], b["lon"])
                    if d < best_way_d:
                        best_way_d = d
                        brg = bearing_deg(a["lat"], a["lon"], b["lat"], b["lon"])
                        best_way = (d, brg, ow)

            if best_way is not None and best_way[0] <= 20.0:
                _, brg, ow = best_way
                if ow in ("yes", "1", "true", "-1"):
                    eff_brg = (brg + 180.0) % 360.0 if ow == "-1" else brg
                    rec["dir"] = round(eff_brg, 1)
                    oneway_count += 1

        if i + batch_size < len(candidates):
            time.sleep(1.5)

    return sc_tag_count, oneway_count


def normalize_features(geojson_data: dict) -> tuple[list[dict], Counter]:
    features = geojson_data.get("features")
    if not isinstance(features, list):
        raise ValueError("Upstream GeoJSON missing 'features' list")

    records: list[dict] = []
    type_counts: Counter = Counter()
    seen_ids: set[str] = set()

    for feat in features:
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates")
        if not isinstance(coords, list) or len(coords) < 2:
            continue
        try:
            lng = float(coords[0])
            lat = float(coords[1])
        except (TypeError, ValueError):
            continue
        if not (20.0 <= lat <= 27.0 and 117.0 <= lng <= 123.5):
            continue

        props = feat.get("properties") or {}
        cam_type = str(props.get("type") or "").strip().lower()
        if cam_type not in VALID_TYPES:
            continue

        rec_id = str(props.get("id") or "").strip()
        if not rec_id:
            rec_id = f"{cam_type}_{lat:.5f}_{lng:.5f}"
        if rec_id in seen_ids:
            continue
        seen_ids.add(rec_id)

        raw_limit = props.get("speed_limit")
        try:
            limit = int(raw_limit) if raw_limit is not None else 0
        except (TypeError, ValueError):
            limit = 0
        if limit < 0 or limit > 200:
            limit = 0

        raw_bearing = props.get("bearing")
        bearing: float | None = None
        if raw_bearing is not None:
            try:
                b = float(raw_bearing) % 360.0
                bearing = round(b, 1)
            except (TypeError, ValueError):
                bearing = None

        rec: dict = {
            "id": rec_id,
            "city": str(props.get("city") or "").strip(),
            "desc": str(props.get("description") or "").strip(),
            "lat": round(lat, 6),
            "lng": round(lng, 6),
            "type": cam_type,
            "limit": limit,
            "src": str(props.get("source") or "").strip(),
        }
        if bearing is not None:
            rec["dir"] = bearing
        sec_id = props.get("section_id")
        if sec_id:
            rec["sec_id"] = str(sec_id).strip()
        sec_role = props.get("section_role")
        if sec_role:
            rec["sec_role"] = str(sec_role).strip()

        records.append(rec)
        type_counts[cam_type] += 1

    records.sort(key=lambda r: (r["city"], r["type"], r["id"]))
    return records, type_counts


def validate_against_previous(new_records: list[dict], type_counts: Counter, force: bool) -> None:
    total = len(new_records)
    speed_count = type_counts["fixed"] + type_counts["section"]

    if total < MIN_TOTAL:
        raise RuntimeError(f"Aborted: total records {total} < {MIN_TOTAL}")
    if speed_count < MIN_SPEED_ENFORCEMENT:
        raise RuntimeError(
            f"Aborted: fixed+section count {speed_count} < {MIN_SPEED_ENFORCEMENT}"
        )

    if OUT_DATA.exists() and not force:
        try:
            old_records = json.loads(OUT_DATA.read_text(encoding="utf-8"))
            old_speed = sum(
                1 for r in old_records if r.get("type") in ("fixed", "section")
            )
            if old_speed > 0 and speed_count < old_speed * (1.0 - MAX_DROP_RATIO):
                raise RuntimeError(
                    f"Aborted: fixed+section dropped from {old_speed} to {speed_count} "
                    f"(>{int(MAX_DROP_RATIO * 100)}%). Re-run with --force to override."
                )
        except json.JSONDecodeError:
            pass


def apply_overrides(records: list[dict]) -> int:
    if not OVERRIDES_FILE.exists():
        return 0
    raw = json.loads(OVERRIDES_FILE.read_text(encoding="utf-8"))
    overrides = raw.get("overrides", {}) if isinstance(raw, dict) else {}
    applied = 0
    for rec in records:
        ov = overrides.get(rec.get("id"))
        if not isinstance(ov, dict):
            continue
        changed = False
        if "is_highway" in ov and isinstance(ov["is_highway"], bool):
            rec["is_highway"] = ov["is_highway"]
            changed = True
        if "limit" in ov and isinstance(ov["limit"], int):
            rec["limit"] = ov["limit"]
            changed = True
        if "dir" in ov:
            if ov["dir"] is None:
                rec.pop("dir", None)
            else:
                rec["dir"] = round(float(ov["dir"]) % 360.0, 1)
            changed = True
        if changed:
            applied += 1
    return applied


def main() -> int:
    parser = argparse.ArgumentParser(description="Update mirrored Taiwan speed camera dataset.")
    parser.add_argument("--force", action="store_true", help="Override drop-ratio safety guard.")
    parser.add_argument("--skip-npa", action="store_true", help="Skip NPA 7320 reference count check.")
    parser.add_argument("--skip-osm", action="store_true", help="Skip OSM Overpass direction backfill.")
    parser.add_argument(
        "--apply-overrides-only",
        action="store_true",
        help="Re-apply camera_overrides.json to existing tw_speed_cameras.json without fetching upstream.",
    )
    args = parser.parse_args()

    if args.apply_overrides_only:
        records = json.loads(OUT_DATA.read_text(encoding="utf-8"))
        # Strip any prior override-only is_highway keys before re-applying cleanly
        for rec in records:
            rec.pop("is_highway", None)
        overrides_applied = apply_overrides(records)
        data_bytes = (
            json.dumps(records, ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        sha256 = hashlib.sha256(data_bytes).hexdigest()
        OUT_DATA.write_bytes(data_bytes)
        manifest = json.loads(OUT_MANIFEST.read_text(encoding="utf-8")) if OUT_MANIFEST.exists() else {}
        manifest["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        manifest["overrides_applied"] = overrides_applied
        manifest["sha256"] = sha256
        OUT_MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"OK (overrides-only): {len(records)} cameras, overrides_applied={overrides_applied}, size={len(data_bytes)} bytes")
        return 0

    print(f"Fetching {UPSTREAM_GEOJSON_URL} ...")
    raw_geojson = http_get_bytes(UPSTREAM_GEOJSON_URL, timeout=45)
    geojson_data = json.loads(raw_geojson.decode("utf-8"))

    records, type_counts = normalize_features(geojson_data)
    validate_against_previous(records, type_counts, force=args.force)

    npa_count, npa_dirs = (None, {}) if args.skip_npa else fetch_npa_7320_directions()
    dir_backfilled_npa = 0
    osm_candidates: list[dict] = []
    for rec in records:
        if rec.get("type") != "fixed" or rec.get("dir") is not None:
            continue
        raw_dir = npa_dirs.get((round(rec["lat"], 4), round(rec["lng"], 4)), "")
        parsed = parse_taiwan_direction(raw_dir) if npa_dirs else None
        if parsed is not None:
            rec["dir"] = parsed
            dir_backfilled_npa += 1
        elif "雙" not in raw_dir and "雙向" not in rec.get("desc", "") and "或" not in rec.get("desc", ""):
            osm_candidates.append(rec)

    dir_backfilled_osm_sc_tag = 0
    dir_backfilled_osm_oneway = 0
    if not args.skip_osm and osm_candidates:
        print(f"Stage 2 OSM backfill for {len(osm_candidates)} non-bidirectional fixed cameras...")
        dir_backfilled_osm_sc_tag, dir_backfilled_osm_oneway = backfill_osm_directions(osm_candidates)

    overrides_applied = apply_overrides(records)

    data_bytes = (
        json.dumps(records, ensure_ascii=False, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    sha256 = hashlib.sha256(data_bytes).hexdigest()

    OUT_DATA.write_bytes(data_bytes)

    manifest = {
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source_repo": "gde-pass/tw-speed-trap",
        "source_license": "MIT",
        "total": len(records),
        "fixed_count": type_counts["fixed"],
        "section_count": type_counts["section"],
        "red_light_count": type_counts["red_light"],
        "tech_count": type_counts["tech"],
        "npa_7320_count": npa_count,
        "dir_backfilled_npa": dir_backfilled_npa,
        "dir_backfilled_osm_sc_tag": dir_backfilled_osm_sc_tag,
        "dir_backfilled_osm_oneway": dir_backfilled_osm_oneway,
        "overrides_applied": overrides_applied,
        "sha256": sha256,
        "data_url": PUBLIC_DATA_URL,
    }
    OUT_MANIFEST.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    print(
        f"OK: {len(records)} cameras "
        f"(fixed={type_counts['fixed']}, section={type_counts['section']}, "
        f"red_light={type_counts['red_light']}, tech={type_counts['tech']}, "
        f"npa_7320={npa_count}, dir_npa={dir_backfilled_npa}, "
        f"dir_osm_sc={dir_backfilled_osm_sc_tag}, dir_osm_oneway={dir_backfilled_osm_oneway}, "
        f"overrides={overrides_applied}, size={len(data_bytes)} bytes)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
