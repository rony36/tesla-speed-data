#!/usr/bin/env python3
"""
Fetches Taiwan EV charging stations from all 6 TDX EV v1 domains + Taipei TCMSV
entrance coordinates, cleans/deduplicates, and writes tw_cheap_ev.json + manifest.json.
Requires env vars: TDX_CLIENT_ID, TDX_CLIENT_SECRET.
Zero external dependencies (Python stdlib only).
"""

import datetime
import gzip
import hashlib
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

CITIES = [
    "Taipei", "NewTaipei", "Taoyuan", "Taichung", "Tainan", "Kaohsiung",
    "Keelung", "Hsinchu", "HsinchuCounty", "MiaoliCounty", "ChanghuaCounty",
    "NantouCounty", "YunlinCounty", "ChiayiCounty", "Chiayi", "PingtungCounty",
    "YilanCounty", "HualienCounty", "TaitungCounty", "KinmenCounty", "PenghuCounty",
]

EXTRA_ENDPOINTS = [
    ("Freeway", "https://tdx.transportdata.tw/api/basic/v1/EV/Station/Freeway/ServiceArea?$format=JSON"),
    ("Tourism", "https://tdx.transportdata.tw/api/basic/v1/EV/Station/Tourism?$format=JSON"),
    ("Rail_TRA", "https://tdx.transportdata.tw/api/basic/v1/EV/Station/Rail/Station/TRA?$format=JSON"),
    ("Rail_TRTC", "https://tdx.transportdata.tw/api/basic/v1/EV/Station/Rail/Station/TRTC?$format=JSON"),
    ("Rail_TMRT", "https://tdx.transportdata.tw/api/basic/v1/EV/Station/Rail/Station/TMRT?$format=JSON"),
    ("Ship_TIPC", "https://tdx.transportdata.tw/api/basic/v1/EV/Station/Ship/Port/TIPC?$format=JSON"),
    ("Air_CAA", "https://tdx.transportdata.tw/api/basic/v1/EV/Station/Air/Airport/CAA?$format=JSON"),
    ("Air_TAC", "https://tdx.transportdata.tw/api/basic/v1/EV/Station/Air/Airport/TAC?$format=JSON"),
]

TCMSV_URL = "https://tcgbusfs.blob.core.windows.net/blobtcmsv/TCMSV_alldesc.json"


def twd97_to_wgs84(x, y):
    a, b = 6378137.0, 6356752.314245
    lon0, k0, dx = math.radians(121.0), 0.9999, 250000.0
    e = math.sqrt(1 - (b / a) ** 2)
    e2 = e ** 2 / (1 - e ** 2)
    x, y = float(x) - dx, float(y)
    m = y / k0
    mu = m / (a * (1 - e ** 2 / 4 - 3 * e ** 4 / 64 - 5 * e ** 6 / 256))
    e1 = (1 - math.sqrt(1 - e ** 2)) / (1 + math.sqrt(1 - e ** 2))
    fp = (
        mu
        + (3 * e1 / 2 - 27 * e1 ** 3 / 32) * math.sin(2 * mu)
        + (21 * e1 ** 2 / 16 - 55 * e1 ** 4 / 32) * math.sin(4 * mu)
        + (151 * e1 ** 3 / 96) * math.sin(6 * mu)
        + (1097 * e1 ** 4 / 512) * math.sin(8 * mu)
    )
    c1 = e2 * math.cos(fp) ** 2
    t1 = math.tan(fp) ** 2
    r1 = a * (1 - e ** 2) / (1 - e ** 2 * math.sin(fp) ** 2) ** 1.5
    n1 = a / math.sqrt(1 - e ** 2 * math.sin(fp) ** 2)
    d = x / (n1 * k0)
    lat = fp - (n1 * math.tan(fp) / r1) * (
        d ** 2 / 2
        - (5 + 3 * t1 + 10 * c1 - 4 * c1 ** 2 - 9 * e2) * d ** 4 / 24
        + (61 + 90 * t1 + 298 * c1 + 45 * t1 ** 2 - 3 * c1 ** 2 - 252 * e2) * d ** 6 / 720
    )
    lon = lon0 + (
        d
        - (1 + 2 * t1 + c1) * d ** 3 / 6
        + (5 - 2 * c1 + 28 * t1 - 3 * c1 ** 2 + 8 * e2 + 24 * t1 ** 2) * d ** 5 / 120
    ) / math.cos(fp)
    return math.degrees(lat), math.degrees(lon)


