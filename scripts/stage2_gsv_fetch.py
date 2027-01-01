#!/usr/bin/env python3
"""Stage 2 Google Street View Static API contact-sheet fetcher.

For each requested camera ID (or custom coordinate), uses the FREE Street View
Metadata API first and then fetches up to 4 directed 640x640 Static Street View
images along the camera's OSM road axis (`axis_deg` and `axis_deg + 180°`):
  - Top-Left     : Dir A (axis_deg), 25m upstream looking forward (pole view)
  - Top-Right    : Dir A (axis_deg), 120m/300m upstream looking forward (警 52 sign)
  - Bottom-Left  : Dir B (axis_deg+180), 25m upstream looking forward (pole view)
  - Bottom-Right : Dir B (axis_deg+180), 120m/300m upstream looking forward (警 52 sign)

Safety & Google Maps ToS hygiene:
  - Reads key from `review/local_cache/gmaps.env` (gitignored, mode 600); NEVER prints key.
  - Enforces hard monthly cap (default 9,000 Static API calls/month, under the 10,000 free cap)
    tracked in `review/local_cache/gsv_usage_YYYY-MM.json`.
  - Saves contact sheets ONLY under gitignored `review/local_cache/gsv_sheets/`.
  - Run `--cleanup` after inspection to delete temporary Street View JPEGs.
"""

from __future__ import annotations

import argparse
import io
import json
import math
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = ROOT / "review/local_cache"
ENV_FILE = CACHE_DIR / "gmaps.env"
SHEETS_DIR = CACHE_DIR / "gsv_sheets"
MONTHLY_HARD_CAP = 9000

sys.path.insert(0, str(ROOT / "scripts"))
import review_cameras as rc  # noqa: E402


def load_api_key() -> str:
    if not ENV_FILE.exists():
        raise RuntimeError(f"Missing {ENV_FILE}")
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            if k.strip() in {"GOOGLE_MAPS_API_KEY", "GOOGLE_MAP_API_KEY"} and v.strip():
                return v.strip()
    raise RuntimeError(f"No GOOGLE_MAPS_API_KEY found in {ENV_FILE}")


def usage_file() -> Path:
    ym = datetime.now(timezone.utc).strftime("%Y-%m")
    return CACHE_DIR / f"gsv_usage_{ym}.json"


def load_usage() -> dict:
    p = usage_file()
    if not p.exists():
        return {"metadata_calls": 0, "static_calls": 0}
    return json.loads(p.read_text(encoding="utf-8"))


def save_usage(u: dict) -> None:
    p = usage_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(u, indent=2), encoding="utf-8")


def offset_latlng(lat: float, lng: float, bearing_deg: float, dist_m: float) -> tuple[float, float]:
    rad = math.radians(bearing_deg)
    dlat = (dist_m * math.cos(rad)) / 110540.0
    dlng = (dist_m * math.sin(rad)) / (111320.0 * math.cos(math.radians(lat)))
    return lat + dlat, lng + dlng


def fetch_metadata(key: str, lat: float, lng: float, radius: int, usage: dict) -> dict:
    params = urllib.parse.urlencode(
        {
            "location": f"{lat:.6f},{lng:.6f}",
            "radius": str(radius),
            "source": "outdoor",
            "key": key,
        }
    )
    url = f"https://maps.googleapis.com/maps/api/streetview/metadata?{params}"
    for attempt in range(2):
        usage["metadata_calls"] += 1
        with urllib.request.urlopen(url, timeout=15) as resp:
            meta = json.loads(resp.read().decode("utf-8"))
        if meta.get("status") != "REQUEST_DENIED" or attempt == 1:
            return meta
        time.sleep(0.5)
    return meta


