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
import sys
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_DATA = ROOT / "tw_speed_cameras.json"
OUT_MANIFEST = ROOT / "cameras_manifest.json"

UPSTREAM_GEOJSON_URL = (
    "https://raw.githubusercontent.com/gde-pass/tw-speed-trap/main/data/cameras.geojson"
)
NPA_7320_CSV_URL = (
    "https://opdadm.moi.gov.tw/api/v1/no-auth/resource/api/dataset/"
    "EA5E6FCD-B82D-43B7-A5CF-E9893253187E/resource/"
    "9FC3D995-8F1D-4BC8-B1F1-3BAA7848C699/download"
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


def main() -> int:
    parser = argparse.ArgumentParser(description="Update mirrored Taiwan speed camera dataset.")
    parser.add_argument("--force", action="store_true", help="Override drop-ratio safety guard.")
    parser.add_argument("--skip-npa", action="store_true", help="Skip NPA 7320 reference count check.")
    args = parser.parse_args()

    print(f"Fetching {UPSTREAM_GEOJSON_URL} ...")
    raw_geojson = http_get_bytes(UPSTREAM_GEOJSON_URL, timeout=45)
    geojson_data = json.loads(raw_geojson.decode("utf-8"))

    records, type_counts = normalize_features(geojson_data)
    validate_against_previous(records, type_counts, force=args.force)

    npa_count, npa_dirs = (None, {}) if args.skip_npa else fetch_npa_7320_directions()
    dir_backfilled_npa = 0
    if npa_dirs:
        for rec in records:
            if rec.get("type") != "fixed" or rec.get("dir") is not None:
                continue
            raw_dir = npa_dirs.get((round(rec["lat"], 4), round(rec["lng"], 4)), "")
            parsed = parse_taiwan_direction(raw_dir)
            if parsed is not None:
                rec["dir"] = parsed
                dir_backfilled_npa += 1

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
        f"npa_7320={npa_count}, dir_backfilled_npa={dir_backfilled_npa}, size={len(data_bytes)} bytes)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