def haversine_m(lat1, lon1, lat2, lon2):
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (
        math.sin(math.radians(lat2 - lat1) / 2) ** 2
        + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    )
    return 2 * r * math.asin(math.sqrt(a))


def norm(s):
    return re.sub(r"[\s\-_()（）站場地下平面立體停車場臺北市台北市]", "", s or "")


def parse_rate(cr):
    cr = (cr or "").strip()
    if not cr:
        return (None, None, None, None, False, False)
    kwh_vals = [float(m) for m in re.findall(r"(\d+(?:\.\d+)?)\s*元\s*[/／每]\s*度", cr)]
    kwh_vals += [float(m) for m in re.findall(r"每度\s*(\d+(?:\.\d+)?)\s*元", cr)]
    kwh_vals += [float(m) for m in re.findall(r"1\s*度\s*(\d+(?:\.\d+)?)\s*元", cr)]
    min_vals = [float(m) for m in re.findall(r"(\d+(?:\.\d+)?)\s*元\s*[/／每]\s*分", cr)]
    min_vals += [float(m) for m in re.findall(r"每分\s*(\d+(?:\.\d+)?)\s*元", cr)]
    pos_kwh = [v for v in kwh_vals if v > 0]
    pos_min = [v for v in min_vals if v > 0]
    zero_or_free = bool(re.search(r"(?<![\d.])0(\.0+)?\s*元", cr) or cr == "0" or "免費" in cr)
    is_offpeak = ("離峰" in cr) and not bool(re.search(r"一般\s*/?\s*(\d+(?:\.\d+)?)\s*元", cr))
    return (
        round(min(pos_kwh), 2) if pos_kwh else None,
        round(max(pos_kwh), 2) if pos_kwh else None,
        round(min(pos_min), 2) if pos_min else None,
        round(max(pos_min), 2) if pos_min else None,
        zero_or_free,
        is_offpeak,
    )


def get_tdx_token(client_id, client_secret):
    token_url = "https://tdx.transportdata.tw/auth/realms/TDXConnect/protocol/openid-connect/token"
    body = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        token_url, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"}
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        return json.loads(resp.read().decode("utf-8"))["access_token"]


def fetch_json_with_retry(url, headers, retries=6, wait_schedule=(20, 30, 45, 60, 60)):
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                    raw = gzip.decompress(raw)
                return json.loads(raw.decode("utf-8-sig"))
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < retries - 1:
                retry_after = e.headers.get("Retry-After") if e.headers else None
                wait = None
                if retry_after:
                    try:
                        wait = max(float(retry_after) + 2.0, 10.0)
                    except ValueError:
                        wait = None
                if wait is None:
                    wait = float(wait_schedule[min(attempt, len(wait_schedule) - 1)])
                print(f"  429 rate-limited (attempt {attempt + 1}/{retries}), sleeping {wait:.0f}s before retry...", flush=True)
                time.sleep(wait)
            else:
                print(f"  HTTP {e.code} on {url}", flush=True)
                return None
        except Exception as e:
            print(f"  Error on {url}: {e}", flush=True)
            if attempt < retries - 1:
                wait = float(wait_schedule[min(attempt, len(wait_schedule) - 1)])
                time.sleep(wait)
    return None


