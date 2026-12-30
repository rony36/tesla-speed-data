#!/usr/bin/env python3
"""One-shot live probe comparing Taiwan's 3 freeway incident data sources:
1. Freeway Bureau TISVCLOUD (tisvcloud.freeway.gov.tw)
2. TDX Road Event API (tdx.transportdata.tw)
3. Police Broadcasting Service PBS (data.gov.tw / od.moi.gov.tw)
"""

from __future__ import annotations

import gzip
import io
import json
import os
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter


SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE


def http_get(url: str, headers: dict[str, str] | None = None, timeout: int = 20) -> tuple[int, bytes, dict]:
    req = urllib.request.Request(url, headers={"User-Agent": "TeslaSpeedAlert-Probe/1.0", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip" or url.endswith(".gz"):
                try:
                    raw = gzip.decompress(raw)
                except Exception:
                    pass
            return resp.status, raw, dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read()[:400], {}
    except Exception as e:
        return -1, str(e).encode("utf-8"), {}


def probe_tisvcloud() -> None:
    print("=" * 70)
    print("SOURCE 1: 高公局 TISVCLOUD (tisvcloud.freeway.gov.tw)")
    print("=" * 70)
    # 1a. Check directory listing of motc20 and xml/
    for idx_url in [
        "https://tisvcloud.freeway.gov.tw/history/motc20/",
        "https://tisvcloud.freeway.gov.tw/xml/motc20/",
        "https://tisvcloud.freeway.gov.tw/history/motc20/News/",
    ]:
        st, body, _ = http_get(idx_url, timeout=12)
        if st == 200:
            links = re.findall(r'href="([^"]+)"', body.decode("utf-8", "ignore"))
            interesting = [l for l in links if any(k in l.lower() for k in ("event", "news", "cms", "traffic", "incident", "xml"))]
            print(f"DIR {idx_url} -> 200, sample links: {interesting[:20]}")
        else:
            print(f"DIR {idx_url} -> {st}")

    # 1b. Try direct live XML endpoints
    for url in [
        "https://tisvcloud.freeway.gov.tw/history/motc20/LiveEvents.xml",
        "https://tisvcloud.freeway.gov.tw/history/motc20/News.xml",
        "https://tisvcloud.freeway.gov.tw/history/motc20/CMSLive.xml",
        "https://tisvcloud.freeway.gov.tw/history/motc20/LiveTraffic.xml",
        "https://tisvcloud.freeway.gov.tw/xml/motc20/News.xml.gz",
    ]:
        st, body, _ = http_get(url, timeout=15)
        print(f"GET {url} -> status={st}, bytes={len(body)}")
        if st == 200 and len(body) > 50:
            text = body.decode("utf-8", "ignore")
            print("  Head:", text[:500].replace("\n", " "))
            try:
                root = ET.fromstring(body)
                # strip namespaces
                def local(tag: str) -> str:
                    return tag.split("}")[-1] if "}" in tag else tag
                children = list(root)
                print("  Root:", local(root.tag), "children:", [(local(c.tag), len(list(c))) for c in children])
                # Find list node with most entries
                for c in children:
                    sub = list(c)
                    if sub:
                        print(f"  Container <{local(c.tag)}> count={len(sub)}, first item tags={[local(x.tag) for x in list(sub[0])]}")
                        for item in sub[:3]:
                            kv = {local(x.tag): (x.text or "").strip()[:80] for x in list(item)}
                            print("   SAMPLE:", json.dumps(kv, ensure_ascii=False))
            except Exception as e:
                print("  XML parse err:", e)


def get_tdx_token() -> str | None:
    cid = os.environ.get("TDX_CLIENT_ID", "").strip()
    csec = os.environ.get("TDX_CLIENT_SECRET", "").strip()
    if not cid or not csec:
        print("TDX credentials missing in env")
        return None
    data = urllib.parse.urlencode({
        "grant_type": "client_credentials",
        "client_id": cid,
        "client_secret": csec,
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://tdx.transportdata.tw/auth/realms/TDXConnect/protocol/openid-connect/token",
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    with urllib.request.urlopen(req, timeout=15, context=SSL_CTX) as resp:
        return json.loads(resp.read().decode("utf-8")).get("access_token")


def probe_tdx() -> None:
    print("\n" + "=" * 70)
    print("SOURCE 2: TDX Road Event / Freeway Traffic API")
    print("=" * 70)
    # 2a. Inspect Swagger for Road Event API (60abfa19-ffe3-4eef-a4b1-0539435dfca9)
    #     and Traffic API (7f07d940-91a4-495d-9465-1c9df89d709c)
    discovered_paths: list[str] = []
    for sw_name, sw_id in [
        ("RoadEvent", "60abfa19-ffe3-4eef-a4b1-0539435dfca9"),
        ("Traffic", "7f07d940-91a4-495d-9465-1c9df89d709c"),
    ]:
        sw_url = f"https://tdx.transportdata.tw/backend/api/File/Swagger/V.3/{sw_id}"
        st, body, _ = http_get(sw_url, timeout=15)
        print(f"Swagger {sw_name} -> {st} ({len(body)} bytes)")
        if st == 200:
            try:
                spec = json.loads(body.decode("utf-8"))
                paths = list(spec.get("paths", {}).keys())
                fw_paths = [p for p in paths if any(k in p.lower() for k in ("freeway", "highway", "event", "news", "incident"))]
                print(f"  Relevant paths ({len(fw_paths)}/{len(paths)}):")
                for p in fw_paths[:20]:
                    print("   ", p)
                    if "{" not in p and any(k in p.lower() for k in ("freeway", "highway")) and any(k in p.lower() for k in ("event", "news", "incident")):
                        discovered_paths.append(p)
            except Exception as e:
                print("  Swagger parse err:", e)

    token = get_tdx_token()
    if not token:
        return
    hdrs = {"Authorization": f"Bearer {token}", "Accept-Encoding": "gzip"}

    # Try discovered paths (deduplicated)
    seen = set()
    for p in discovered_paths:
        if p in seen:
            continue
        seen.add(p)
        url = f"https://tdx.transportdata.tw/api/basic{p}?%24format=JSON"
        st, body, _ = http_get(url, headers=hdrs, timeout=20)
        print(f"\nGET {url} -> status={st}, bytes={len(body)}")
        if st == 200:
            try:
                data = json.loads(body.decode("utf-8"))
                if isinstance(data, dict):
                    print("  Top keys:", list(data.keys()))
                    for k, v in data.items():
                        if isinstance(v, list):
                            print(f"  List '{k}' count={len(v)}")
                            if v:
                                print("  Item keys:", list(v[0].keys()) if isinstance(v[0], dict) else type(v[0]))
                                # Summarize categories if present
                                cats = Counter()
                                for item in v:
                                    if isinstance(item, dict):
                                        cats[str(item.get("EventType") or item.get("NewsCategory") or item.get("EventClass") or item.get("SubEventType") or "?")] += 1
                                print("  Categories:", dict(cats.most_common(10)))
                                for s in v[:3]:
                                    print("   SAMPLE:", json.dumps(s, ensure_ascii=False)[:420])
                elif isinstance(data, list):
                    print(f"  List len={len(data)}")
                    if data:
                        print("   SAMPLE:", json.dumps(data[0], ensure_ascii=False)[:420])
            except Exception as e:
                print("  JSON parse err:", e)


def probe_pbs() -> None:
    print("\n" + "=" * 70)
    print("SOURCE 3: 警廣即時路況 (PBS Open Data)")
    print("=" * 70)
    # Check data.gov.tw dataset 15221 metadata first
    st, body, _ = http_get("https://data.gov.tw/api/v2/rest/dataset/15221", timeout=15)
    print(f"data.gov.tw dataset/15221 -> {st}, bytes={len(body)}")
    candidate_urls = [
        "https://od.moi.gov.tw/MOI/v1/pbs",
        "https://rtr.pbs.gov.tw/pbsmgt/RoadAll",
    ]
    if st == 200:
        try:
            meta = json.loads(body.decode("utf-8"))
            res = meta.get("result", {})
            print("  Title:", res.get("title"))
            for d in res.get("distribution", []):
                dl = d.get("resourceDownloadUrl") or ""
                print("  Dist:", d.get("resourceDescription"), d.get("format"), dl)
                if dl:
                    candidate_urls.insert(0, dl)
        except Exception as e:
            print("  Meta parse err:", e)

    for url in candidate_urls:
        st, body, _ = http_get(url, timeout=15)
        print(f"\nGET {url} -> status={st}, bytes={len(body)}")
        if st == 200 and len(body) > 50:
            try:
                data = json.loads(body.decode("utf-8"))
                items = data if isinstance(data, list) else (data.get("result", {}).get("records") or data.get("records") or data.get("data") or [])
                if isinstance(data, dict) and not items:
                    print("  Top keys:", list(data.keys()))
                print(f"  Total items: {len(items)}")
                if items and isinstance(items[0], dict):
                    print("  Item keys:", list(items[0].keys()))
                    roadtypes = Counter(str(x.get("roadtype") or x.get("type") or "?") for x in items)
                    print("  roadtype counts:", dict(roadtypes.most_common(10)))
                    has_xy = sum(1 for x in items if x.get("x1") and x.get("y1"))
                    fw = [x for x in items if any(k in str(x) for k in ("國道", "國1", "國3", "國5", "五楊"))]
                    fw_xy = sum(1 for x in fw if x.get("x1") and x.get("y1"))
                    print(f"  With x1/y1: {has_xy}/{len(items)} | Freeway mentions: {len(fw)} (with xy: {fw_xy})")
                    for s in (fw[:3] or items[:3]):
                        print("   SAMPLE:", json.dumps(s, ensure_ascii=False)[:420])
                break
            except Exception as e:
                print("  JSON parse err:", e, "head:", body[:200])


if __name__ == "__main__":
    probe_tisvcloud()
    probe_tdx()
    probe_pbs()
