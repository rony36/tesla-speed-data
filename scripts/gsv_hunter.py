#!/usr/bin/env python3
"""Interactive, parallel-safe Google Street View pole-hunting CLI for subagents (v1.1).

Subcommands:
  - `osm-lookup` : Fast C++-filtered offline lookup in local Geofabrik Taiwan PBF for
                   MOI house-number nodes (`addr:housenumber`), existing OSM
                   `highway=speed_camera` nodes, and main-road/lane junctions.
  - `probe`      : FREE Metadata API corridor scan (flags Google official `[G]` vs
                   contributor `[CAoS]` panos with GPS-drift risk, newest dates, and
                   main-lane vs slow-lane lateral offsets).
  - `sweep`      : Fetches 2x2 contact sheet across offsets (handles negative offsets
                   like `--offsets -90,-30,30,90` seamlessly).
  - `chase`      : Given a warning sign (`警 52`) location & facing heading, chases
                   downstream +60/+120/+180/+240m in the enforced direction.
  - `zoom`       : Dual-angle `fov=30..35` front + back close-up around a candidate pole
                   to enforce the Anti-Flip 3-Step Geometry Gate.
  - `cleanup`    : Deletes temporary JPEGs for a camera ID (or `--all`) for ToS hygiene.

Concurrency & ToS safety:
  - Uses `fcntl.flock` on `review/local_cache/.gsv_usage.lock` so parallel subagents
    never corrupt `gsv_usage_YYYY-MM.json` or exceed the 9,000/mo hard cap.
  - Writes sheets ONLY under gitignored `review/local_cache/gsv_hunt/<cid>/`.
  - Never prints or logs API keys.
"""

from __future__ import annotations

import argparse
import fcntl
import io
import json
import math
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = ROOT / "review/local_cache"
ENV_FILE = CACHE_DIR / "gmaps.env"
HUNT_DIR = CACHE_DIR / "gsv_hunt"
LOCK_FILE = CACHE_DIR / ".gsv_usage.lock"
PBF_FILE = CACHE_DIR / "taiwan-latest.osm.pbf"
MONTHLY_HARD_CAP = 9000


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


def bump_usage(meta_delta: int = 0, static_delta: int = 0) -> dict:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOCK_FILE, "a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        p = usage_file()
        if p.exists():
            u = json.loads(p.read_text(encoding="utf-8"))
        else:
            u = {"metadata_calls": 0, "static_calls": 0}
        if u["static_calls"] + static_delta > MONTHLY_HARD_CAP:
            raise RuntimeError(
                f"Monthly hard cap ({MONTHLY_HARD_CAP}) reached ({u['static_calls']})."
            )
        u["metadata_calls"] += meta_delta
        u["static_calls"] += static_delta
        p.write_text(json.dumps(u, indent=2), encoding="utf-8")
        fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
        return u


def offset_latlng(lat: float, lng: float, bearing_deg: float, dist_m: float) -> tuple[float, float]:
    rad = math.radians(bearing_deg)
    dlat = (dist_m * math.cos(rad)) / 110540.0
    dlng = (dist_m * math.sin(rad)) / (111320.0 * math.cos(math.radians(lat)))
    return lat + dlat, lng + dlng


def haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(a)))


def pano_source_tag(pano_id: str) -> str:
    return "CAoS" if pano_id.startswith("CAoS") or len(pano_id) > 26 else "G"


def fetch_metadata(key: str, lat: float, lng: float, radius: int) -> dict:
    params = urllib.parse.urlencode(
        {
            "location": f"{lat:.6f},{lng:.6f}",
            "radius": str(radius),
            "source": "outdoor",
            "key": key,
        }
    )
    url = f"https://maps.googleapis.com/maps/api/streetview/metadata?{params}"
    meta = {}
    for attempt in range(2):
        bump_usage(meta_delta=1)
        with urllib.request.urlopen(url, timeout=15) as resp:
            meta = json.loads(resp.read().decode("utf-8"))
        if meta.get("status") != "REQUEST_DENIED" or attempt == 1:
            return meta
        time.sleep(0.5)
    return meta


def fetch_static(key: str, pano_id: str, heading: float, fov: int, pitch: int) -> Image.Image:
    bump_usage(static_delta=1)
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
    time.sleep(0.12)
    with urllib.request.urlopen(url, timeout=20) as resp:
        raw = resp.read()
    return Image.open(io.BytesIO(raw)).convert("RGB")


