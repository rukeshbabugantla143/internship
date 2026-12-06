"""India internship tracker: polls company job-board APIs, keeps listings.json,
writes README/ARCHIVE/STATUS, and posts new internships to Telegram.

Usage: python tracker.py          (fetch + update everything)
       python tracker.py --test   (run self-checks, no network)
Standard library only.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
TODAY = datetime.now(IST).date().isoformat()
DATA = "listings.json"
HEALTH = "health.json"
UA = "Mozilla/5.0 (internship-tracker)"
ARCHIVE_DAYS = 90


# ---------- filters ----------

def words(*phrases: str) -> re.Pattern[str]:
    # whole-word, so "India" != "Indiana" and "intern" != "internal"
    alt = "|".join(sorted(map(re.escape, phrases), key=len, reverse=True))
    return re.compile(rf"(?<![A-Za-z0-9])(?:{alt})(?![A-Za-z0-9])", re.I)


INDIA = words("india", "bengaluru", "bangalore", "hyderabad", "pune", "mumbai", "gurugram",
              "gurgaon", "noida", "delhi", "chennai", "kolkata", "ahmedabad", "kochi", "jaipur",
              "indore", "chandigarh", "coimbatore", "mysore", "mysuru", "thiruvananthapuram")
INTERN = words("intern", "interns", "internship", "summer analyst", "co-op", "apprentice",
               "apprenticeship", "industrial trainee")
SENIOR = words("senior", "staff", "principal", "lead", "manager", "director")
MULTI_LOC = re.compile(r"^\d+ Locations$", re.I)


def is_intern(title: str) -> bool:
    return bool(INTERN.search(title)) and not SENIOR.search(title)


def in_india(locations: list[str]) -> bool:
    return any(INDIA.search(loc) for loc in locations)


# ---------- http ----------

def http_json(url: str, body: dict | None = None) -> object:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers={
        "User-Agent": UA, "Accept": "application/json",
        **({"Content-Type": "application/json"} if data else {})})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == 2:
                raise
            time.sleep(5 * (attempt + 1))  # Workday rate-limits bursts; back off and retry


# ---------- fetchers: each returns [{id, title, locations, url, posted}] ----------

def ms_date(ms) -> str | None:
    return datetime.fromtimestamp(ms / 1000, IST).date().isoformat() if ms else None


def greenhouse(c):
    d = http_json(f"https://boards-api.greenhouse.io/v1/boards/{c['board_token']}/jobs")
    return [{"id": j["id"], "title": j["title"], "locations": [(j.get("location") or {}).get("name", "")],
             "url": j["absolute_url"], "posted": (j.get("first_published") or "")[:10] or None}
            for j in d["jobs"]]


def lever(c):
    d = http_json(f"https://api.lever.co/v0/postings/{c['site']}?mode=json")
    return [{"id": j["id"], "title": j["text"],
             "locations": j["categories"].get("allLocations") or [j["categories"].get("location", "")],
             "url": j["hostedUrl"], "posted": ms_date(j.get("createdAt"))} for j in d]


def ashby(c):
    d = http_json(f"https://api.ashbyhq.com/posting-api/job-board/{c['site']}")
    return [{"id": j["id"], "title": j["title"],
             "locations": [j.get("location", "")] + [a.get("location", "") for a in j.get("secondaryLocations") or []],
             "url": j["jobUrl"], "posted": (j.get("publishedAt") or "")[:10] or None} for j in d["jobs"]]


def smartrecruiters(c):
    cid, out, offset = c["company_id"], [], 0
    while True:
        d = http_json(f"https://api.smartrecruiters.com/v1/companies/{cid}/postings?q=intern&limit=100&offset={offset}")
        for j in d["content"]:
            loc = j.get("location") or {}
            out.append({"id": j["id"], "title": j["name"],
                        "locations": [", ".join(filter(None, [loc.get("city"), loc.get("country")]))],
                        "url": f"https://jobs.smartrecruiters.com/{cid}/{j['id']}",
                        "posted": (j.get("releasedDate") or "")[:10] or None})
        offset += 100
        if offset >= d.get("totalFound", 0) or offset >= 1000:
            return out


def workday(c):
    host, tenant, site = c["host"], c["tenant"], c["site"]
    base = f"https://{host}/wday/cxs/{tenant}/{site}"
    jobs, offset = [], 0
    while offset < 400:  # shortcut: searchText "intern" keeps result sets small; raise if boards truncate
        page = http_json(f"{base}/jobs", {"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": "intern"})
        jobs += page.get("jobPostings") or []
        offset += 20
        if offset >= page.get("total", 0) or not page.get("jobPostings"):
            break
    out = []
    for j in jobs:
        if not j.get("externalPath") or not is_intern(j.get("title", "")):
            continue
        locs = [j.get("locationsText", "")]
        if MULTI_LOC.match(locs[0]):  # "3 Locations" hides the real list; ask the detail page
            info = http_json(base + j["externalPath"]).get("jobPostingInfo", {})
            locs = [info.get("location", "")] + (info.get("additionalLocations") or [])
        out.append({"id": j["externalPath"].rsplit("_", 1)[-1], "title": j["title"], "locations": locs,
                    "url": f"https://{host}/{site}{j['externalPath']}", "posted": None})
    return out


FETCHERS = {"greenhouse": greenhouse, "lever": lever, "ashby": ashby,
            "smartrecruiters": smartrecruiters, "workday": workday}


def fetch_company(company):
    try:
        raw = FETCHERS[company["ats"]](company["config"])
        keep = [p for p in raw if is_intern(p["title"]) and in_india([l for l in p["locations"] if l])]
        return company, keep, None
    except Exception as e:  # one broken board must not stop the run
        msg = f"{type(e).__name__}: {e}"
        if isinstance(e, urllib.error.HTTPError) and e.code in (403, 429):
            msg = f"blocked ({e.code})"
        return company, None, msg[:200]


# ---------- merge ----------

def merge(old: dict, company, found: list[dict]) -> list[dict]:
    """Update `old` (key -> listing) in place for one company; return newly opened listings."""
    new, seen = [], set()
    for p in found:
        key = f"{company['ats']}:{company['name']}:{p['id']}"
        seen.add(key)
        row = old.get(key)
        if row is None or row.get("closed"):
            if row is None:
                new.append(key)
            old[key] = {"company": company["name"], "tag": company.get("tag", ""), "title": p["title"].strip(),
                        "locations": "; ".join(l for l in p["locations"] if l), "url": p["url"],
                        "posted": p["posted"] or TODAY, "first_seen": TODAY, "closed": None}
    for key, row in old.items():
        if row["company"] == company["name"] and key.startswith(company["ats"] + ":") \
                and key not in seen and not row["closed"]:
            row["closed"] = TODAY
    return [old[k] for k in new]


def prune(listings: dict) -> None:
    cutoff = (datetime.now(IST).date() - timedelta(days=ARCHIVE_DAYS)).isoformat()
    for k in [k for k, r in listings.items() if r["closed"] and r["closed"] < cutoff]:
        del listings[k]


# ---------- output ----------

def cell(s: str) -> str:
    return (s or "—").replace("|", "\\|").replace("\n", " ")


def table(rows, closed=False):
    head = "| Company | Role | Location | Apply | Posted |" + (" Closed |" if closed else "")
    lines = [head, "|" + "---|" * (6 if closed else 5)]
    for r in rows:
        line = f"| {cell(r['company'])}<br><sub>{cell(r['tag'])}</sub> | {cell(r['title'])} | {cell(r['locations'])} " \
               f"| [Apply]({r['url']}) | {r['posted']} |"
        lines.append(line + (f" {r['closed']} |" if closed else ""))
    return "\n".join(lines)


def write_pages(listings: dict, health: dict) -> None:
    open_rows = sorted((r for r in listings.values() if not r["closed"]), key=lambda r: r["posted"], reverse=True)
    closed = sorted((r for r in listings.values() if r["closed"]), key=lambda r: r["closed"], reverse=True)
    with open("README.md", "w", encoding="utf-8") as f:
        f.write(f"# Tech internships in India\n\nAuto-updated from company career pages.\n\n"
                f"**{len(open_rows)} open** · Updated {TODAY} (IST) · [Closed]({'ARCHIVE.md'}) · "
                f"[Tracker status](STATUS.md)\n\n{table(open_rows)}\n")
    with open("ARCHIVE.md", "w", encoding="utf-8") as f:
        f.write(f"# Closed internships (last {ARCHIVE_DAYS} days)\n\n[Back](README.md)\n\n{table(closed, True)}\n")
    ok = sum(1 for h in health.values() if not h["error"])
    lines = ["| Company | Platform | Status | Last success | Open |", "|---|---|---|---|---|"]
    for name, h in sorted(health.items(), key=lambda kv: (not kv[1]["error"], kv[0])):
        status = f"⚠️ {cell(h['error'])}" if h["error"] else "✅ OK"
        lines.append(f"| {cell(name)} | {h['ats']} | {status} | {h.get('last_ok') or '—'} | {h['open']} |")
    with open("STATUS.md", "w", encoding="utf-8") as f:
        f.write(f"# Tracker status\n\n**{len(health)} companies** · {ok} OK · {len(health) - ok} failing · "
                f"Updated {TODAY}\n\n" + "\n".join(lines) + "\n")


# ---------- telegram ----------

def notify(new: list[dict]) -> None:
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not (token and chat) or not new:
        return
    for r in new[:30]:  # cap so a first run doesn't flood the chat
        text = f"🆕 {r['company']}: {r['title']}\n📍 {r['locations']}\n{r['url']}"
        body = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
        try:
            urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", body, timeout=20)
        except Exception as e:
            print("telegram failed:", e, file=sys.stderr)


# ---------- main ----------

def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, ensure_ascii=False, sort_keys=True)


def main():
    companies = load("companies.json", [])
    listings, health = load(DATA, {}), load(HEALTH, {})
    first_run = not listings
    new = []
    with ThreadPoolExecutor(12) as pool:
        for company, found, err in pool.map(fetch_company, companies):
            h = health.setdefault(company["name"], {"ats": company["ats"], "last_ok": None})
            h["error"] = err
            if found is not None:  # on error keep old listings open instead of wrongly closing them
                h["last_ok"] = TODAY
                new += merge(listings, company, found)
            h["open"] = sum(1 for r in listings.values() if r["company"] == company["name"] and not r["closed"])
            print(f"{company['name']:<30} {err or f'{len(found)} intern(s)'}")
    prune(listings)
    save(DATA, listings)
    save(HEALTH, health)
    write_pages(listings, health)
    print(f"{len(new)} new listing(s)")
    if not first_run:  # the first run would announce everything at once
        notify(new)


def self_test():
    assert is_intern("Software Engineering Intern") and is_intern("Intern_2027_HW")
    assert not is_intern("Internal Tools Engineer") and not is_intern("Senior Intern Manager")
    assert in_india(["Bengaluru, Karnataka"]) and not in_india(["Indianapolis, Indiana"])
    old = {}
    c = {"name": "Acme", "ats": "lever", "tag": "AI"}
    p = {"id": "1", "title": "SWE Intern", "locations": ["Pune"], "url": "u", "posted": None}
    assert len(merge(old, c, [p])) == 1 and len(merge(old, c, [p])) == 0
    merge(old, c, [])
    assert old["lever:Acme:1"]["closed"] == TODAY
    merge(old, c, [p])  # reopened: not announced again, but open
    assert old["lever:Acme:1"]["closed"] is None
    assert "\\|" in cell("a|b")
    print("self-test ok")


if __name__ == "__main__":
    self_test() if "--test" in sys.argv else main()
