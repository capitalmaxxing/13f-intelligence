#!/usr/bin/env python3
"""Refresh SEC data, with schema invalidation and explicit per-manager status."""
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import sec13f as sec
DATA = ROOT / "docs" / "data"
LIMIT = 8

def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

def save(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
    tmp.replace(path)

def load(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}

def scan_manager(manager):
    cik = manager["cik"]
    path = DATA / (cik + ".json")
    old = load(path)
    # Never reuse previously unverified / incorrectly scaled rows.
    cache = old.get("filingCache", {}) if old.get("schemaVersion") == sec.SCHEMA_VERSION else {}
    name, groups = sec.submissions(cik, LIMIT)
    if not groups:
        raise ValueError("No 13F-HR reporting periods.")
    used, quarters = {}, []
    for group in groups:
        # Only the last original or restatement, and supplements thereafter, matter.
        # Amendment type is on the SEC cover; validate each accession once.
        filings = []
        for r in group:
            accession = r["accessionNumber"]
            item = cache.get(accession) or sec.read_filing(cik, r)
            used[accession] = item
            filings.append(item)
        q = sec.assemble_quarter(filings)
        quarters.append(q)
    for i, q in enumerate(quarters):
        prev = quarters[i+1] if i+1 < len(quarters) else None
        q["previousAvailable"] = bool(prev and sec.adjacent(q["reportDate"], prev["reportDate"]))
        q["positions"] = sec.compare(q["holdings"], prev["holdings"] if q["previousAvailable"] else None)
        q["positionCount"] = len(sec.aggregate(q["holdings"]))
    # Preserve old fetchedAt when no holdings changed. Status file tracks each attempt.
    changed = old.get("schemaVersion") != sec.SCHEMA_VERSION or old.get("filings") != quarters
    if changed:
        save(path, dict(schemaVersion=sec.SCHEMA_VERSION, cik=cik, name=name or manager["name"],
                        fetchedAt=now(), filings=quarters, filingCache=used))
    return changed, quarters[0]["reportDate"]

def main():
    sec.require_contact()
    managers = json.loads((ROOT / "managers.json").read_text())
    if len({m["cik"] for m in managers}) != len(managers):
        raise ValueError("Duplicate manager CIK.")
    save(DATA / "managers.json", managers)
    statuses, changed = [], 0
    for m in managers:
        try:
            if not re.fullmatch(r"\d{10}", m["cik"]):
                raise ValueError("Invalid CIK.")
            updated, period = scan_manager(m)
            changed += int(updated)
            statuses.append(dict(cik=m["cik"], status="ok", checkedAt=now(), reportDate=period, updated=updated))
            print(f"{m['name']}: {'updated' if updated else 'no new filings'}")
        except Exception as e:
            # Do not expose contact headers or full exception payloads in public logs.
            reason = str(e) if isinstance(e, (ValueError, sec.AccessBlocked)) else type(e).__name__
            print(f"::warning::{m['name']}: {reason}")
            statuses.append(dict(cik=m["cik"], status="failed", checkedAt=now(), reason=reason))
    successes = sum(x["status"] == "ok" for x in statuses)
    status = "ok" if successes == len(managers) and managers else "partial" if successes else "failed"
    save(DATA / "status.json", dict(schemaVersion=sec.SCHEMA_VERSION, checkedAt=now(), status=status,
                                   successful=successes, total=len(managers), managers=statuses))
    summary = f"SEC scan: {status}; {successes}/{len(managers)} managers verified, {changed} updated."
    print(summary)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(summary + "\n")
    # Workflow commits status even when requests fail; then fails visibly.
    return 0 if status == "ok" else 1

if __name__ == "__main__":
    raise SystemExit(main())