def render_tile(
    key: str,
    tag: str,
    lat: float,
    lng: float,
    hdg: float,
    fov: int,
    pitch: int,
    radius: int = 25,
    pano_override: dict | None = None,
) -> tuple[Image.Image, dict]:
    meta = pano_override or fetch_metadata(key, lat, lng, radius)
    if meta.get("status") != "OK":
        im = Image.new("RGB", (640, 640), (40, 40, 40))
        ImageDraw.Draw(im).text((20, 300), f"{tag}: {meta.get('status')}", fill=(255, 120, 120))
        return im, {"tag": tag, "status": meta.get("status")}
    pid = meta["pano_id"]
    src_tag = pano_source_tag(pid)
    plat = meta["location"]["lat"]
    plng = meta["location"]["lng"]
    dt = meta.get("date", "?")
    im = fetch_static(key, pid, hdg, fov, pitch)
    d = ImageDraw.Draw(im)
    d.rectangle([(0, 0), (640, 26)], fill=(0, 0, 0))
    banner_color = (255, 180, 100) if src_tag == "CAoS" else (255, 255, 100)
    d.text(
        (8, 6),
        f"{tag} | [{src_tag}] hdg={hdg:.0f} fov={fov} | {dt} | {plat:.6f},{plng:.6f}",
        fill=banner_color,
    )
    return im, {
        "tag": tag,
        "status": "OK",
        "src": src_tag,
        "date": dt,
        "pano_id": pid,
        "lat": round(plat, 6),
        "lng": round(plng, 6),
        "hdg": round(hdg, 1),
        "fov": fov,
    }


