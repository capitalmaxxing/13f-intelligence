"""SEC EDGAR retrieval, validated filing snapshots and position comparisons."""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import date
from urllib.parse import quote, urlsplit

SCHEMA_VERSION = 2
UA = os.environ.get("SEC_USER_AGENT", "")
CACHE = {}
_LOCK = threading.Lock()
_NEXT = 0.0
_BLOCKED = False
MIN_INTERVAL = 0.5  # at most two request starts/second, including retries
SEC_HOSTS = {"www.sec.gov", "data.sec.gov"}

class AccessBlocked(RuntimeError):
    pass

def require_contact():
    if not UA or "example.com" in UA.lower() or not re.search(r"[^\s@]+@[^\s@]+\.[^\s@]+", UA):
        raise ValueError("Configure SEC_USER_AGENT with an app name and real contact email.")

class SECRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Count every request explicitly; never send the contact header to a redirect target.
        raise AccessBlocked("Unexpected SEC redirect; stopping requests.")

def fetch(url, ttl=3600):
    global _NEXT, _BLOCKED
    require_contact()
    u = urlsplit(url)
    if u.scheme != "https" or u.hostname not in SEC_HOSTS or u.username or u.password:
        raise ValueError("Only official SEC HTTPS endpoints are supported.")
    if url in CACHE and time.monotonic() - CACHE[url][0] < ttl:
        return CACHE[url][1]
    for attempt in range(3):
        # Serialize requests, also across local-server threads.
        with _LOCK:
            if _BLOCKED:
                raise AccessBlocked("SEC access paused after a denial; retry in a later run.")
            time.sleep(max(0, _NEXT - time.monotonic()))
            _NEXT = time.monotonic() + MIN_INTERVAL
            req = urllib.request.Request(url, headers={
                "User-Agent": UA, "Accept-Encoding": "identity",
                "Accept": "application/json, application/xml, text/xml, */*"})
            try:
                with urllib.request.build_opener(SECRedirect()).open(req, timeout=30) as r:
                    raw = r.read(25_000_001)
                if len(raw) > 25_000_000:
                    raise ValueError("SEC response exceeds size limit.")
                CACHE[url] = (time.monotonic(), raw)
                return raw
            except urllib.error.HTTPError as e:
                if e.code in (403, 429):
                    _BLOCKED = True
                    raise AccessBlocked(f"SEC returned HTTP {e.code}; stopping this scan.") from None
                if e.code not in (500, 502, 503, 504) or attempt == 2:
                    raise
            except (urllib.error.URLError, TimeoutError):
                if attempt == 2:
                    raise
            # Bounded exponential retry on transient failures, not on access restrictions.
            _NEXT = max(_NEXT, time.monotonic() + 2**attempt)
    raise RuntimeError("SEC request failed.")

def local(tag):
    return tag.rsplit("}", 1)[-1].lower()

def field(node, name):
    for item in node.iter():
        if local(item.tag) == name.lower():
            return (item.text or "").strip()
    return ""

def integer(text):
    return int(text.replace(",", ""))

def parse_table(root, multiplier=1):
    rows = []
    for item in root.iter():
        if local(item.tag) != "infotable":
            continue
        issuer, cusip = field(item, "nameOfIssuer"), field(item, "cusip")
        if not issuer or not cusip:
            raise ValueError("Missing issuer/CUSIP in information table.")
        value = integer(field(item, "value")) * multiplier
        shares = integer(field(item, "sshPrnamt"))
        if value < 0 or shares < 0:
            raise ValueError("Negative value or shares in information table.")
        rows.append(dict(issuer=issuer, cusip=cusip, value=value, shares=shares,
                         **{"class": field(item, "titleOfClass")},
                         shareType=field(item, "sshPrnamtType").upper(),
                         option=field(item, "putCall").upper(),
                         discretion=field(item, "investmentDiscretion")))
    return rows

def submissions(cik, limit=8):
    cik = str(cik).zfill(10)
    if not re.fullmatch(r"\d{10}", cik):
        raise ValueError("Invalid CIK")
    data = json.loads(fetch("https://data.sec.gov/submissions/CIK" + cik + ".json", ttl=900))
    def rows(columns):
        if not columns or "form" not in columns:
            return []
        return [dict(zip(columns, values)) for values in zip(*columns.values())]
    recent = rows(data.get("filings", {}).get("recent", {}))
    # Fetch archived submissions only if they can cover the selected reporting periods.
    periods = sorted({r["reportDate"] for r in recent
                      if r.get("form") in ("13F-HR", "13F-HR/A") and r.get("reportDate")}, reverse=True)
    earliest = periods[limit - 1] if len(periods) >= limit else None
    for f in data.get("filings", {}).get("files", []):
        if earliest and f.get("filingTo") and f["filingTo"] < earliest:
            continue
        name = f["name"]
        if not re.fullmatch(r"CIK\d{10}-submissions-\d+\.json", name):
            raise ValueError("Unexpected SEC submissions filename.")
        recent.extend(rows(json.loads(fetch("https://data.sec.gov/submissions/" + name, ttl=86400))))
    grouped = defaultdict(list)
    seen = set()
    for entry in recent:
        if entry.get("form") not in ("13F-HR", "13F-HR/A"):
            continue
        accession, period = entry.get("accessionNumber"), entry.get("reportDate")
        if not period or not accession or accession in seen:
            continue
        date.fromisoformat(period)
        date.fromisoformat(entry["filingDate"])
        seen.add(accession)
        grouped[period].append(entry)
    result = []
    for period in sorted(grouped, reverse=True)[:limit]:
        result.append(sorted(grouped[period], key=lambda x: (
            x["filingDate"], x.get("acceptanceDateTime") or "", x["accessionNumber"])))
    return data.get("name", ""), result