def pace_tdx_request(recent_timestamps, max_per_window=5, window_sec=63.0, min_gap_sec=2.0):
    now = time.monotonic()
    if recent_timestamps:
        since_last = now - recent_timestamps[-1]
        if since_last < min_gap_sec:
            time.sleep(min_gap_sec - since_last)
            now = time.monotonic()
    while recent_timestamps and (now - recent_timestamps[0]) >= window_sec:
        recent_timestamps.pop(0)
    if len(recent_timestamps) >= max_per_window:
        sleep_for = window_sec - (now - recent_timestamps[0])
        if sleep_for > 0:
            print(f"  Pacing TDX rate limit ({max_per_window} req/{window_sec:.0f}s): sleeping {sleep_for:.1f}s...", flush=True)
            time.sleep(sleep_for)
            now = time.monotonic()
            while recent_timestamps and (now - recent_timestamps[0]) >= window_sec:
                recent_timestamps.pop(0)
    recent_timestamps.append(time.monotonic())


def load_tcmsv_entrances():
    obj = fetch_json_with_retry(TCMSV_URL, {"Accept-Encoding": "gzip"}, retries=3)
    if not obj:
        return []
    parks = (obj.get("data") or {}).get("park") or []
    result = []
    for p in parks:
        info = (p.get("EntranceCoord") or {}).get("EntrancecoordInfo") or []
        ents = []
        for item in info:
            try:
                # NOTE: TCMSV Xcod is latitude, Ycod is longitude
                elat = float(item.get("Xcod") or 0)
                elon = float(item.get("Ycod") or 0)
                if 24.9 <= elat <= 25.3 and 121.3 <= elon <= 121.7:
                    ents.append((elat, elon))
            except Exception:
                pass
        if not ents:
            continue
        try:
            rlat, rlon = twd97_to_wgs84(p["tw97x"], p["tw97y"])
        except Exception:
            continue
        result.append((norm(p.get("name", "")), rlat, rlon, ents))
    print(f"Loaded {len(result)} Taipei TCMSV entrance records", flush=True)
    return result


MAJOR_CITIES = {"Taipei", "NewTaipei", "Taoyuan", "Taichung", "Tainan", "Kaohsiung"}


