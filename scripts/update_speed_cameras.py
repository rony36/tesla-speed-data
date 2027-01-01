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
import hashlib
import json
import math
import sys
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_DATA = ROOT / "tw_speed_cameras.json"
OUT_MANIFEST = ROOT / "cameras_manifest.json"
OVERRIDES_FILE = ROOT / "camera_overrides.json"

# Temporary fork integration branch while upstream PRs to gde-pass/tw-speed-trap are pending.
# Switch back to:
#   https://raw.githubusercontent.com/gde-pass/tw-speed-trap/main/data/cameras.geojson
# once upstream merges our PRs.
UPSTREAM_GEOJSON_URL = (
    "https://raw.githubusercontent.com/rony36/tw-speed-trap/tesla-data/data/cameras.geojson"
)
PUBLIC_DATA_URL = (
    "https://raw.githubusercontent.com/rony36/tesla-speed-data/main/tw_speed_cameras.json"
)

VALID_TYPES = {"fixed", "section", "red_light", "tech"}
# Only skip dedicated motorcycle lanes (cars cannot enter); keep "slow" lanes
# because cars still enter them on wide boulevards (e.g., Taiwan Blvd).
EXCLUDED_LANES = {"motorcycle"}
OVERRIDE_COORD_FALLBACK_M = 25.0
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


def haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371000.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(a)))


def parse_valid_limit(raw_val) -> int | None:
    if raw_val is None:
        return None
    try:
        val = int(raw_val)
    except (TypeError, ValueError):
        return None
    return val if 1 <= val <= 200 else None


def normalize_features(geojson_data: dict) -> tuple[list[dict], Counter, int]:
    features = geojson_data.get("features")
    if not isinstance(features, list):
        raise ValueError("Upstream GeoJSON missing 'features' list")

    records: list[dict] = []
    type_counts: Counter = Counter()
    seen_ids: set[str] = set()
    skipped_by_lane = 0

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

        lane = str(props.get("lane") or "").strip().lower()
        if lane in EXCLUDED_LANES:
            skipped_by_lane += 1
            continue

        rec_id = str(props.get("id") or "").strip()
        if not rec_id:
            rec_id = f"{cam_type}_{lat:.5f}_{lng:.5f}"
        if rec_id in seen_ids:
            continue
        seen_ids.add(rec_id)

        car_limit = parse_valid_limit(props.get("car_speed_limit"))
        base_limit = parse_valid_limit(props.get("speed_limit"))
        limit = car_limit if car_limit is not None else (base_limit if base_limit is not None else 0)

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
    return records, type_counts, skipped_by_lane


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


def apply_overrides(records: list[dict], type_counts: Counter | None = None) -> tuple[list[dict], int, int]:
    if not OVERRIDES_FILE.exists():
        return records, 0, 0
    raw = json.loads(OVERRIDES_FILE.read_text(encoding="utf-8"))
    overrides = raw.get("overrides", {}) if isinstance(raw, dict) else {}

    by_id: dict[str, dict] = {rec["id"]: rec for rec in records if "id" in rec}
    excluded_ids: set[str] = set()
    applied = 0
    unmatched: list[str] = []
    ambiguous: list[str] = []
    fallback_hits: list[str] = []
    redundant: list[str] = []

    for ov_id, ov in overrides.items():
        if not isinstance(ov, dict):
            continue
        rec = by_id.get(ov_id)
        if rec is None:
            lat = ov.get("lat")
            lng = ov.get("lng")
            if isinstance(lat, (int, float)) and isinstance(lng, (int, float)):
                near = [
                    r for r in records
                    if haversine_m(lat, lng, r["lat"], r["lng"]) <= OVERRIDE_COORD_FALLBACK_M
                ]
                if len(near) == 1:
                    rec = near[0]
                    fallback_hits.append(f"{ov_id} -> {rec['id']} ({rec.get('desc', '')})")
                elif len(near) > 1:
                    ambiguous.append(f"{ov_id} ({len(near)} cameras within {int(OVERRIDE_COORD_FALLBACK_M)}m)")
                    continue
                else:
                    unmatched.append(ov_id)
                    continue
            else:
                unmatched.append(ov_id)
                continue

        if ov.get("exclude") is True:
            excluded_ids.add(rec["id"])
            applied += 1
            continue

        effective_change = False
        had_patch_field = False
        if "is_highway" in ov and isinstance(ov["is_highway"], bool):
            had_patch_field = True
            if rec.get("is_highway") != ov["is_highway"]:
                effective_change = True
            rec["is_highway"] = ov["is_highway"]
        if "limit" in ov and isinstance(ov["limit"], int):
            had_patch_field = True
            if rec.get("limit") != ov["limit"]:
                effective_change = True
            rec["limit"] = ov["limit"]
        if "dir" in ov:
            had_patch_field = True
            if ov["dir"] is None:
                if "dir" in rec:
                    effective_change = True
                rec.pop("dir", None)
            else:
                target_dir = round(float(ov["dir"]) % 360.0, 1)
                if rec.get("dir") != target_dir:
                    effective_change = True
                rec["dir"] = target_dir

        if "new_lat" in ov and "new_lng" in ov and isinstance(ov["new_lat"], (int, float)) and isinstance(ov["new_lng"], (int, float)):
            had_patch_field = True
            target_lat = round(float(ov["new_lat"]), 6)
            target_lng = round(float(ov["new_lng"]), 6)
            if rec.get("lat") != target_lat or rec.get("lng") != target_lng:
                effective_change = True
            rec["lat"] = target_lat
            rec["lng"] = target_lng

        if had_patch_field:
            if effective_change:
                applied += 1
            else:
                redundant.append(f"{ov_id} ({rec.get('desc', '')})")

    if excluded_ids:
        kept: list[dict] = []
        for rec in records:
            if rec["id"] in excluded_ids:
                if type_counts is not None:
                    type_counts[rec["type"]] -= 1
            else:
                kept.append(rec)
        records = kept

    if fallback_hits:
        print(f"WARNING: {len(fallback_hits)} override(s) matched by 25m coordinate fallback (update ID):")
        for line in fallback_hits:
            print(f"  - {line}")
    if ambiguous:
        print(f"WARNING: {len(ambiguous)} override(s) skipped due to ambiguous coordinate fallback:")
        for line in ambiguous:
            print(f"  - {line}")
    if unmatched:
        print(f"WARNING: {len(unmatched)} override(s) matched no camera:")
        for oid in unmatched:
            print(f"  - {oid}")
    if redundant:
        print(f"INFO: {len(redundant)} override(s) already match upstream and can be pruned:")
        for line in redundant:
            print(f"  - {line}")

    return records, applied, len(excluded_ids)