def read_filing(cik, row):
    accession = row["accessionNumber"]
    if not re.fullmatch(r"\d{10}-\d{2}-\d{6}", accession):
        raise ValueError("Invalid accession number.")
    base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/"
    index = json.loads(fetch(base + "index.json", ttl=86400))
    files = [x["name"] for x in index["directory"]["item"]
             if x["name"].lower().endswith(".xml") and "/" not in x["name"] and "\\" not in x["name"]]
    primary = row.get("primaryDocument", "").split("/")[-1]
    files.sort(key=lambda x: (x != primary, x != "primary_doc.xml"))
    cover, tables = None, []
    for filename in files:
        url = base + quote(filename, safe="")
        root = ET.fromstring(fetch(url, ttl=86400))
        if field(root, "tableEntryTotal") and field(root, "tableValueTotal"):
            if cover is not None:
                raise ValueError("Multiple SEC cover pages found.")
            cover = root
        if any(local(x.tag) == "infotable" for x in root.iter()):
            tables.append((root, url))
    if cover is None:
        raise ValueError("SEC summary page missing; cannot verify filing.")
    count = integer(field(cover, "tableEntryTotal"))
    # Form 13F switched units on January 3, 2023, based on filing date.
    multiplier = 1 if row["filingDate"] >= "2023-01-03" else 1000
    expected = integer(field(cover, "tableValueTotal")) * multiplier
    holdings = [h for root, _ in tables for h in parse_table(root, multiplier)]
    actual = sum(h["value"] for h in holdings)
    # The cover and each line may have been independently rounded to the reporting unit.
    # At most (n+1)/2 units of discrepancy is compatible with that rounding.
    # Never accept a missing/extra row or a discrepancy outside this tight bound.
    difference = actual - expected
    tolerance = (count + 1) // 2 * multiplier
    if len(holdings) != count or abs(difference) > tolerance:
        raise ValueError(f"SEC reconciliation failed for {accession}: expected {count} rows / {expected}, "
                         f"parsed {len(holdings)} rows / {actual}; difference {difference}, "
                         f"rounding bound {tolerance}.")
    warnings = []
    if difference:
        warnings.append(f"{accession}: line-item sum differs from filed summary by {difference:+,} reporting dollars; "
                        "within the independent rounding bound. Values are preserved as filed.")
    amendment = field(cover, "amendmentType").upper()
    if row["form"] == "13F-HR/A" and amendment not in ("RESTATEMENT", "NEW HOLDINGS"):
        raise ValueError("Unknown amendment type; refusing incomplete snapshot.")
    return dict(accession=accession, reportDate=row["reportDate"], filingDate=row["filingDate"],
                form=row["form"], amendmentType=amendment, holdings=holdings,
                reportedTotal=expected, reportedRows=count, valueDifference=difference, warnings=warnings,
                xmlUrls=[url for _, url in tables],
                filingUrl=base + accession + "-index.htm")

def assemble_quarter(filings):
    effective, holdings = [], []
    for filing in filings:
        if filing["form"] == "13F-HR" or filing["amendmentType"] == "RESTATEMENT":
            effective, holdings = [filing], list(filing["holdings"])
        elif filing["amendmentType"] == "NEW HOLDINGS" and effective:
            effective.append(filing)
            holdings.extend(filing["holdings"])
        else:
            raise ValueError("Supplemental amendment has no original/restatement.")
    if not effective:
        raise ValueError("No usable filing.")
    last = effective[-1]
    return {**{k: last[k] for k in ("accession", "reportDate", "filingDate", "form", "filingUrl")},
            "sourceAccessions": [x["accession"] for x in effective],
            "sources": [{k: x[k] for k in ("accession", "filingUrl", "reportedTotal", "reportedRows", "xmlUrls")} for x in effective],
            "warnings": [w for x in effective for w in x.get("warnings", [])],
            "holdings": holdings, "totalValue": sum(h["value"] for h in holdings)}

def position_key(h):
    return (h["cusip"], h["class"].upper(), h["option"], h["shareType"])

def aggregate(rows):
    positions = {}
    for h in rows:
        key = position_key(h)
        if key not in positions:
            positions[key] = {**h, "value": 0, "shares": 0, "lineItems": 0}
        p = positions[key]
        p["value"] += h["value"]
        p["shares"] += h["shares"]
        p["lineItems"] += 1
    return positions

def adjacent(current, prior):
    if prior is None:
        return False
    a, b = date.fromisoformat(current), date.fromisoformat(prior)
    return (a.year * 4 + (a.month - 1) // 3) - (b.year * 4 + (b.month - 1) // 3) == 1

def compare(curr, prev=None):
    current, previous = aggregate(curr), aggregate(prev or [])
    total = sum(h["value"] for h in current.values())
    result = []
    for key, h in current.items():
        old = previous.get(key)
        delta = None if prev is None else h["shares"] - (old["shares"] if old else 0)
        status = "Unknown" if delta is None else "New" if old is None else "Increased" if delta > 0 else "Reduced" if delta < 0 else "Unchanged"
        result.append({**h, "status": status, "shareDelta": delta, "priorShares": None if prev is None else old["shares"] if old else 0,
                       "weight": 100*h["value"]/total if total else 0})
    if prev is not None:
        for key, h in previous.items():
            if key not in current:
                result.append({**h, "value": 0, "shares": 0, "status": "Exited", "shareDelta": -h["shares"], "priorShares": h["shares"], "weight": 0})
    return sorted(result, key=lambda h: h["value"], reverse=True)
