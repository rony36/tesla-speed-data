#!/usr/bin/env python3
"""Fast live probe comparing TDX Road Event v1, Freeway TISVCLOUD, and PBS."""

from __future__ import annotations

import gzip
import json
import os
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter

SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE


def http_get(url: str, headers: dict[str, str] | None = None, timeout: int = 12) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": "TeslaSpeedAlert-Probe/1.0", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip" or url.endswith(".gz"):
                try:
                    raw = gzip.decompress(raw)
                except Exception:
                    pass
            return resp.status, raw
    except urllib.error.HTTPError as e:
        return e.code, e.read()[:400]
    except Exception as e:
        return -1, repr(e).encode("utf-8")


def get_tdx_token() -> str | None:
    cid = os.environ.get("TDX_CLIENT_ID", "").strip()
    csec = os.environ.get("TDX_CLIENT_SECRET", "").strip()
    if not cid or not csec:
        print("TDX credentials missing")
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


def main() -> None:
    # 1. Quick 5s connectivity diagnostic for TISVCLOUD & PBS
    print("=== QUICK CONNECTIVITY CHECK (5s timeout from GitHub Actions US IP) ===")
    for name, url in [
        ("TISVCLOUD LiveEvents", "https://tisvcloud.freeway.gov.tw/history/motc20/LiveEvents.xml"),
        ("PBS opendata", "https://rtr.pbs.gov.tw/NMP103_PbsWS/resources/roadData/opendata"),
        ("PBS od.moi", "https://od.moi.gov.tw/MOI/v1/pbs"),
    ]:
        st, body = http_get(url, timeout=5)
        print(f"  {name}: status={st} detail={body[:160].decode('utf-8', 'ignore')}")

    # 2. Fetch openfun skill.md for TDX Road Event v1 to get exact paths
    print("\n=== TDX ROAD EVENT v1 DOCS ===")
    st, md_bytes = http_get("https://data.openfun.tw/datasets/tw.transportdata.tdx~api~road-event~v1/skill.md", timeout=12)
    print(f"openfun road-event skill.md -> status={st}, bytes={len(md_bytes)}")
    discovered: list[str] = []
    if st == 200:
        md = md_bytes.decode("utf-8", "ignore")
        for line in md.splitlines():
            if "/v1/" in line or "/v2/" in line:
                print("  DOC:", line[:160])
        discovered = sorted(set(re.findall(r"/v[12]/[A-Za-z0-9/_{}-]+", md)))
        print("  Extracted paths:", discovered)

    # Also check openfun knowledge for PBS if it exists
    st_pbs, pbs_md = http_get("https://data.openfun.tw/datasets/tw.gov.moi.pbs~api~realtime/knowledge.md", timeout=8)
    if st_pbs == 200:
        print("\n=== PBS DOCS ===", pbs_md[:500].decode("utf-8", "ignore"))

    # 3. Query TDX Road Event & Traffic live endpoints!
    print("\n=== TDX LIVE QUERIES ===")
    token = get_tdx_token()
    if not token:
        return
    hdrs = {"Authorization": f"Bearer {token}", "Accept-Encoding": "gzip"}

    candidate_paths = [p for p in discovered if "{" not in p] + [
        "/v1/Road/Traffic/Live/Event/Freeway",
        "/v1/Road/Traffic/Live/Event/Highway",
        "/v2/Road/Traffic/Live/News/Freeway",
        "/v2/Road/Traffic/Live/News/Highway",
        "/v1/Road/Event/Freeway",
        "/v1/Road/Event/Highway",
        "/v1/Road/Event/Live/Freeway",
        "/v1/Road/Event/Live/Highway",
    ]
    seen = set()
    for p in candidate_paths:
        if p in seen:
            continue
        seen.add(p)
        url = f"https://tdx.transportdata.tw/api/basic{p}?%24format=JSON"
        st, body = http_get(url, headers=hdrs, timeout=15)
        print(f"\nGET {p} -> status={st}, bytes={len(body)}")
        if st == 200:
            try:
                data = json.loads(body.decode("utf-8"))
                if isinstance(data, dict):
                    print("  Top keys:", list(data.keys()))
                    for k, v in data.items():
                        if isinstance(v, list):
                            print(f"  List '{k}' count={len(v)}")
                            if v and isinstance(v[0], dict):
                                print("  Item keys:", list(v[0].keys()))
                                # check lat/lon / Position presence
                                has_geo = sum(1 for x in v if "Geometry" in x or "Position" in x or "Location" in x or "StartPosition" in x)
                                print(f"  Items with geo field: {has_geo}/{len(v)}")
                                for s in v[:4]:
                                    print("   SAMPLE:", json.dumps(s, ensure_ascii=False)[:500])
                elif isinstance(data, list):
                    print(f"  List len={len(data)}")
                    for s in data[:3]:
                        print("   SAMPLE:", json.dumps(s, ensure_ascii=False)[:500])
            except Exception as e:
                print("  Parse err:", e)
        else:
            print("  Body:", body[:160].decode("utf-8", "ignore"))


if __name__ == "__main__":
    main()
