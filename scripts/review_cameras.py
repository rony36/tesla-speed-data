#!/usr/bin/env python3
"""Stateful camera review ledger & workflow manager for tesla-speed-data.

Maintains `review/camera_reviews.jsonl` (1 sorted JSON line per camera ID) so we
always know:
  - which cameras have been verified on each dimension (`is_highway`, `freeway_km`,
    `osm`, `streetview`)
  - which cameras are unreviewed (including newly added upstream cameras)
  - which previously verified cameras became `stale` because upstream changed
    coordinates (>10m), bearing, speed limit, or `is_highway`
  - which cameras were flagged `needs_human` for manual sign-off

Public-repo hygiene:
  - NEVER writes Street View images or raw Google Maps API payloads into the
    ledger; only compact review statuses/timestamps live in Git.
  - Local scratch artifacts belong under `review/local_cache/` (gitignored).
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CAMERAS_FILE = ROOT / "tw_speed_cameras.json"
REVIEW_DIR = ROOT / "review"
LEDGER_FILE = REVIEW_DIR / "camera_reviews.jsonl"
DEFAULT_REPORT = REVIEW_DIR / "pending_report.md"

STAGES = ("is_highway", "freeway_km", "osm", "geom", "streetview", "drive")
EVIDENCE_LEVELS = ("L0", "L1", "L2", "L3", "L4")
EVIDENCE_RANK = {lvl: idx for idx, lvl in enumerate(EVIDENCE_LEVELS)}
VALID_STATUSES = {"verified", "needs_human", "stale", "skipped"}
COORD_STALE_M = 10.0
RENAME_RADIUS_M = 25.0

STATUS_PRIORITY = {
    "stale": 0,
    "needs_human": 1,
    "unreviewed": 2,
    "skipped": 3,
    "verified": 4,
}


def today_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371000.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = (
        math.sin(dp / 2.0) ** 2
        + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    )
    return 2.0 * r * math.asin(min(1.0, math.sqrt(a)))


def gsv_url(lat: float, lng: float, heading: float | None = None) -> str:
    base = f"https://www.google.com/maps/@?api=1&map_action=pano&viewpoint={lat:.6f},{lng:.6f}"
    if heading is not None:
        base += f"&heading={heading:.0f}"
    return base


def gmaps_url(lat: float, lng: float) -> str:
    return f"https://www.google.com/maps/search/?api=1&query={lat:.6f},{lng:.6f}"


def camera_snapshot(cam: dict) -> dict:
    return {
        "lat": round(float(cam["lat"]), 6),
        "lng": round(float(cam["lng"]), 6),
        "dir": cam.get("dir"),
        "limit": cam.get("limit"),
        "desc": cam.get("desc") or "",
        "src": cam.get("src") or "",
        "is_highway": cam.get("is_highway"),
    }


def load_cameras(path: Path = CAMERAS_FILE) -> dict[str, dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return {str(c["id"]): c for c in data}


def load_ledger(path: Path = LEDGER_FILE) -> dict[str, dict]:
    if not path.exists():
        return {}
    ledger: dict[str, dict] = {}
    for line_no, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{line_no}: invalid JSON: {exc}") from exc
        rec_id = str(rec["id"])
        ledger[rec_id] = rec
    return ledger


def save_ledger(ledger: dict[str, dict], path: Path = LEDGER_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".jsonl.tmp")
    lines = [
        json.dumps(ledger[cid], ensure_ascii=False, separators=(",", ":"))
        for cid in sorted(ledger.keys())
    ]
    tmp.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    tmp.replace(path)


def effective_status(rec: dict, stage: str) -> str:
    chk = (rec.get("checks") or {}).get(stage)
    if not chk:
        return "unreviewed"
    return str(chk.get("status") or "unreviewed")


def evidence_levels(rec: dict) -> tuple[str, str]:
    """Compute (pos_level, dir_level) in L0..L4 from verified checks.

    Position levels:
      L4 = real drive verified (`drive=verified`)
      L3 = Google Street View verified (`streetview=verified`)
      L2 = geometry-locked (`geom=verified` or `freeway_km=verified`, no osm/geom conflict)
      L1 = road-aligned (`osm=verified`, no geom conflict)
      L0 = unverified, flagged `needs_human`, or `stale`

    Direction levels:
      L4 = real drive verified (`drive=verified`)
      L3 = Google Street View verified (`streetview=verified`)
      L2 = official km-post bearing verified (`freeway_km=verified`) OR
           road-aligned bidirectional fail-safe (`osm=verified` and `dir is None`)
      L1 = road-aligned directed (`osm=verified` and `dir is not None`; 180° flip not yet checked)
      L0 = unverified, flagged `needs_human`, or `stale`
    """
    st_drive = effective_status(rec, "drive")
    st_gsv = effective_status(rec, "streetview")
    st_geom = effective_status(rec, "geom")
    st_fwy = effective_status(rec, "freeway_km")
    st_osm = effective_status(rec, "osm")
    has_conflict = st_osm in {"needs_human", "stale"} or st_geom in {"needs_human", "stale"}

    if st_drive == "verified":
        pos = "L4"
    elif st_gsv == "verified":
        pos = "L3"
    elif not has_conflict and (st_geom == "verified" or st_fwy == "verified"):
        pos = "L2"
    elif not has_conflict and st_osm == "verified":
        pos = "L1"
    else:
        pos = "L0"

    cam_dir = (rec.get("snapshot") or {}).get("dir")
    if st_drive == "verified":
        direc = "L4"
    elif st_gsv == "verified":
        direc = "L3"
    elif st_fwy == "verified":
        direc = "L2"
    elif not has_conflict and st_osm == "verified":
        direc = "L2" if cam_dir is None else "L1"
    else:
        direc = "L0"

    return pos, direc


def stage_applies(rec: dict, stage: str) -> bool:
    cam_type = rec.get("type")
    snap = rec.get("snapshot") or {}
    if stage == "is_highway":
        return cam_type == "fixed"
    if stage == "freeway_km":
        return cam_type == "fixed" and snap.get("src") == "gov.tw:13940"
    if stage == "geom":
        return cam_type == "fixed" and "geom" in (rec.get("checks") or {})
    if stage in {"osm", "streetview", "drive"}:
        return cam_type == "fixed"
    return True


def detect_snapshot_changes(old: dict, new: dict) -> list[tuple[str, str]]:
    changes: list[tuple[str, str]] = []
    dist = haversine_m(old["lat"], old["lng"], new["lat"], new["lng"])
    if dist > COORD_STALE_M:
        changes.append(("coord", f"moved_{dist:.1f}m"))
    if old.get("dir") != new.get("dir"):
        changes.append(("dir", f"{old.get('dir')}->{new.get('dir')}"))
    if old.get("limit") != new.get("limit"):
        changes.append(("limit", f"{old.get('limit')}->{new.get('limit')}"))
    if old.get("is_highway") != new.get("is_highway"):
        changes.append(("is_highway", f"{old.get('is_highway')}->{new.get('is_highway')}"))
    if old.get("desc") != new.get("desc"):
        changes.append(("desc", "desc_changed"))
    return changes


def invalidate_checks(rec: dict, changes: list[tuple[str, str]], date_str: str) -> list[str]:
    checks = rec.setdefault("checks", {})
    change_kinds = {k for k, _ in changes}
    reason_map = {k: v for k, v in changes}
    staled: list[str] = []

    affected_by_stage = {
        "is_highway": {"limit", "is_highway", "coord"},
        "freeway_km": {"coord", "dir"},
        "osm": {"coord", "desc"},
        "geom": {"coord", "desc"},
        "streetview": {"coord", "dir"},
        "drive": {"coord", "dir", "limit"},
    }

    for stage, triggers in affected_by_stage.items():
        chk = checks.get(stage)
        if not chk or chk.get("status") != "verified":
            continue
        hit = sorted(change_kinds & triggers)
        if hit:
            chk["status"] = "stale"
            chk["stale_at"] = date_str
            chk["stale_reason"] = ",".join(f"{k}:{reason_map[k]}" for k in hit)
            staled.append(stage)
    return staled


def cmd_sync(args: argparse.Namespace) -> int:
    cameras = load_cameras()
    ledger = load_ledger()
    date_str = today_iso()

    added: list[str] = []
    reactivated: list[str] = []
    orphaned: list[str] = []
    changed_recs: list[tuple[str, list[tuple[str, str]], list[str]]] = []

    for cid, cam in sorted(cameras.items()):
        snap = camera_snapshot(cam)
        if cid not in ledger:
            ledger[cid] = {
                "id": cid,
                "type": cam["type"],
                "city": cam.get("city") or "",
                "lifecycle": "active",
                "first_seen": date_str,
                "snapshot": snap,
                "checks": {},
            }
            added.append(cid)
            continue

        rec = ledger[cid]
        if rec.get("lifecycle") != "active":
            rec["lifecycle"] = "active"
            rec.pop("orphaned_at", None)
            reactivated.append(cid)

        rec["type"] = cam["type"]
        rec["city"] = cam.get("city") or ""
        changes = detect_snapshot_changes(rec["snapshot"], snap)
        if changes:
            staled = invalidate_checks(rec, changes, date_str)
            rec["snapshot"] = snap
            changed_recs.append((cid, changes, staled))

    for cid, rec in sorted(ledger.items()):
        if cid not in cameras and rec.get("lifecycle") == "active":
            rec["lifecycle"] = "orphaned"
            rec["orphaned_at"] = date_str
            orphaned.append(cid)

    # Detect possible ID renames: newly added active camera within 25m of an orphaned same-type camera
    rename_candidates: list[tuple[str, str, float]] = []
    orphaned_pool = [
        rec for rec in ledger.values() if rec.get("lifecycle") == "orphaned"
    ]
    for cid in added:
        new_rec = ledger[cid]
        ns = new_rec["snapshot"]
        best: tuple[str, float] | None = None
        for old_rec in orphaned_pool:
            if old_rec.get("type") != new_rec.get("type"):
                continue
            os = old_rec["snapshot"]
            d = haversine_m(ns["lat"], ns["lng"], os["lat"], os["lng"])
            if d <= RENAME_RADIUS_M and (best is None or d < best[1]):
                best = (old_rec["id"], d)
        if best is not None:
            rename_candidates.append((best[0], cid, best[1]))

    print(
        f"Sync summary ({'WRITE' if args.write else 'DRY-RUN'}): "
        f"active={len(cameras)}, added={len(added)}, reactivated={len(reactivated)}, "
        f"orphaned={len(orphaned)}, changed={len(changed_recs)}"
    )
    if changed_recs:
        print("Changed cameras:")
        for cid, changes, staled in changed_recs[:30]:
            rec = ledger[cid]
            chg_str = ", ".join(f"{k}={v}" for k, v in changes)
            stale_str = f" -> stale[{','.join(staled)}]" if staled else ""
            print(
                f"  - {cid} ({rec['city']} {rec['snapshot']['desc']}): "
                f"{chg_str}{stale_str}"
            )
        if len(changed_recs) > 30:
            print(f"  ... and {len(changed_recs) - 30} more")

    if rename_candidates:
        print(f"Possible ID renames (within {RENAME_RADIUS_M:.0f}m):")
        for old_id, new_id, dist in rename_candidates[:20]:
            print(
                f"  - {old_id} -> {new_id} ({dist:.1f}m): "
                f"run `review_cameras.py inherit --from-id {old_id} --to-id {new_id}`"
            )

    if args.write:
        save_ledger(ledger)
        print(f"Saved {len(ledger)} records to {LEDGER_FILE.relative_to(ROOT)}")
    else:
        print("(Dry run only; pass --write to save changes.)")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    ledger = load_ledger()
    if not ledger:
        print("No review ledger yet. Run `review_cameras.py sync --write` first.")
        return 1

    active = [r for r in ledger.values() if r.get("lifecycle") == "active"]
    orphaned = [r for r in ledger.values() if r.get("lifecycle") == "orphaned"]
    by_type = Counter(r["type"] for r in active)

    print(
        f"Ledger: {LEDGER_FILE.relative_to(ROOT)} | "
        f"active={len(active)} ({', '.join(f'{k}={by_type[k]}' for k in ('fixed','section','red_light','tech'))}) | "
        f"orphaned={len(orphaned)}"
    )

    if args.type != "all":
        scoped = [r for r in active if r["type"] == args.type]
    else:
        scoped = active

    print(f"\nStage progress (type={args.type}, n={len(scoped)}):")
    print(
        f"  {'stage':<12} {'applicable':>10} {'verified':>9} {'needs_human':>12} "
        f"{'stale':>7} {'skipped':>8} {'unreviewed':>11} {'done%':>7}"
    )
    for stage in STAGES:
        app_recs = [r for r in scoped if stage_applies(r, stage)]
        counts = Counter(effective_status(r, stage) for r in app_recs)
        total = len(app_recs)
        done = counts["verified"] + counts["skipped"]
        pct = (100.0 * done / total) if total else 0.0
        print(
            f"  {stage:<12} {total:>10} {counts['verified']:>9} {counts['needs_human']:>12} "
            f"{counts['stale']:>7} {counts['skipped']:>8} {counts['unreviewed']:>11} {pct:>6.1f}%"
        )

    pos_counts: Counter = Counter()
    dir_counts: Counter = Counter()
    for r in scoped:
        pl, dl = evidence_levels(r)
        pos_counts[pl] += 1
        dir_counts[dl] += 1
    print(f"\nEvidence levels (type={args.type}, n={len(scoped)}):")
    print(
        "  pos_level : "
        + " | ".join(f"{lvl}={pos_counts[lvl]}" for lvl in EVIDENCE_LEVELS)
    )
    print(
        "  dir_level : "
        + " | ".join(f"{lvl}={dir_counts[lvl]}" for lvl in EVIDENCE_LEVELS)
    )

    if args.by_city:
        stage = args.stage
        city_stats: dict[str, Counter] = defaultdict(Counter)
        for r in scoped:
            if not stage_applies(r, stage):
                continue
            city_stats[r.get("city") or "(unknown)"][effective_status(r, stage)] += 1
        print(f"\nBy city for stage={stage}:")
        print(
            f"  {'city':<10} {'total':>6} {'verified':>9} {'needs_human':>12} "
            f"{'stale':>7} {'unreviewed':>11}"
        )
        rows = sorted(
            city_stats.items(),
            key=lambda kv: (
                -(kv[1]["stale"] + kv[1]["needs_human"] + kv[1]["unreviewed"]),
                kv[0],
            ),
        )
        for city, c in rows:
            tot = sum(c.values())
            print(
                f"  {city:<10} {tot:>6} {c['verified']:>9} {c['needs_human']:>12} "
                f"{c['stale']:>7} {c['unreviewed']:>11}"
            )
    return 0


def cmd_queue(args: argparse.Namespace) -> int:
    ledger = load_ledger()
    stage = args.stage
    wanted_statuses = (
        set(args.status.split(","))
        if args.status
        else {"stale", "needs_human", "unreviewed"}
    )
    max_pos_rank = EVIDENCE_RANK[args.max_pos_level] if args.max_pos_level else 99
    max_dir_rank = EVIDENCE_RANK[args.max_dir_level] if args.max_dir_level else 99

    items: list[tuple[int, int, int, str, str, str, dict]] = []
    for rec in ledger.values():
        if rec.get("lifecycle") != "active":
            continue
        if args.type != "all" and rec.get("type") != args.type:
            continue
        if not stage_applies(rec, stage):
            continue
        if args.city and rec.get("city") != args.city:
            continue
        if args.only_null_dir and rec["snapshot"].get("dir") is not None:
            continue
        if args.only_directed and rec["snapshot"].get("dir") is None:
            continue
        st = effective_status(rec, stage)
        if st not in wanted_statuses:
            continue
        pl, dl = evidence_levels(rec)
        if EVIDENCE_RANK[pl] > max_pos_rank or EVIDENCE_RANK[dl] > max_dir_rank:
            continue
        items.append((STATUS_PRIORITY.get(st, 9), EVIDENCE_RANK[pl], EVIDENCE_RANK[dl], st, pl, dl, rec))

    items.sort(
        key=lambda x: (
            x[0],
            min(x[1], x[2]),
            x[2],
            x[1],
            x[6].get("city") or "",
            x[6]["id"],
        )
    )

    total_matching = len(items)
    sliced = items[: args.limit] if args.limit > 0 else items

    if args.format == "json":
        out = [
            {
                "id": rec["id"],
                "status": st,
                "pos_level": pl,
                "dir_level": dl,
                "city": rec["city"],
                "type": rec["type"],
                **rec["snapshot"],
                "osm_axis_deg": ((rec.get("checks") or {}).get("osm") or {}).get("axis_deg"),
                "check": (rec.get("checks") or {}).get(stage),
                "gsv_url": gsv_url(
                    rec["snapshot"]["lat"],
                    rec["snapshot"]["lng"],
                    rec["snapshot"].get("dir"),
                ),
            }
            for _, _, _, st, pl, dl, rec in sliced
        ]
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.format == "md":
        print(
            f"# Review Queue — stage `{stage}` ({len(sliced)} / {total_matching} pending)\n"
        )
        print("| Status | Evid (pos/dir) | ID | City | Limit | Dir | Desc | Links |")
        print("|---|---|---|---|---:|---:|---|---|")
        for _, _, _, st, pl, dl, rec in sliced:
            s = rec["snapshot"]
            dir_s = "雙向" if s["dir"] is None else f"{s['dir']:.0f}°"
            links = (
                f"[街景]({gsv_url(s['lat'], s['lng'], s['dir'])}) · "
                f"[地圖]({gmaps_url(s['lat'], s['lng'])})"
            )
            desc = s["desc"].replace("|", "/")
            print(
                f"| `{st}` | `{pl}/{dl}` | `{rec['id']}` | {rec['city']} | {s['limit']} | "
                f"{dir_s} | {desc} | {links} |"
            )
        return 0

    print(
        f"Queue for stage={stage} (showing {len(sliced)} of {total_matching} pending):"
    )
    for _, _, _, st, pl, dl, rec in sliced:
        s = rec["snapshot"]
        dir_s = "null" if s["dir"] is None else f"{s['dir']:.0f}"
        extra = ""
        chk = (rec.get("checks") or {}).get(stage) or {}
        if chk.get("stale_reason"):
            extra = f" [stale: {chk['stale_reason']}]"
        elif chk.get("note"):
            extra = f" [{chk['note']}]"
        print(
            f"  [{st:<11}] {pl}/{dl} {rec['id']:<14} {rec['city']:<4} "
            f"L={str(s['limit']):<3} dir={dir_s:<4} {s['desc']}{extra}"
        )
    return 0


def cmd_mark(args: argparse.Namespace) -> int:
    ledger = load_ledger()
    stage = args.stage
    status = args.status
    date_str = args.at or today_iso()

    target_ids: list[str] = []
    if args.ids:
        target_ids.extend(x.strip() for x in args.ids.split(",") if x.strip())
    if args.ids_file:
        for line in Path(args.ids_file).read_text(encoding="utf-8").splitlines():
            cid = line.strip()
            if cid and not cid.startswith("#"):
                target_ids.append(cid)
    if args.all_applicable:
        for cid, rec in sorted(ledger.items()):
            if rec.get("lifecycle") != "active":
                continue
            if args.type != "all" and rec.get("type") != args.type:
                continue
            if stage_applies(rec, stage):
                if args.only_unreviewed and effective_status(rec, stage) != "unreviewed":
                    continue
                target_ids.append(cid)

    if not target_ids:
        print("No target IDs specified.", file=sys.stderr)
        return 1

    # Deduplicate preserving order
    seen: set[str] = set()
    unique_ids: list[str] = []
    for cid in target_ids:
        if cid not in seen:
            seen.add(cid)
            unique_ids.append(cid)

    missing = [cid for cid in unique_ids if cid not in ledger]
    if missing:
        print(
            f"Error: {len(missing)} IDs not found in ledger: {missing[:10]}",
            file=sys.stderr,
        )
        return 1

    for cid in unique_ids:
        rec = ledger[cid]
        checks = rec.setdefault("checks", {})
        entry: dict[str, object] = {"status": status, "at": date_str}
        if args.method:
            entry["method"] = args.method
        if args.confidence:
            entry["confidence"] = args.confidence
        if args.note:
            entry["note"] = args.note
        checks[stage] = entry

    save_ledger(ledger)
    print(
        f"Marked {len(unique_ids)} camera(s) as {stage}={status} "
        f"(method={args.method or '-'}, at={date_str})."
    )
    return 0


def cmd_inherit(args: argparse.Namespace) -> int:
    ledger = load_ledger()
    old_rec = ledger.get(args.from_id)
    new_rec = ledger.get(args.to_id)
    if not old_rec or not new_rec:
        print("Error: both --from-id and --to-id must exist in ledger.", file=sys.stderr)
        return 1

    os = old_rec["snapshot"]
    ns = new_rec["snapshot"]
    dist = haversine_m(os["lat"], os["lng"], ns["lat"], ns["lng"])
    if dist > RENAME_RADIUS_M and not args.force:
        print(
            f"Refusing inherit: distance is {dist:.1f}m (> {RENAME_RADIUS_M:.0f}m). "
            f"Pass --force to override.",
            file=sys.stderr,
        )
        return 1

    copied: list[str] = []
    new_checks = new_rec.setdefault("checks", {})
    for stage, chk in (old_rec.get("checks") or {}).items():
        if stage not in new_checks:
            new_checks[stage] = {**chk, "inherited_from": args.from_id}
            copied.append(stage)

    changes = detect_snapshot_changes(os, ns)
    staled = invalidate_checks(new_rec, changes, today_iso()) if changes else []

    save_ledger(ledger)
    print(
        f"Inherited {copied} from {args.from_id} -> {args.to_id} "
        f"(dist={dist:.1f}m, staled={staled})."
    )
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    ledger = load_ledger()
    stages = STAGES if args.stage == "all" else (args.stage,)
    lines = [
        f"# Pending Camera Review Report ({today_iso()})",
        "",
        "Only cameras marked `stale` or `needs_human` appear here.",
        "",
    ]
    total_flagged = 0
    for stage in stages:
        rows = []
        for rec in ledger.values():
            if rec.get("lifecycle") != "active":
                continue
            if args.type != "all" and rec.get("type") != args.type:
                continue
            if not stage_applies(rec, stage):
                continue
            st = effective_status(rec, stage)
            if st in {"stale", "needs_human"}:
                rows.append((STATUS_PRIORITY[st], st, rec))
        rows.sort(key=lambda x: (x[0], x[2].get("city") or "", x[2]["id"]))
        total_flagged += len(rows)
        lines.append(f"## Stage: `{stage}` ({len(rows)} flagged)")
        lines.append("")
        if not rows:
            lines.append("_None._")
            lines.append("")
            continue
        lines.append("| Status | ID | City | Limit | Dir | Desc | Reason / Note | Links |")
        lines.append("|---|---|---|---:|---:|---|---|---|")
        for _, st, rec in rows:
            s = rec["snapshot"]
            chk = (rec.get("checks") or {}).get(stage) or {}
            reason = chk.get("stale_reason") or chk.get("note") or ""
            dir_s = "雙向" if s["dir"] is None else f"{s['dir']:.0f}°"
            links = (
                f"[街景]({gsv_url(s['lat'], s['lng'], s['dir'])}) · "
                f"[地圖]({gmaps_url(s['lat'], s['lng'])})"
            )
            desc = s["desc"].replace("|", "/")
            reason = str(reason).replace("|", "/")
            lines.append(
                f"| `{st}` | `{rec['id']}` | {rec['city']} | {s['limit']} | "
                f"{dir_s} | {desc} | {reason} | {links} |"
            )
        lines.append("")

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"Wrote {out_path} ({total_flagged} flagged item(s)).")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Camera review ledger & workflow CLI")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_sync = sub.add_parser("sync", help="Sync tw_speed_cameras.json into review ledger")
    p_sync.add_argument("--write", action="store_true", help="Write changes to ledger")
    p_sync.set_defaults(func=cmd_sync)

    p_status = sub.add_parser("status", help="Show review progress dashboard")
    p_status.add_argument(
        "--type",
        default="fixed",
        choices=["fixed", "section", "red_light", "tech", "all"],
    )
    p_status.add_argument("--by-city", action="store_true")
    p_status.add_argument("--stage", default="osm", choices=list(STAGES))
    p_status.set_defaults(func=cmd_status)

    p_queue = sub.add_parser("queue", help="List prioritized cameras needing review")
    p_queue.add_argument("--stage", required=True, choices=list(STAGES))
    p_queue.add_argument(
        "--type",
        default="fixed",
        choices=["fixed", "section", "red_light", "tech", "all"],
    )
    p_queue.add_argument("--city", default="")
    p_queue.add_argument("--status", default="", help="Comma-separated status filter")
    p_queue.add_argument("--only-null-dir", action="store_true")
    p_queue.add_argument("--only-directed", action="store_true")
    p_queue.add_argument(
        "--max-pos-level",
        default="",
        choices=["", *EVIDENCE_LEVELS],
        help="Only include cameras with pos_level <= this level",
    )
    p_queue.add_argument(
        "--max-dir-level",
        default="",
        choices=["", *EVIDENCE_LEVELS],
        help="Only include cameras with dir_level <= this level",
    )
    p_queue.add_argument("--limit", type=int, default=30)
    p_queue.add_argument("--format", default="table", choices=["table", "md", "json"])
    p_queue.set_defaults(func=cmd_queue)

    p_mark = sub.add_parser("mark", help="Record review status for camera IDs")
    p_mark.add_argument("--stage", required=True, choices=list(STAGES))
    p_mark.add_argument("--status", required=True, choices=sorted(VALID_STATUSES))
    p_mark.add_argument("--ids", default="", help="Comma-separated camera IDs")
    p_mark.add_argument("--ids-file", default="", help="File with one camera ID per line")
    p_mark.add_argument(
        "--all-applicable",
        action="store_true",
        help="Mark all active cameras applicable to --stage",
    )
    p_mark.add_argument(
        "--only-unreviewed",
        action="store_true",
        help="With --all-applicable, only mark currently unreviewed items",
    )
    p_mark.add_argument(
        "--type",
        default="fixed",
        choices=["fixed", "section", "red_light", "tech", "all"],
    )
    p_mark.add_argument("--method", default="")
    p_mark.add_argument("--confidence", default="")
    p_mark.add_argument("--note", default="")
    p_mark.add_argument("--at", default="", help="YYYY-MM-DD override")
    p_mark.set_defaults(func=cmd_mark)

    p_inh = sub.add_parser("inherit", help="Inherit checks across an upstream ID rename")
    p_inh.add_argument("--from-id", required=True)
    p_inh.add_argument("--to-id", required=True)
    p_inh.add_argument("--force", action="store_true")
    p_inh.set_defaults(func=cmd_inherit)

    p_rep = sub.add_parser("report", help="Generate Markdown report of flagged items")
    p_rep.add_argument("--stage", default="all", choices=["all", *STAGES])
    p_rep.add_argument(
        "--type",
        default="fixed",
        choices=["fixed", "section", "red_light", "tech", "all"],
    )
    p_rep.add_argument("--out", default=str(DEFAULT_REPORT))
    p_rep.set_defaults(func=cmd_report)

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