def main():
    client_id = os.environ.get("TDX_CLIENT_ID", "").strip()
    client_secret = os.environ.get("TDX_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        print("ERROR: TDX_CLIENT_ID / TDX_CLIENT_SECRET must be set", file=sys.stderr)
        sys.exit(1)

    token = get_tdx_token(client_id, client_secret)
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    sources = []
    failed_sources = []
    recent_tdx_ts = []

    for city in CITIES:
        url = f"https://tdx.transportdata.tw/api/basic/v1/EV/Station/City/{city}?%24format=JSON"
        pace_tdx_request(recent_tdx_ts)
        obj = fetch_json_with_retry(url, headers)
        if obj is None:
            failed_sources.append(f"City/{city}")
            stations = []
        else:
            stations = obj.get("Stations") or []
        print(f"City/{city:16s}: {len(stations)}", flush=True)
        sources.append((city, stations))

    for key, url in EXTRA_ENDPOINTS:
        pace_tdx_request(recent_tdx_ts)
        obj = fetch_json_with_retry(url, headers)
        if obj is None:
            failed_sources.append(key)
            stations = []
        else:
            stations = obj.get("Stations") or []
        print(f"{key:21s}: {len(stations)}", flush=True)
        sources.append((key, stations))

    if failed_sources:
        print(
            f"ERROR: Failed to fetch {len(failed_sources)} TDX source(s): {', '.join(failed_sources)}. "
            "Aborting to avoid silently dropping cities/regions.",
            file=sys.stderr,
        )
        sys.exit(1)

    empty_major = [k for k, st in sources if k in MAJOR_CITIES and len(st) == 0]
    if empty_major:
        print(
            f"ERROR: Major city returned 0 stations ({', '.join(empty_major)}), aborting to protect existing dataset.",
            file=sys.stderr,
        )
        sys.exit(1)

    raw_total = sum(len(st) for _, st in sources)
    if raw_total < 2000:
        print(f"ERROR: Too few stations fetched ({raw_total}), aborting to protect existing dataset.", file=sys.stderr)
        sys.exit(1)

    tcmsv_entrances = load_tcmsv_entrances()

    out = []
    seen = set()
    enriched = 0
    for source_key, lst in sources:
        for s in lst:
            lat, lon = s.get("PositionLat"), s.get("PositionLon")
            if not lat or not lon:
                continue
            lat, lon = float(lat), float(lon)
            if lat > 100 and lon < 30:
                lat, lon = lon, lat
            if not (21.5 <= lat <= 26.5 and 118 <= lon <= 123):
                continue

            pr = (s.get("ParkingRate") or "").strip()
            if "不對外開放" in pr or "無臨停" in pr:
                continue

            cr = (s.get("ChargingRate") or "").strip()
            min_kwh, max_kwh, min_min, max_min, zero_free, is_offpeak = parse_rate(cr)
            if min_kwh is None and min_min is None and not zero_free:
                continue

            name = ((s.get("StationName") or {}).get("Zh_tw") or "").strip()
            if not name:
                continue

            has_entrance = False
            if source_key in ("Taipei", "Rail_TRTC"):
                nn = norm(name)
                best, best_d = None, 999999.0
                for tn, rlat, rlon, ents in tcmsv_entrances:
                    d = haversine_m(lat, lon, rlat, rlon)
                    name_hit = nn and tn and len(tn) >= 3 and (nn in tn or tn in nn)
                    if (name_hit and d <= 300.0) or d <= 100.0:
                        if d < best_d:
                            best_d, best = d, ents[0]
                if best:
                    lat, lon = best
                    has_entrance = True
                    enriched += 1

            dedup_key = (norm(name), round(lat, 3), round(lon, 3))
            if dedup_key in seen:
                continue
            seen.add(dedup_key)

            has_dc = any(c.get("Power") == 2 for c in (s.get("Connectors") or []))
            rec = {
                "id": s.get("StationID") or f"{source_key}_{len(out)}",
                "n": name,
                "lat": round(lat, 6),
                "lon": round(lon, 6),
            }
            if min_kwh is not None:
                rec["kwh"] = min_kwh
                if max_kwh is not None and max_kwh > min_kwh:
                    rec["mkwh"] = max_kwh
            if min_min is not None:
                rec["min"] = min_min
                if max_min is not None and max_min > min_min:
                    rec["mmin"] = max_min
            if zero_free and min_kwh is None and min_min is None:
                rec["free"] = True
            if is_offpeak:
                rec["op"] = True
            if has_dc:
                rec["dc"] = True
            if has_entrance:
                rec["ent"] = True
            out.append(rec)

    if len(out) < 1500:
        print(f"ERROR: Parsed count suspiciously low ({len(out)}), aborting.", file=sys.stderr)
        sys.exit(1)

    payload = json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with open("tw_cheap_ev.json", "wb") as f:
        f.write(payload)

    cheap_count = sum(
        1
        for r in out
        if (r.get("kwh") is not None and r["kwh"] <= 8.0)
        or (r.get("min") is not None and r["min"] <= 0.9)
    )
    manifest = {
        "updated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "count": len(out),
        "cheap_count": cheap_count,
        "entrance_enriched": enriched,
        "sha256": hashlib.sha256(payload).hexdigest(),
        "data_url": "https://raw.githubusercontent.com/rony36/tesla-speed-data/main/tw_cheap_ev.json",
    }
    with open("manifest.json", "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    print(f"DONE: {len(out)} stations ({len(payload)} bytes), cheap={cheap_count}, ent={enriched}")


if __name__ == "__main__":
    main()
