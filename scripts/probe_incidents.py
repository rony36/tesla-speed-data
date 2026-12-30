#!/usr/bin/env python3
"""Fetch actual live samples from TDX RoadEvent v1 (with rate-limit spacing)
and inspect openfun knowledge docs for PBS/TISVCLOUD schema comparison."""

from __future__ import annotations

import gzip
import json
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter

SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE


def http_get(url: str, headers: dict[str, str] | None = None, timeout: int = 15) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": "TeslaSpeedAlert-Probe/1.0", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                try:
                    raw = gzip.decompress(raw)
                except Exception:
                    pass
            return resp.status, raw
    except urllib.error.HTTPError as e:
        return e.code, e.read()[:400]
    except Exception as e:
        return -1, repr(e).encode("utf-8")


def get_tdx_token() -> str:
    data = urllib.parse.urlencode({
        "grant_type": "client_credentials",
        "client_id": os.environ["TDX_CLIENT_ID"].strip(),
        "client_secret": os.environ["TDX_CLIENT_SECRET"].strip(),
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://tdx.transportdata.tw/auth/realms/TDXConnect/protocol/openid-connect/token",
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    with urllib.request.urlopen(req, timeout=15, context=SSL_CTX) as resp:
        return json.loads(resp.read().decode("utf-8"))["access_token"]


def main() -> None:
    token = get_tdx_token()
    hdrs = {"Authorization": f"Bearer {token}", "Accept-Encoding": "gzip"}

    for path in [
        "/v1/Traffic/RoadEvent/LiveEvent/Freeway",
        "/v1/Traffic/RoadEvent/LiveEvent/Highway",
        "/v1/Traffic/RoadEvent/Event/Highway",
    ]:
        time.sleep(2.0)
        url = f"https://tdx.transportdata.tw/api/basic{path}?%24format=JSON"
        st, body = http_get(url, headers=hdrs, timeout=20)
        print(f"\n=== TDX GET {path} -> status={st}, bytes={len(body)} ===")
        if st != 200:
            print("  ERR:", body[:300].decode("utf-8", "ignore"))
            continue
        data = json.loads(body.decode("utf-8"))
        if isinstance(data, dict):
            print("  UpdateTime:", data.get("UpdateTime"), "TopKeys:", list(data.keys()))
            items = []
            for k, v in data.items():
                if isinstance(v, list):
                    items = v
                    print(f"  List '{k}' count={len(v)}")
                    break
        else:
            items = data
            print(f"  List len={len(items)}")

        if not items:
            continue
        print("  Item keys:", list(items[0].keys()))
        # Categorize by EventClass / EventType / Description keywords
        types = Counter()
        has_geo = 0
        accidents = []
        for it in items:
            etype = str(it.get("EventType") or it.get("EventClass") or it.get("EventTitle") or "?")
            types[etype] += 1
            if it.get("Geometry") or it.get("Position") or it.get("Positions") or it.get("Location"):
                has_geo += 1
            txt = json.dumps(it, ensure_ascii=False)
            if any(k in txt for k in ("事故", "車禍", "追撞", "散落物", "掉落", "故障", "翻車")):
                accidents.append(it)
        print(f"  Has geo field: {has_geo}/{len(items)} | EventType top: {dict(types.most_common(10))}")
        print(f"  Accident/hazard matches: {len(accidents)}")
        for s in (accidents[:5] or items[:4]):
            print("  SAMPLE:", json.dumps(s, ensure_ascii=False)[:650])

    # Also inspect TDX road-event knowledge.md
    st, kb = http_get("https://data.openfun.tw/datasets/tw.transportdata.tdx~api~road-event~v1/knowledge.md", timeout=10)
    if st == 200:
        print("\n=== TDX ROAD EVENT KNOWLEDGE SUMMARY ===")
        for line in kb.decode("utf-8", "ignore").splitlines():
            if any(k in line for k in ("更新", "欄位", "Event", "Geo", "座標", "注意", "限制", "來源")):
                print(" ", line[:160])


if __name__ == "__main__":
    main()