def save_grid(tiles: list[Image.Image], out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if len(tiles) <= 2:
        grid = Image.new("RGB", (640 * len(tiles), 640))
        for i, im in enumerate(tiles):
            grid.paste(im, (640 * i, 0))
    else:
        rows = math.ceil(len(tiles) / 2)
        grid = Image.new("RGB", (1280, 640 * rows), (25, 25, 25))
        for i, im in enumerate(tiles):
            grid.paste(im, ((i % 2) * 640, (i // 2) * 640))
    grid.save(out_path, quality=91)


def cmd_osm_lookup(args: argparse.Namespace) -> None:
    """Fast C++-filtered lookup for MOI house numbers & OSM speed_camera nodes."""
    code = f"""
import json, math, osmium
pbf = {str(PBF_FILE)!r}
clat, clng = {args.lat}, {args.lng}
rad_m = {args.radius_m}
street = {args.street!r}
houseno = {args.houseno!r}

def dist_m(lat1, lng1, lat2, lng2):
    R = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2-lat1), math.radians(lng2-lng1)
    a = math.sin(dp/2)**2 + math.cos(p1)*math.cos(p2)*math.sin(dl/2)**2
    return 2*R*math.asin(min(1.0, math.sqrt(a)))

dlat = (rad_m / 110540.0) * 1.2
dlng = (rad_m / (111320.0 * math.cos(math.radians(clat)))) * 1.2

cams = []
addrs = []
# 1. Fast C++ TagFilter for highway=speed_camera
for obj in osmium.FileProcessor(pbf).with_filter(osmium.filter.EntityFilter(osmium.osm.NODE)).with_filter(osmium.filter.TagFilter(("highway", "speed_camera"))):
    if not obj.location.valid():
        continue
    la, lo = obj.location.lat, obj.location.lon
    if abs(la - clat) <= dlat and abs(lo - clng) <= dlng:
        d = dist_m(clat, clng, la, lo)
        if d <= rad_m:
            cams.append({{"node_id": obj.id, "lat": round(la,6), "lng": round(lo,6), "dist_m": round(d,1), "tags": dict(obj.tags)}})

# 2. Fast C++ KeyFilter for addr:housenumber (with main-road vs lane separation + same-parity bracketing!)
bracket = []
if houseno or street:
    import re
    def parse_num(s):
        m = re.match(r"^(\\d+)", str(s or "").strip())
        return int(m.group(1)) if m else None
    target_num = parse_num(houseno)
    want_lane = any(k in street for k in ("巷", "弄"))
    main_on_street = []
    lane_on_street = []
    lane_addrs = []
    for obj in osmium.FileProcessor(pbf).with_filter(osmium.filter.EntityFilter(osmium.osm.NODE)).with_filter(osmium.filter.KeyFilter("addr:housenumber")):
        if not obj.location.valid():
            continue
        la, lo = obj.location.lat, obj.location.lon
        if abs(la - clat) > dlat or abs(lo - clng) > dlng:
            continue
        st = obj.tags.get("addr:street") or ""
        hn = obj.tags.get("addr:housenumber") or ""
        full = obj.tags.get("addr:full") or ""
        if street and (street not in st and street not in full):
            continue
        d = dist_m(clat, clng, la, lo)
        if d > rad_m:
            continue
        rec = {{"node_id": obj.id, "lat": round(la,6), "lng": round(lo,6), "dist_m": round(d,1), "street": st, "housenumber": hn, "name": obj.tags.get("name",""), "full": full}}
        is_sub_lane = (not want_lane) and any(k in st for k in ("巷", "弄"))
        num = parse_num(hn)
        if is_sub_lane:
            lane_on_street.append((num, rec))
        else:
            main_on_street.append((num, rec))
        if not houseno or (houseno == hn or f"{{houseno}}號" in hn or houseno in full):
            if is_sub_lane:
                lane_addrs.append(rec)
            else:
                addrs.append(rec)
    pool = main_on_street if main_on_street else lane_on_street
    if not addrs and target_num is not None and pool:
        lows = [x for x in pool if x[0] is not None and x[0] < target_num and x[0] % 2 == target_num % 2]
        highs = [x for x in pool if x[0] is not None and x[0] > target_num and x[0] % 2 == target_num % 2]
        if not lows:
            lows = [x for x in pool if x[0] is not None and x[0] < target_num]
        if not highs:
            highs = [x for x in pool if x[0] is not None and x[0] > target_num]
        if lows:
            bracket.append(max(lows, key=lambda x: x[0])[1])
        if highs:
            bracket.append(min(highs, key=lambda x: x[0])[1])
    if not addrs and lane_addrs:
        addrs = lane_addrs

cams.sort(key=lambda x: x["dist_m"])
addrs.sort(key=lambda x: x["dist_m"])
print(json.dumps({{"osm_speed_cameras": cams[:10], "osm_addresses": addrs[:10], "osm_address_bracket": bracket}}, ensure_ascii=False, indent=2))
"""
    cmd = [
        "uv",
        "run",
        "--offline",
        "--project",
        "/home/antigravity/tw-speed-trap/pipeline",
        "--with",
        "osmium",
        "python3",
        "-c",
        code,
    ]
    res = subprocess.run(cmd, check=True, text=True, capture_output=True)
    print(res.stdout.strip())


def cmd_probe(args: argparse.Namespace) -> None:
    key = load_api_key()
    laterals = [float(x) for x in args.lateral.split(",")]
    perp = (args.axis + 90.0) % 360.0
    found: dict[str, dict] = {}
    for d in range(-args.range, args.range + 1, args.step):
        c_lat, c_lng = offset_latlng(args.lat, args.lng, args.axis, d)
        for lat_off in laterals:
            la, lo = (
                offset_latlng(c_lat, c_lng, perp, lat_off)
                if lat_off != 0
                else (c_lat, c_lng)
            )
            m = fetch_metadata(key, la, lo, args.radius)
            if m.get("status") != "OK":
                continue
            pid = m["pano_id"]
            if pid not in found:
                found[pid] = {
                    "pano_id": pid,
                    "src": pano_source_tag(pid),
                    "date": m.get("date", "0000-00"),
                    "along_m": d,
                    "lat_off_m": lat_off,
                    "lat": round(m["location"]["lat"], 6),
                    "lng": round(m["location"]["lng"], 6),
                    "dist_from_anchor_m": round(
                        haversine_m(args.lat, args.lng, m["location"]["lat"], m["location"]["lng"]),
                        1,
                    ),
                }
    rows = sorted(found.values(), key=lambda r: (r["along_m"], r["lat_off_m"]))
    dates = sorted({f"{r['date']}[{r['src']}]" for r in rows}, reverse=True)
    caos_cnt = sum(1 for r in rows if r["src"] == "CAoS")
    print(
        f"PROBE found {len(rows)} unique panos (CAoS_contributor={caos_cnt}) | dates={dates[:8]}"
    )
    if caos_cnt:
        print("  NOTE: [CAoS] contributor 360 panos often have 40-60m GPS drift vs official [G]!")
    for r in rows:
        print(
            f"  along={r['along_m']:+4d}m lat={r['lat_off_m']:+5.1f}m | {r['date']} [{r['src']:4s}] | "
            f"{r['lat']:.6f},{r['lng']:.6f} | dist={r['dist_from_anchor_m']}m | {r['pano_id']}"
        )


def cmd_sweep(args: argparse.Namespace) -> None:
    key = load_api_key()
    offsets = [float(x) for x in args.offsets.split(",")]
    perp = (args.axis + 90.0) % 360.0
    opp = (args.axis + 180.0) % 360.0
    out_dir = HUNT_DIR / args.cid
    tiles: list[Image.Image] = []
    meta_rows: list[dict] = []

    for d in offsets:
        la, lo = offset_latlng(args.lat, args.lng, args.axis, d)
        if args.lateral != 0:
            la, lo = offset_latlng(la, lo, perp, args.lateral)
        if args.direction == "fwd":
            hdg = args.axis
        elif args.direction == "opp":
            hdg = opp
        elif args.direction == "inward":
            hdg = args.axis if d <= 0 else opp
        elif args.direction == "outward":
            hdg = opp if d <= 0 else args.axis
        else:
            hdg = args.axis
        tag = f"d{int(d):+d}m_{args.direction}"
        im, info = render_tile(key, tag, la, lo, hdg, args.fov, args.pitch, args.radius)
        tiles.append(im)
        meta_rows.append(info)

    out_path = out_dir / f"{args.tag}.jpg"
    save_grid(tiles, out_path)
    print(json.dumps({"out": str(out_path), "tiles": meta_rows}, ensure_ascii=False, indent=2))


def cmd_chase(args: argparse.Namespace) -> None:
    """Chase downstream from a warning sign facing `sign_faces`."""
    key = load_api_key()
    travel_hdg = (args.sign_faces + 180.0) % 360.0
    opp_hdg = args.sign_faces % 360.0
    dists = [float(x) for x in args.dists.split(",")]
    perp = (travel_hdg + 90.0) % 360.0
    out_dir = HUNT_DIR / args.cid

    for view_name, hdg in [("fwd", travel_hdg), ("back", opp_hdg)]:
        tiles: list[Image.Image] = []
        meta_rows: list[dict] = []
        for d in dists:
            la, lo = offset_latlng(args.lat, args.lng, travel_hdg, d)
            if args.lateral != 0:
                la, lo = offset_latlng(la, lo, perp, args.lateral)
            im, info = render_tile(
                key, f"+{int(d)}m_{view_name}", la, lo, hdg, args.fov, args.pitch, args.radius
            )
            tiles.append(im)
            meta_rows.append(info)
        out_path = out_dir / f"{args.tag}_{view_name}.jpg"
        save_grid(tiles, out_path)
        print(json.dumps({"out": str(out_path), "tiles": meta_rows}, ensure_ascii=False))


def cmd_zoom(args: argparse.Namespace) -> None:
    """Dual-angle front+back close-up around a candidate pole for Anti-Flip verification."""
    key = load_api_key()
    axis = args.axis % 360.0
    opp = (axis + 180.0) % 360.0
    perp = (axis + 90.0) % 360.0
    out_dir = HUNT_DIR / args.cid

    lat_shift = args.lateral
    specs = [
        (f"up{int(args.dist)}m_look{int(axis)}", *offset_latlng(args.lat, args.lng, opp, args.dist), axis),
        (f"dn{int(args.dist)}m_look{int(opp)}",  *offset_latlng(args.lat, args.lng, axis, args.dist), opp),
        (
            f"up{int(args.dist)}m_oppLane_look{int(axis)}",
            *offset_latlng(*offset_latlng(args.lat, args.lng, opp, args.dist), perp, lat_shift),
            axis,
        ),
        (
            f"dn{int(args.dist)}m_oppLane_look{int(opp)}",
            *offset_latlng(*offset_latlng(args.lat, args.lng, axis, args.dist), perp, -lat_shift),
            opp,
        ),
    ]
    tiles: list[Image.Image] = []
    meta_rows: list[dict] = []
    seen_keys: set[tuple[str, int]] = set()
    for tag, la, lo, hdg in specs:
        meta = fetch_metadata(key, la, lo, args.radius)
        if meta.get("status") == "OK":
            k = (meta["pano_id"], round(hdg))
            if k in seen_keys:
                meta_rows.append({"tag": tag, "status": "SKIPPED_DUP_PANO", "pano_id": meta["pano_id"]})
                continue
            seen_keys.add(k)
        im, info = render_tile(key, tag, la, lo, hdg, args.fov, args.pitch, args.radius, pano_override=meta)
        tiles.append(im)
        meta_rows.append(info)
    out_path = out_dir / f"{args.tag}.jpg"
    save_grid(tiles, out_path)
    print(json.dumps({"out": str(out_path), "tiles": meta_rows}, ensure_ascii=False, indent=2))


def cmd_shot(args: argparse.Namespace) -> None:
    """Surgical 1-tile shot directly on an exact pano_id (immune to CAoS hijacking) or lat/lng."""
    key = load_api_key()
    out_dir = HUNT_DIR / args.cid
    if args.pano_id:
        # Query free metadata by pano_id to get exact lat/lng/date for banner
        params = urllib.parse.urlencode({"pano": args.pano_id, "key": key})
        bump_usage(meta_delta=1)
        with urllib.request.urlopen(
            f"https://maps.googleapis.com/maps/api/streetview/metadata?{params}", timeout=15
        ) as resp:
            meta = json.loads(resp.read().decode("utf-8"))
        im, info = render_tile(key, args.tag, 0.0, 0.0, args.heading, args.fov, args.pitch, pano_override=meta)
    else:
        im, info = render_tile(key, args.tag, args.lat, args.lng, args.heading, args.fov, args.pitch, args.radius)
    out_path = out_dir / f"{args.tag}.jpg"
    save_grid([im], out_path)
    print(json.dumps({"out": str(out_path), "tile": info}, ensure_ascii=False, indent=2))


def cmd_cleanup(args: argparse.Namespace) -> None:
    if args.all:
        if HUNT_DIR.exists():
            shutil.rmtree(HUNT_DIR)
            print(f"Deleted {HUNT_DIR}")
        return
    target = HUNT_DIR / args.cid
    if target.exists():
        shutil.rmtree(target)
        print(f"Deleted {target}")


def cmd_triangulate(args: argparse.Namespace) -> None:
    """Solve 2D local-tangent-plane least-squares ray intersection for pole localization."""
    rays = []
    for spec in args.ray:
        parts = [float(x.strip()) for x in spec.split(",")]
        if len(parts) == 3:
            lat, lng, brg = parts
        elif len(parts) in (5, 6):
            lat, lng, hdg, fov, x_px = parts[:5]
            img_w = parts[5] if len(parts) == 6 else 640.0
            offset_rad = math.atan(((x_px - img_w / 2.0) / (img_w / 2.0)) * math.tan(math.radians(fov / 2.0)))
            brg = (hdg + math.degrees(offset_rad)) % 360.0
        else:
            raise SystemExit(f"Invalid --ray spec '{spec}': expected 3, 5, or 6 comma-separated numbers")
        rays.append((lat, lng, brg % 360.0))

    if len(rays) < 2:
        raise SystemExit("triangulate requires at least 2 --ray arguments (3+ recommended for RMS)")

    lat0 = sum(r[0] for r in rays) / len(rays)
    lng0 = sum(r[1] for r in rays) / len(rays)
    m_per_lat = 111320.0
    m_per_lng = 111320.0 * math.cos(math.radians(lat0))

    a00 = a01 = a11 = b0 = b1 = 0.0
    local_rays = []
    for lat, lng, brg in rays:
        ox = (lng - lng0) * m_per_lng
        oy = (lat - lat0) * m_per_lat
        rad = math.radians(brg)
        dx, dy = math.sin(rad), math.cos(rad)
        nx, ny = -dy, dx  # unit normal to ray
        c = nx * ox + ny * oy
        a00 += nx * nx
        a01 += nx * ny
        a11 += ny * ny
        b0 += nx * c
        b1 += ny * c
        local_rays.append((ox, oy, dx, dy, nx, ny, brg))

    det = a00 * a11 - a01 * a01
    if abs(det) < 1e-9:
        raise SystemExit("Rays are parallel or degenerate; cannot triangulate")

    px = (a11 * b0 - a01 * b1) / det
    py = (-a01 * b0 + a00 * b1) / det

    new_lat = lat0 + py / m_per_lat
    new_lng = lng0 + px / m_per_lng

    per_ray = []
    sq_sum = 0.0
    for ox, oy, dx, dy, nx, ny, brg in local_rays:
        vx, vy = px - ox, py - oy
        perp_err = abs(vx * nx + vy * ny)
        along = vx * dx + vy * dy
        sq_sum += perp_err * perp_err
        per_ray.append({
            "bearing_deg": round(brg, 2),
            "perp_err_m": round(perp_err, 3),
            "dist_m": round(math.hypot(vx, vy), 2),
            "forward": along > 0,
        })

    rms_m = math.sqrt(sq_sum / len(rays))
    out = {
        "new_lat": round(new_lat, 6),
        "new_lng": round(new_lng, 6),
        "rms_m": round(rms_m, 3),
        "max_err_m": round(max(r["perp_err_m"] for r in per_ray), 3),
        "ray_count": len(rays),
        "rays": per_ray,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))


def cmd_axis(args: argparse.Namespace) -> None:
    """Fit road tangent bearing from 2+ ordered same-carriageway [G] pano coordinates."""
    pts = []
    for spec in args.pt:
        parts = [float(x.strip()) for x in spec.split(",")]
        if len(parts) != 2:
            raise SystemExit(f"Invalid --pt spec '{spec}': expected lat,lng")
        pts.append((parts[0], parts[1]))

    if len(pts) < 2:
        raise SystemExit("axis requires at least 2 --pt arguments")

    lat0 = sum(p[0] for p in pts) / len(pts)
    lng0 = sum(p[1] for p in pts) / len(pts)
    m_per_lat = 111320.0
    m_per_lng = 111320.0 * math.cos(math.radians(lat0))

    xy = [((lng - lng0) * m_per_lng, (lat - lat0) * m_per_lat) for lat, lng in pts]
    sxx = sum(x * x for x, _ in xy)
    syy = sum(y * y for _, y in xy)
    sxy = sum(x * y for x, y in xy)

    # Principal axis via 2x2 symmetric eigendecomposition
    theta = 0.5 * math.atan2(2.0 * sxy, sxx - syy)
    ux, uy = math.cos(theta), math.sin(theta)
    # Orient along first -> last point
    fx, fy = xy[-1][0] - xy[0][0], xy[-1][1] - xy[0][1]
    if ux * fx + uy * fy < 0:
        ux, uy = -ux, -uy

    axis_deg = math.degrees(math.atan2(ux, uy)) % 360.0
    opp_deg = (axis_deg + 180.0) % 360.0
    span_m = math.hypot(fx, fy)
    # Max perpendicular deviation from straight line
    nx, ny = -uy, ux
    max_curve_m = max(abs(x * nx + y * ny) for x, y in xy)

    out = {
        "axis_deg": round(axis_deg, 1),
        "opp_deg": round(opp_deg, 1),
        "span_m": round(span_m, 1),
        "max_curve_m": round(max_curve_m, 2),
        "pt_count": len(pts),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))


def normalize_negative_flag_values(argv: list[str]) -> list[str]:
    """Allow `--offsets -90,-30,30,90`, `--lateral -9`, and `--pano-id -...` without argparse error."""
    value_flags = {"--offsets", "--lateral", "--dists", "--pitch", "--pano-id"}
    out: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in value_flags and i + 1 < len(argv) and argv[i + 1].startswith("-"):
            out.append(f"{tok}={argv[i + 1]}")
            i += 2
            continue
        out.append(tok)
        i += 1
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description="Interactive GSV pole-hunting CLI (v1.5)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    ol = sub.add_parser("osm-lookup", help="Fast C++-filtered OSM address (w/ bracketing) & speed_camera lookup")
    ol.add_argument("--lat", type=float, required=True)
    ol.add_argument("--lng", type=float, required=True)
    ol.add_argument("--radius-m", type=int, default=800)
    ol.add_argument("--street", default="")
    ol.add_argument("--houseno", default="")
    ol.set_defaults(func=cmd_osm_lookup)

    p = sub.add_parser("probe", help="FREE Metadata API corridor scan")
    p.add_argument("--lat", type=float, required=True)
    p.add_argument("--lng", type=float, required=True)
    p.add_argument("--axis", type=float, required=True)
    p.add_argument("--range", type=int, default=150)
    p.add_argument("--step", type=int, default=25)
    p.add_argument("--lateral", type=str, default="0,12,-12")
    p.add_argument("--radius", type=int, default=20)
    p.set_defaults(func=cmd_probe)

    s = sub.add_parser("sweep", help="Fetch 2x2 contact sheet across offsets (default fov=70 covers both curbs)")
    s.add_argument("--cid", required=True)
    s.add_argument("--tag", default="sweep")
    s.add_argument("--lat", type=float, required=True)
    s.add_argument("--lng", type=float, required=True)
    s.add_argument("--axis", type=float, required=True)
    s.add_argument("--offsets", default="-90,-30,30,90")
    s.add_argument("--direction", choices=["inward", "outward", "fwd", "opp"], default="inward")
    s.add_argument("--lateral", type=float, default=0.0)
    s.add_argument("--fov", type=int, default=70)
    s.add_argument("--pitch", type=int, default=3)
    s.add_argument("--radius", type=int, default=25)
    s.set_defaults(func=cmd_sweep)

    c = sub.add_parser("chase", help="Chase downstream from a spotted 警 52 warning sign")
    c.add_argument("--cid", required=True)
    c.add_argument("--tag", default="chase")
    c.add_argument("--lat", type=float, required=True)
    c.add_argument("--lng", type=float, required=True)
    c.add_argument("--sign-faces", type=float, required=True, help="Direction the sign front faces")
    c.add_argument("--dists", default="60,120,180,240")
    c.add_argument("--lateral", type=float, default=0.0)
    c.add_argument("--fov", type=int, default=60)
    c.add_argument("--pitch", type=int, default=3)
    c.add_argument("--radius", type=int, default=25)
    c.set_defaults(func=cmd_chase)

    z = sub.add_parser("zoom", help="Dual-angle fov=30..35 close-up around candidate pole (auto-dedups panos)")
    z.add_argument("--cid", required=True)
    z.add_argument("--tag", default="zoom")
    z.add_argument("--lat", type=float, required=True)
    z.add_argument("--lng", type=float, required=True)
    z.add_argument("--axis", type=float, required=True)
    z.add_argument("--dist", type=float, default=35.0)
    z.add_argument("--lateral", type=float, default=12.0)
    z.add_argument("--fov", type=int, default=35)
    z.add_argument("--pitch", type=int, default=4)
    z.add_argument("--radius", type=int, default=20)
    z.set_defaults(func=cmd_zoom)

    sh = sub.add_parser("shot", help="Surgical 1-tile shot by exact --pano-id or --lat/--lng")
    sh.add_argument("--cid", required=True)
    sh.add_argument("--tag", default="shot")
    sh.add_argument("--pano-id", default="")
    sh.add_argument("--lat", type=float, default=0.0)
    sh.add_argument("--lng", type=float, default=0.0)
    sh.add_argument("--heading", type=float, required=True)
    sh.add_argument("--fov", type=int, default=35)
    sh.add_argument("--pitch", type=int, default=3)
    sh.add_argument("--radius", type=int, default=15)
    sh.set_defaults(func=cmd_shot)

    cl = sub.add_parser("cleanup", help="Delete temporary hunt JPEGs")
    cl.add_argument("--cid", default="")
    cl.add_argument("--all", action="store_true")
    cl.set_defaults(func=cmd_cleanup)

    tr = sub.add_parser(
        "triangulate",
        help="Least-squares multi-ray pole triangulation (accepts lat,lng,bearing or lat,lng,hdg,fov,x_px[,w])",
    )
    tr.add_argument(
        "--ray",
        action="append",
        required=True,
        help="Ray spec: lat,lng,bearing_deg OR lat,lng,hdg_deg,fov_deg,x_px[,img_w=640]",
    )
    tr.set_defaults(func=cmd_triangulate)

    ax = sub.add_parser(
        "axis",
        help="Fit true road tangent bearing from 2+ ordered same-carriageway [G] pano coordinates",
    )
    ax.add_argument("--pt", action="append", required=True, help="Ordered point: lat,lng")
    ax.set_defaults(func=cmd_axis)

    args = ap.parse_args(normalize_negative_flag_values(sys.argv[1:]))
    args.func(args)


if __name__ == "__main__":
    main()