def fetch_static_image(
    key: str, pano_id: str, heading: float, fov: int, pitch: int, usage: dict
) -> Image.Image:
    if usage["static_calls"] >= MONTHLY_HARD_CAP:
        raise RuntimeError(
            f"Monthly hard cap ({MONTHLY_HARD_CAP}) reached! Refusing further Static API calls."
        )
    params = urllib.parse.urlencode(
        {
            "size": "640x640",
            "pano": pano_id,
            "heading": f"{heading:.1f}",
            "fov": str(fov),
            "pitch": str(pitch),
            "return_error_code": "true",
            "key": key,
        }
    )
    url = f"https://maps.googleapis.com/maps/api/streetview?{params}"
    usage["static_calls"] += 1
    time.sleep(0.15)
    with urllib.request.urlopen(url, timeout=20) as resp:
        data = resp.read()
    return Image.open(io.BytesIO(data)).convert("RGB")


def make_placeholder(label: str, msg: str) -> Image.Image:
    im = Image.new("RGB", (640, 640), (35, 35, 40))
    d = ImageDraw.Draw(im)
    d.text((24, 280), label, fill=(255, 220, 100))
    d.text((24, 320), msg, fill=(220, 220, 220))
    return im


def add_banner(im: Image.Image, text: str) -> Image.Image:
    out = Image.new("RGB", (640, 668), (20, 20, 25))
    out.paste(im, (0, 28))
    d = ImageDraw.Draw(out)
    d.text((10, 7), text, fill=(255, 240, 130))
    return out


