#!/usr/bin/env python3
"""
Builds Taiwan offline elevated/closed-access corridor & ramp dataset
(`tw_elevated_corridors.json` + `corridors_manifest.json`) from Geofabrik's
`taiwan-latest.osm.pbf` using `osmium`.

Extracts:
  1. Mainline corridors:
     - `freeway`:    highway=motorway (國道 1/2/3/3甲/4/5/6/8/10, incl. 五楊/汐五)
     - `expressway`: closed-access provincial/urban expressways (台61..88 non-signalized
                     sections, 市民/建國/新生/環東/水源/洲美/新北環快/大中/信義快速 etc.)
     - `viaduct`:    continuous elevated bridge/layer>=1 stretches >= 350 m on
                     trunk/primary/secondary roads with no traffic signals
  2. Ramps (`motorway_link` / `trunk_link`):
     - Classified as `on` (entry), `off` (exit), or `ic` (interchange connector),
       plus `sep` (1 if geometrically separated from mainline, 0 if parallel slip-ramp).

Usage:
    uv run --with osmium python3 scripts/update_elevated_corridors.py [--pbf path/to/taiwan-latest.osm.pbf]
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import math
import re
import sys
import urllib.request
from collections import defaultdict
from pathlib import Path

import osmium

ROOT = Path(__file__).resolve().parent.parent
GEOFABRIK_URL = "https://download.geofabrik.de/asia/taiwan/taiwan-latest.osm.pbf"
DEFAULT_CACHE_PBF = ROOT / "review" / "local_cache" / "taiwan-latest.osm.pbf"
OUT_JSON = ROOT / "tw_elevated_corridors.json"
OUT_MANIFEST = ROOT / "corridors_manifest.json"
DATA_URL = "https://raw.githubusercontent.com/rony36/tesla-speed-data/main/tw_elevated_corridors.json"

EXPRESSWAY_REFS = {
    "61", "62", "62甲", "64", "65", "66", "68", "72", "74", "74甲",
    "76", "78", "82", "84", "86", "88", "2己", "2甲",
}

URBAN_EXPRESSWAY_KEYWORDS = (
    "市民大道高架", "市民高架", "建國高架", "新生高架", "環東大道", "環東快速",
    "水源快速", "洲美快速", "基隆路高架", "信義快速", "堤頂大道", "麥帥",
    "新北環河快速", "新北環快", "台64", "台65", "台74", "中彰快速",
    "東西向快速", "西濱快速", "大中快速", "翠華路高架", "高架道路", "快速道路", "快速公路",
)

CN_DIGITS = {"1": "一", "2": "二", "3": "三", "4": "四", "5": "五", "6": "六", "8": "八", "10": "十"}


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def polyline_length_m(pts: list[tuple[float, float]]) -> float:
    return sum(haversine_m(a[0], a[1], b[0], b[1]) for a, b in zip(pts, pts[1:]))


def point_seg_dist_m(
    lat: float, lng: float, a_lat: float, a_lng: float, b_lat: float, b_lng: float
) -> float:
    cos_lat = max(0.2, math.cos(math.radians(lat)))
    px, py = lng * cos_lat * 111_320.0, lat * 111_195.0
    ax, ay = a_lng * cos_lat * 111_320.0, a_lat * 111_195.0
    bx, by = b_lng * cos_lat * 111_320.0, b_lat * 111_195.0
    vx, vy = bx - ax, by - ay
    wx, wy = px - ax, py - ay
    v2 = vx * vx + vy * vy
    if v2 < 1e-6:
        return math.hypot(wx, wy)
    t = max(0.0, min(1.0, (wx * vx + wy * vy) / v2))
    cx, cy = ax + t * vx, ay + t * vy
    return math.hypot(px - cx, py - cy)


def simplify_dp(pts: list[tuple[float, float]], tol_m: float = 8.0) -> list[tuple[float, float]]:
    if len(pts) <= 2:
        return pts
    a, b = pts[0], pts[-1]
    max_d = -1.0
    idx = -1
    for i in range(1, len(pts) - 1):
        d = point_seg_dist_m(pts[i][0], pts[i][1], a[0], a[1], b[0], b[1])
        if d > max_d:
            max_d = d
            idx = i
    if max_d > tol_m:
        left = simplify_dp(pts[: idx + 1], tol_m)
        right = simplify_dp(pts[idx:], tol_m)
        return left[:-1] + right
    return [a, b]


def subdivide_long_segments(
    pts: list[tuple[float, float]], max_seg_m: float = 350.0
) -> list[tuple[float, float]]:
    if len(pts) <= 1:
        return pts
    out = [pts[0]]
    for a, b in zip(pts, pts[1:]):
        d = haversine_m(a[0], a[1], b[0], b[1])
        if d > max_seg_m:
            n = int(math.ceil(d / max_seg_m))
            for k in range(1, n):
                f = k / n
                out.append((a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f))
        out.append(b)
    return out


def parse_layer(raw: str | None) -> int:
    if not raw:
        return 0
    try:
        return int(float(raw.split(";")[0].strip()))
    except ValueError:
        return 0


def is_bridge(tags) -> bool:
    b = (tags.get("bridge") or "").strip().lower()
    return b in ("yes", "viaduct", "cantilever", "cable_stayed", "suspension", "arch", "trestle")


def is_tunnel(tags) -> bool:
    t = (tags.get("tunnel") or "").strip().lower()
    return t in ("yes", "building_passage")


def is_oneway(tags, hw: str) -> bool:
    ow = (tags.get("oneway") or "").strip().lower()
    if ow in ("yes", "true", "1"):
        return True
    if ow in ("no", "false", "0"):
        return False
    return hw in ("motorway", "motorway_link")


def canonical_corridor_info(hw: str, ref: str, name: str) -> tuple[str, str]:
    """Return (corridor_id, human_speak_name)."""
    clean_ref = (ref or "").split(";")[0].strip().replace(" ", "")
    clean_name = (name or "").split(";")[0].strip()

    if hw == "motorway":
        m = re.search(r"(?:國道?|國)?(\d+甲?)", clean_ref) or re.search(r"國道([一二三四五六八十\d]+甲?)", clean_name)
        if m:
            num = m.group(1)
            rev = {"一": "1", "二": "2", "三": "3", "四": "4", "五": "5", "六": "6", "八": "8", "十": "10"}
            for cn, d in rev.items():
                num = num.replace(cn, d)
            base_num = num.rstrip("甲")
            suffix = "甲" if num.endswith("甲") else ""
            cn_num = CN_DIGITS.get(base_num, base_num)
            if "五楊" in clean_name or "五股楊梅" in clean_name:
                return ("fw_1", "國道一號")
            if "汐五" in clean_name or "汐止五股" in clean_name:
                return ("fw_1", "國道一號")
            return (f"fw_{num}", f"國道{cn_num}號{suffix}")
        return ("fw_other", clean_name[:12] if clean_name else "國道")

    # Provincial expressways (台61..台88, 台2己/2甲)
    m_ex = re.search(r"(?:台|臺)?(61|62甲?|64|65|66|68|72|74甲?|76|78|82|84|86|88|2己|2甲)\b", clean_ref)
    if not m_ex:
        m_ex = re.search(r"(?:台|臺)(61|62甲?|64|65|66|68|72|74甲?|76|78|82|84|86|88|2己|2甲)", clean_name)
    if m_ex:
        num = m_ex.group(1)
        return (f"ex_{num}", f"台{num}線")

    # Well-known urban expressways / viaducts
    urban_aliases = [
        (("市民大道高架", "市民高架"), ("vi_shimin", "市民高架")),
        (("建國高架", "建國快速道路"), ("vi_jianguo", "建國高架")),
        (("新生高架",), ("vi_xinsheng", "新生高架")),
        (("環東大道", "環東快速"), ("vi_huandong", "環東大道")),
        (("水源快速",), ("vi_shuiyuan", "水源快速")),
        (("洲美快速",), ("vi_zhoumei", "洲美快速")),
        (("基隆路高架",), ("vi_keelung_rd", "基隆路高架")),
        (("信義快速",), ("vi_xinyi", "信義快速")),
        (("新北環河快速", "新北環快"), ("vi_ntpc_ring", "新北環快")),
        (("大中快速",), ("vi_dazhong", "大中快速")),
        (("翠華路高架", "翠華高架"), ("vi_cuihua", "翠華高架")),
        (("中彰快速",), ("ex_74", "台74線")),
    ]
    for keys, val in urban_aliases:
        if any(k in clean_name for k in keys):
            return val

    if clean_name:
        short = re.sub(r"\(.*?\)|（.*?）", "", clean_name).strip()
        short = short.split(" ")[0][:10]
        if short:
            h = hashlib.md5(short.encode("utf-8")).hexdigest()[:6]
            return (f"vi_{h}", short)

    return ("vi_elevated", "高架路段")


class SignalCollector(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.signal_nodes: set[int] = set()

    def node(self, n):
        hw = n.tags.get("highway")
        if hw in ("traffic_signals", "crossing", "stop", "give_way"):
            if hw == "traffic_signals":
                self.signal_nodes.add(n.id)


class RoadCollector(osmium.SimpleHandler):
    def __init__(self, signal_nodes: set[int]):
        super().__init__()
        self.signal_nodes = signal_nodes
        self.mainline_ways: list[dict] = []
        self.viaduct_candidates: list[dict] = []
        self.ramp_ways: list[dict] = []

    def way(self, w):
        hw = w.tags.get("highway")
        if hw not in ("motorway", "trunk", "primary", "secondary", "motorway_link", "trunk_link"):
            return
        if w.tags.get("construction") or w.tags.get("proposed"):
            return
        if len(w.nodes) < 2:
            return

        node_ids = []
        pts = []
        has_signal = False
        for n in w.nodes:
            if not n.location.valid():
                continue
            lat, lon = n.location.lat, n.location.lon
            if not (21.5 <= lat <= 26.5 and 118.0 <= lon <= 123.5):
                continue
            node_ids.append(n.ref)
            pts.append((lat, lon))
            if n.ref in self.signal_nodes:
                has_signal = True

        if len(pts) < 2:
            return

        ref = w.tags.get("ref") or ""
        name = w.tags.get("name") or w.tags.get("name:zh") or ""
        oneway = is_oneway(w.tags, hw)
        bridge = is_bridge(w.tags)
        tunnel = is_tunnel(w.tags)
        layer = parse_layer(w.tags.get("layer"))

        rec = {
            "id": w.id,
            "hw": hw,
            "ref": ref,
            "name": name,
            "oneway": oneway,
            "bridge": bridge,
            "tunnel": tunnel,
            "layer": layer,
            "has_signal": has_signal,
            "node_ids": node_ids,
            "pts": pts,
        }

        if hw in ("motorway_link", "trunk_link"):
            self.ramp_ways.append(rec)
            return

        if hw == "motorway":
            rec["cls"] = "freeway"
            self.mainline_ways.append(rec)
            return

        if hw == "trunk":
            clean_ref = ref.replace(" ", "")
            is_named_express = any(
                re.search(rf"(?:^|;|台|臺){re.escape(er)}(?:$|;)", clean_ref)
                for er in EXPRESSWAY_REFS
            ) or any(kw in name for kw in URBAN_EXPRESSWAY_KEYWORDS)
            if is_named_express and not has_signal:
                # For expressways that have surface sections (台61/66/68/72/78/82), keep
                # elevated/bridge/tunnel/controlled-access ways and motorroad=yes ways.
                surface_prone = any(
                    re.search(rf"(?:^|;|台|臺){p}(?:$|;)", clean_ref) or f"台{p}" in name or f"臺{p}" in name
                    for p in ("61", "66", "68", "72", "82", "84")
                )
                is_controlled = (
                    bridge
                    or tunnel
                    or layer >= 1
                    or (w.tags.get("motorroad") == "yes")
                    or (w.tags.get("access") == "no")
                    or (w.tags.get("foot") == "no")
                    or not surface_prone
                )
                if is_controlled:
                    rec["cls"] = "expressway"
                    self.mainline_ways.append(rec)
                    return

        # Candidate urban viaducts (elevated bridge/layer>=1, no traffic signals)
        if not has_signal and not tunnel and (bridge or layer >= 1):
            # Exclude short street crossings; connected component length checked next
            rec["cls"] = "viaduct"
            self.viaduct_candidates.append(rec)


def filter_viaduct_components(candidates: list[dict], min_length_m: float = 350.0) -> list[dict]:
    """Keep only connected elevated viaduct chains >= min_length_m (drops tiny river/canal bridges)."""
    if not candidates:
        return []
    node_to_ways: dict[int, list[int]] = defaultdict(list)
    for idx, w in enumerate(candidates):
        for nid in (w["node_ids"][0], w["node_ids"][-1]):
            node_to_ways[nid].append(idx)

    visited = [False] * len(candidates)
    kept: list[dict] = []
    for i in range(len(candidates)):
        if visited[i]:
            continue
        stack = [i]
        comp = []
        visited[i] = True
        while stack:
            cur = stack.pop()
            comp.append(cur)
            for nid in (candidates[cur]["node_ids"][0], candidates[cur]["node_ids"][-1]):
                for nxt in node_to_ways[nid]:
                    if not visited[nxt]:
                        visited[nxt] = True
                        stack.append(nxt)
        total_len = sum(polyline_length_m(candidates[k]["pts"]) for k in comp)
        # Require at least min_length_m AND either trunk/primary or named viaduct/高架/快速/大橋
        if total_len >= min_length_m:
            has_major = any(
                candidates[k]["hw"] in ("trunk", "primary")
                or any(kw in candidates[k]["name"] for kw in ("高架", "快速", "陸橋", "大道"))
                for k in comp
            )
            if has_major:
                for k in comp:
                    kept.append(candidates[k])
    return kept


def download_pbf_if_needed(pbf_path: Path) -> Path:
    if pbf_path.exists() and pbf_path.stat().st_size > 10_000_000:
        print(f"Using cached OSM PBF: {pbf_path} ({pbf_path.stat().st_size / 1e6:.1f} MB)", flush=True)
        return pbf_path
    pbf_path.parent.mkdir(parents=True, exist_ok=True)
    print(f"Downloading {GEOFABRIK_URL} -> {pbf_path} ...", flush=True)
    req = urllib.request.Request(GEOFABRIK_URL, headers={"User-Agent": "TeslaSpeedData/1.0"})
    tmp = pbf_path.with_suffix(".pbf.tmp")
    with urllib.request.urlopen(req, timeout=180) as resp, open(tmp, "wb") as out:
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            out.write(chunk)
    tmp.rename(pbf_path)
    print(f"Downloaded {pbf_path.stat().st_size / 1e6:.1f} MB", flush=True)
    return pbf_path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pbf", type=Path, default=DEFAULT_CACHE_PBF)
    parser.add_argument("--out", type=Path, default=OUT_JSON)
    parser.add_argument("--manifest", type=Path, default=OUT_MANIFEST)
    args = parser.parse_args()

    pbf = download_pbf_if_needed(args.pbf)

    print("Pass 1: collecting traffic signal nodes...", flush=True)
    sig_handler = SignalCollector()
    sig_handler.apply_file(str(pbf))
    print(f"  signal nodes: {len(sig_handler.signal_nodes)}", flush=True)

    print("Pass 2: collecting freeways, expressways, viaducts, and ramps...", flush=True)
    road_handler = RoadCollector(sig_handler.signal_nodes)
    road_handler.apply_file(str(pbf), locations=True)
    print(
        f"  raw mainline={len(road_handler.mainline_ways)}, "
        f"viaduct_candidates={len(road_handler.viaduct_candidates)}, "
        f"ramps={len(road_handler.ramp_ways)}",
        flush=True,
    )

    viaducts = filter_viaduct_components(road_handler.viaduct_candidates, min_length_m=350.0)
    print(f"  filtered viaduct ways (>=350m chains): {len(viaducts)}", flush=True)

    all_mainline = road_handler.mainline_ways + viaducts

    # Map every mainline node -> corridor_id(s) and build coarse grid of mainline segments
    node_to_corridor: dict[int, str] = {}
    corridor_meta: dict[str, dict] = {}
    mainline_grid: dict[tuple[int, int], list[tuple[float, float, float, float]]] = defaultdict(list)

    corridor_polylines: dict[str, list[dict]] = defaultdict(list)
    total_main_segments = 0

    for w in all_mainline:
        cid, cname = canonical_corridor_info(w["hw"], w["ref"], w["name"])
        cls = w["cls"]
        if cid not in corridor_meta:
            corridor_meta[cid] = {"id": cid, "n": cname, "c": cls}
        else:
            # Prefer freeway > expressway > viaduct
            rank = {"freeway": 3, "expressway": 2, "viaduct": 1}
            if rank[cls] > rank[corridor_meta[cid]["c"]]:
                corridor_meta[cid]["c"] = cls
                corridor_meta[cid]["n"] = cname

        for nid in w["node_ids"]:
            node_to_corridor.setdefault(nid, cid)

        simp = subdivide_long_segments(simplify_dp(w["pts"], tol_m=8.0), max_seg_m=350.0)
        if len(simp) < 2:
            continue
        rounded = [[round(lat, 5), round(lon, 5)] for lat, lon in simp]
        corridor_polylines[cid].append({"ow": 1 if w["oneway"] else 0, "p": rounded})
        total_main_segments += len(rounded) - 1

        for a, b in zip(simp, simp[1:]):
            gi0, gi1 = int(math.floor(min(a[0], b[0]) * 100)), int(math.floor(max(a[0], b[0]) * 100))
            gj0, gj1 = int(math.floor(min(a[1], b[1]) * 100)), int(math.floor(max(a[1], b[1]) * 100))
            for gi in range(gi0, gi1 + 1):
                for gj in range(gj0, gj1 + 1):
                    mainline_grid[(gi, gj)].append((a[0], a[1], b[0], b[1]))

    # Classify ramps that connect to our mainline corridors (via 1-hop or 2-hop link chains)
    # Build link graph so multi-way ramps inherit their mainline attachment
    link_start_nodes: dict[int, list[int]] = defaultdict(list)
    link_end_nodes: dict[int, list[int]] = defaultdict(list)
    for idx, r in enumerate(road_handler.ramp_ways):
        link_start_nodes[r["node_ids"][0]].append(idx)
        link_end_nodes[r["node_ids"][-1]].append(idx)

    # Propagate upstream/downstream mainline corridor IDs across linked ramp ways (up to 4 hops)
    n_ramps = len(road_handler.ramp_ways)
    starts_at_main: list[str | None] = [node_to_corridor.get(r["node_ids"][0]) for r in road_handler.ramp_ways]
    ends_at_main: list[str | None] = [node_to_corridor.get(r["node_ids"][-1]) for r in road_handler.ramp_ways]

    for _ in range(4):
        changed = False
        for i, r in enumerate(road_handler.ramp_ways):
            if starts_at_main[i] is None:
                for prev_i in link_end_nodes.get(r["node_ids"][0], ()):
                    if starts_at_main[prev_i] is not None:
                        starts_at_main[i] = starts_at_main[prev_i]
                        changed = True
                        break
            if ends_at_main[i] is None:
                for next_i in link_start_nodes.get(r["node_ids"][-1], ()):
                    if ends_at_main[next_i] is not None:
                        ends_at_main[i] = ends_at_main[next_i]
                        changed = True
                        break
        if not changed:
            break

    def min_dist_to_mainline(lat: float, lon: float) -> float:
        gi, gj = int(math.floor(lat * 100)), int(math.floor(lon * 100))
        best = 9999.0
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for a_lat, a_lon, b_lat, b_lon in mainline_grid.get((gi + di, gj + dj), ()):
                    d = point_seg_dist_m(lat, lon, a_lat, a_lon, b_lat, b_lon)
                    if d < best:
                        best = d
        return best

    ramps_out = []
    ramp_role_counts: dict[str, int] = defaultdict(int)
    for i, r in enumerate(road_handler.ramp_ways):
        s_cid = starts_at_main[i]
        e_cid = ends_at_main[i]
        if s_cid is None and e_cid is None:
            continue
        if s_cid is not None and e_cid is not None:
            role = "ic"
            cid = e_cid
        elif e_cid is not None:
            role = "on"
            cid = e_cid
        else:
            role = "off"
            cid = s_cid  # type: ignore[assignment]

        simp = subdivide_long_segments(simplify_dp(r["pts"], tol_m=8.0), max_seg_m=300.0)
        if len(simp) < 2:
            continue
        if polyline_length_m(simp) < 20.0:
            continue

        # Geometric separation: a ramp is "separated" if any point along it is >= 28 m from mainline
        max_sep = max(min_dist_to_mainline(lat, lon) for lat, lon in simp)
        sep = 1 if max_sep >= 28.0 else 0

        rounded = [[round(lat, 5), round(lon, 5)] for lat, lon in simp]
        ramps_out.append({
            "cid": cid,
            "r": role,
            "sep": sep,
            "ow": 1 if r["oneway"] else 0,
            "p": rounded,
        })
        ramp_role_counts[f"{role}_sep{sep}"] += 1

    # Assemble compact JSON payload
    corridors_list = []
    for cid in sorted(corridor_polylines.keys()):
        meta = corridor_meta[cid]
        corridors_list.append({
            "id": cid,
            "n": meta["n"],
            "c": meta["c"],
            "w": corridor_polylines[cid],
        })

    if len(corridors_list) < 20 or total_main_segments < 5000:
        print(
            f"ERROR: Suspiciously small corridor output (corridors={len(corridors_list)}, segs={total_main_segments})",
            file=sys.stderr,
        )
        sys.exit(1)

    output_obj = {
        "v": 1,
        "corridors": corridors_list,
        "ramps": ramps_out,
    }
    payload = json.dumps(output_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    args.out.write_bytes(payload)

    manifest = {
        "updated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "corridor_count": len(corridors_list),
        "mainline_segments": total_main_segments,
        "ramp_count": len(ramps_out),
        "ramp_breakdown": dict(sorted(ramp_role_counts.items())),
        "bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
        "data_url": DATA_URL,
    }
    args.manifest.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(
        f"DONE: {len(corridors_list)} corridors, {total_main_segments} mainline segs, "
        f"{len(ramps_out)} ramps ({dict(sorted(ramp_role_counts.items()))}), "
        f"size={len(payload) / 1024:.1f} KB",
        flush=True,
    )


if __name__ == "__main__":
    main()
