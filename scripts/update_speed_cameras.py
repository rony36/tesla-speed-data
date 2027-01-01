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

UPSTREAM_GEOJSON_URL = (
    "https://raw.githubusercontent.com/gde-pass/tw-speed-trap/main/data/cameras.geojson"
)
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
        f"overrides={overrides_applied}, size={len(data_bytes)} bytes)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