def fetch_sheet_for_target(
    key: str,
    label: str,
    lat: float,
    lng: float,
    axis_deg: float,
    limit_kmh: int,
    usage: dict,
    out_path: Path,
) -> dict:
    # Taiwan-calibrated ±35m forward+backward corridor sweep (-80m..+80m):
    # - Stands at -35m upstream of Approach A (dir_a) and shoots BOTH:
    #     1) forward (dir_a) -> catches poles right at the junction (0..+25m)
    #     2) backward (dir_b) -> catches rear-shooting poles 45..80m upstream
    #        facing directly toward us with lane arrows + zero sun-glare blind spot
    # - Mirrors identically at +35m (Approach B / dir_b).
    # Keeps all 4 shots close to the coordinate so viaduct cameras stay on-deck.
    dir_a = axis_deg % 360.0
    dir_b = (dir_a + 180.0) % 360.0
    stand_m = 30.0 if limit_kmh >= 80 else 35.0
    meta_radius = 45 if limit_kmh >= 80 else 35

    # (tag, offset_bearing_from_cam, stand_dist_m, look_heading, fov, pitch)
    specs = [
        ("A_fwd_to_junc", dir_b, stand_m, dir_a, 85, 5),
        ("A_back_to_pole", dir_b, stand_m, dir_b, 85, 5),
        ("B_fwd_to_junc", dir_a, stand_m, dir_b, 85, 5),
        ("B_back_to_pole", dir_a, stand_m, dir_a, 85, 5),
    ]

    # Reuse the same pano for forward & backward shots at the same stand point!
    pano_cache: dict[tuple[float, float], dict] = {}
    panels: list[Image.Image] = []
    panel_meta: list[dict] = []
    for tag, off_brg, dist_m, hdg, fov, pitch in specs:
        cache_key = (round(off_brg, 1), dist_m)
        if cache_key not in pano_cache:
            qlat, qlng = offset_latlng(lat, lng, off_brg, dist_m)
            pano_cache[cache_key] = fetch_metadata(key, qlat, qlng, meta_radius, usage)
        meta = pano_cache[cache_key]
        if meta.get("status") != "OK":
            banner = f"{tag} | hdg={hdg:.0f} | {meta.get('status')}"
            panels.append(add_banner(make_placeholder(banner, "No outdoor Street View"), banner))
            panel_meta.append({"tag": tag, "heading": round(hdg, 1), "status": meta.get("status")})
            continue
        pano_id = meta["pano_id"]
        pano_date = meta.get("date", "?")
        plat = meta["location"]["lat"]
        plng = meta["location"]["lng"]
        dist_from_cam = rc.haversine_m(lat, lng, plat, plng)
        try:
            img = fetch_static_image(key, pano_id, hdg, fov, pitch, usage)
        except urllib.error.HTTPError as exc:
            banner = f"{tag} | hdg={hdg:.0f} | HTTP {exc.code}"
            panels.append(add_banner(make_placeholder(banner, f"HTTP {exc.code}"), banner))
            panel_meta.append({"tag": tag, "heading": round(hdg, 1), "status": f"HTTP_{exc.code}"})
            continue
        banner = f"{tag} | hdg={hdg:.0f} (at {dist_from_cam:.0f}m) | {pano_date}"
        panels.append(add_banner(img, banner))
        panel_meta.append(
            {
                "tag": tag,
                "heading": round(hdg, 1),
                "actual_dist_m": round(dist_from_cam, 1),
                "date": pano_date,
                "pano_lat": round(plat, 6),
                "pano_lng": round(plng, 6),
                "status": "OK",
            }
        )

    sheet = Image.new("RGB", (1280, 1368), (15, 15, 18))
    d = ImageDraw.Draw(sheet)
    d.text((12, 8), f"{label} | ({lat:.5f},{lng:.5f}) | axis={dir_a:.0f}/{dir_b:.0f} | L={limit_kmh}", fill=(255, 255, 255))
    sheet.paste(panels[0], (0, 32))
    sheet.paste(panels[1], (640, 32))
    sheet.paste(panels[2], (0, 700))
    sheet.paste(panels[3], (640, 700))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, quality=88)
    return {"label": label, "out": str(out_path), "panels": panel_meta}


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch Stage 2 Street View 2x2 contact sheets")
    parser.add_argument("--ids", default="", help="Comma-separated camera IDs from ledger")
    parser.add_argument(
        "--point",
        action="append",
        default=[],
        help="Custom point: label,lat,lng,axis_deg,limit",
    )
    parser.add_argument("--cleanup", action="store_true", help="Delete cached Street View sheets")
    args = parser.parse_args()

    if args.cleanup:
        if SHEETS_DIR.exists():
            shutil.rmtree(SHEETS_DIR)
            print(f"Deleted {SHEETS_DIR}")
        return 0

    key = load_api_key()
    usage = load_usage()
    ledger = rc.load_ledger()
    results = []

    if args.ids:
        for cid in [x.strip() for x in args.ids.split(",") if x.strip()]:
            rec = ledger.get(cid)
            if not rec:
                print(f"WARN: {cid} not in ledger", file=sys.stderr)
                continue
            s = rec["snapshot"]
            osm_chk = (rec.get("checks") or {}).get("osm") or {}
            # Prefer OSM road axis; fallback to camera dir; else 0
            axis = osm_chk.get("axis_deg")
            if axis is None:
                axis = s["dir"] if s.get("dir") is not None else 0.0
            # If camera has a dir, align dir_a to camera's stated dir so A_pole/A_sign is stated direction!
            if s.get("dir") is not None:
                a1 = axis % 360.0
                a2 = (a1 + 180.0) % 360.0
                d1 = min(abs(a1 - s["dir"]) % 360, 360 - (abs(a1 - s["dir"]) % 360))
                d2 = min(abs(a2 - s["dir"]) % 360, 360 - (abs(a2 - s["dir"]) % 360))
                axis = a1 if d1 <= d2 else a2
            out_path = SHEETS_DIR / f"{cid}.jpg"
            info = fetch_sheet_for_target(
                key=key,
                label=f"{cid} dir={s.get('dir')}",
                lat=s["lat"],
                lng=s["lng"],
                axis_deg=float(axis),
                limit_kmh=int(s.get("limit") or 50),
                usage=usage,
                out_path=out_path,
            )
            results.append(info)
            save_usage(usage)

    for pt in args.point:
        label, lat_s, lng_s, axis_s, lim_s = pt.split(",")
        safe_name = "".join(ch if ch.isalnum() or ch in "_-" else "_" for ch in label)
        out_path = SHEETS_DIR / f"{safe_name}.jpg"
        info = fetch_sheet_for_target(
            key=key,
            label=label,
            lat=float(lat_s),
            lng=float(lng_s),
            axis_deg=float(axis_s),
            limit_kmh=int(lim_s),
            usage=usage,
            out_path=out_path,
        )
        results.append(info)
        save_usage(usage)

    print(json.dumps({"usage": usage, "fetched": results}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