def main() -> int:
    parser = argparse.ArgumentParser(description="Update mirrored Taiwan speed camera dataset.")
    parser.add_argument("--force", action="store_true", help="Override drop-ratio safety guard.")
    parser.add_argument(
        "--geojson-file",
        type=Path,
        default=None,
        help="Read cameras.geojson from a local path instead of fetching UPSTREAM_GEOJSON_URL.",
    )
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
        type_counts = Counter(rec.get("type", "") for rec in records)
        records, overrides_applied, excluded_count = apply_overrides(records, type_counts)
        data_bytes = (
            json.dumps(records, ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        sha256 = hashlib.sha256(data_bytes).hexdigest()
        OUT_DATA.write_bytes(data_bytes)
        manifest = json.loads(OUT_MANIFEST.read_text(encoding="utf-8")) if OUT_MANIFEST.exists() else {}
        manifest["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        manifest["total"] = len(records)
        manifest["fixed_count"] = type_counts["fixed"]
        manifest["section_count"] = type_counts["section"]
        manifest["red_light_count"] = type_counts["red_light"]
        manifest["tech_count"] = type_counts["tech"]
        manifest["overrides_applied"] = overrides_applied
        manifest["sha256"] = sha256
        OUT_MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(
            f"OK (overrides-only): {len(records)} cameras, overrides_applied={overrides_applied}, "
            f"excluded={excluded_count}, size={len(data_bytes)} bytes"
        )
        return 0

    if args.geojson_file is not None:
        print(f"Reading local GeoJSON {args.geojson_file} ...")
        geojson_data = json.loads(args.geojson_file.read_text(encoding="utf-8"))
    else:
        print(f"Fetching {UPSTREAM_GEOJSON_URL} ...")
        raw_geojson = http_get_bytes(UPSTREAM_GEOJSON_URL, timeout=45)
        geojson_data = json.loads(raw_geojson.decode("utf-8"))

    records, type_counts, skipped_by_lane = normalize_features(geojson_data)
    records, overrides_applied, excluded_count = apply_overrides(records, type_counts)
    validate_against_previous(records, type_counts, force=args.force)

    data_bytes = (
        json.dumps(records, ensure_ascii=False, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    sha256 = hashlib.sha256(data_bytes).hexdigest()

    OUT_DATA.write_bytes(data_bytes)

    manifest = {
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source_repo": "rony36/tw-speed-trap",
        "upstream_repo": "gde-pass/tw-speed-trap",
        "source_license": "MIT",
        "total": len(records),
        "fixed_count": type_counts["fixed"],
        "section_count": type_counts["section"],
        "red_light_count": type_counts["red_light"],
        "tech_count": type_counts["tech"],
        "overrides_applied": overrides_applied,
        "excluded_by_lane": skipped_by_lane,
        "excluded_by_override": excluded_count,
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
        f"overrides={overrides_applied}, lane_skipped={skipped_by_lane}, "
        f"ov_excluded={excluded_count}, size={len(data_bytes)} bytes)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
