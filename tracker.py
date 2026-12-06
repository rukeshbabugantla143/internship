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


def india_country_facet(facets: list) -> dict:
    """Find Workday's country facet value for India, top-level or nested in a group."""
    stack = list(facets)
    while stack:
        f = stack.pop()
        param = f.get("facetParameter", "")
        for v in f.get("values") or []:
            if "values" in v:
                stack.append(v)
            elif "country" in param.lower() and v.get("descriptor", "").strip().lower() == "india":
                return {param: [v["id"]]}
    return {}


def workday(c):
    host, tenant, site = c["host"], c["tenant"], c["site"]
    base = f"https://{host}/wday/cxs/{tenant}/{site}"
    search = lambda facets, offset: http_json(
        f"{base}/jobs", {"appliedFacets": facets, "limit": 20, "offset": offset, "searchText": "intern"})
    page = search({}, 0)
    facets = india_country_facet(page.get("facets") or [])
    if facets:  # big boards bury India results past any page cap; filter server-side
        page = search(facets, 0)
    total, jobs, offset = page.get("total", 0), list(page.get("jobPostings") or []), 20
    while offset < min(total, 2000):  # Workday stops serving results past 2000
        more = search(facets, offset).get("jobPostings") or []
        if not more:
            break
        jobs += more
        offset += 20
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


def oracle_hcm(c):
    host, site = c["host"], c["site"]

    def query(extra, offset):
        finder = (f'findReqs;siteNumber={site},{extra}keyword="intern",limit=25,offset={offset},'
                  "sortBy=POSTING_DATES_DESC")
        qs = urllib.parse.urlencode({"onlyData": "true", "expand": "requisitionList.secondaryLocations",
                                     "finder": finder})
        return http_json(f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions?{qs}")["items"][0]

    first = query("facetsList=LOCATIONS,", 0)
    india = next((str(v["Id"]) for v in first.get("locationsFacet") or []
                  if str(v.get("Name", "")).strip().lower() == "india"), None)
    extra = f"selectedLocationsFacet={india}," if india else ""
    if india:
        first = query(extra, 0)
    reqs, offset = list(first.get("requisitionList") or []), 25
    while offset < min(first.get("TotalJobsCount", 0), 1000):
        more = query(extra, offset).get("requisitionList") or []
        if not more:
            break
        reqs += more
        offset += 25
    link = (f"https://{c['public_host']}/en/sites/{site}/job/" if c.get("public_host")
            else f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/")
    return [{"id": j["Id"], "title": j["Title"],
             "locations": [j.get("PrimaryLocation", "")] + [s.get("Name", "") for s in j.get("secondaryLocations") or []],
             "url": f"{link}{j['Id']}", "posted": (j.get("PostedDate") or "")[:10] or None} for j in reqs]


def eightfold(c):
    host, out, start = c["host"], [], 0
    while start < 500:
        qs = urllib.parse.urlencode({"domain": c["domain"], "query": "intern", "location": "India",
                                     "start": start, "sort_by": "timestamp"})
        data = http_json(f"https://{host}/api/pcsx/search?{qs}")["data"]
        for j in data["positions"]:
            out.append({"id": j["id"], "title": j["name"], "locations": j.get("locations") or [],
                        "url": f"https://{c.get('public_host', host)}{j.get('positionUrl') or '/careers/job/' + str(j['id'])}",
                        "posted": ms_date(j["postedTs"] * 1000) if j.get("postedTs") else None})
        start += len(data["positions"])
        if not data["positions"] or start >= data.get("count", 0):
            return out
    return out


FETCHERS = {"oracle_hcm": oracle_hcm, "eightfold": eightfold, "greenhouse": greenhouse, "lever": lever, "ashby": ashby,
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

# ---------- job details: description -> summary, skills, stipend ----------

def html_text(s: str) -> str:
    import html
    s = re.sub(r"<(br|/p|/li|/h\d|/div)[^>]*>", "\n", s or "", flags=re.I)
    s = html.unescape(re.sub(r"<[^>]+>", " ", html.unescape(s)))  # greenhouse double-escapes
    return re.sub(r"[ \t\xa0]+", " ", s).strip()


def description(company, job_id: str, url: str) -> str:
    """Full job description text for one posting, via the platform's detail API."""
    c, ats = company["config"], company["ats"]
    if ats == "greenhouse":
        return html_text(http_json(f"https://boards-api.greenhouse.io/v1/boards/{c['board_token']}/jobs/{job_id}")["content"])
    if ats == "lever":
        d = http_json(f"https://api.lever.co/v0/postings/{c['site']}/{job_id}")
        return "\n".join([d.get("descriptionPlain", "")] + [
            f"{l['text']}:\n" + html_text(l.get("content", "")) for l in d.get("lists") or []])
    if ats == "ashby":
        d = http_json(f"https://api.ashbyhq.com/posting-api/job-board/{c['site']}?includeCompensation=true")
        j = next((j for j in d["jobs"] if j["id"] == job_id), {})
        return "\n".join(filter(None, [j.get("descriptionPlain", ""),
                                       (j.get("compensation") or {}).get("compensationTierSummary", "")]))
    if ats == "smartrecruiters":
        d = http_json(f"https://api.smartrecruiters.com/v1/companies/{c['company_id']}/postings/{job_id}")
        return "\n".join(html_text(s.get("text", "")) for s in (d.get("jobAd") or {}).get("sections", {}).values())
    if ats == "workday":
        path = url.split(f"/{c['site']}", 1)[1]
        d = http_json(f"https://{c['host']}/wday/cxs/{c['tenant']}/{c['site']}{path}")
        return html_text(d["jobPostingInfo"].get("jobDescription", ""))
    if ats == "oracle_hcm":
        qs = urllib.parse.urlencode({"onlyData": "true", "expand": "all",
                                     "finder": f'ById;Id="{job_id}",siteNumber={c["site"]}'})
        d = http_json(f"https://{c['host']}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails?{qs}")["items"][0]
        return html_text(" ".join(d.get(k) or "" for k in ("ExternalDescriptionStr", "ExternalResponsibilitiesStr",
                                                           "ExternalQualificationsStr")))
    if ats == "eightfold":
        qs = urllib.parse.urlencode({"position_id": job_id, "domain": c["domain"], "hl": "en"})
        d = http_json(f"https://{c['host']}/api/pcsx/position_details?{qs}")["data"]
        return html_text(d.get("jobDescription", ""))
    return ""


SKILLS = ["Python", "Java", "C++", "C#", "C", "JavaScript", "TypeScript", "Go", "Golang", "Rust", "Kotlin", "Swift",
          "Scala", "R", "MATLAB", "SQL", "NoSQL", "MongoDB", "PostgreSQL", "MySQL", "Redis", "Kafka", "Spark",
          "Hadoop", "React", "Angular", "Vue", "Node.js", "Django", "Flask", "Spring", "HTML", "CSS", "REST",
          "GraphQL", "AWS", "Azure", "GCP", "Docker", "Kubernetes", "Linux", "Git", "CI/CD", "Terraform",
          "Machine Learning", "Deep Learning", "NLP", "Computer Vision", "LLM", "Generative AI", "PyTorch",
          "TensorFlow", "Pandas", "NumPy", "Scikit-learn", "Data Structures", "Algorithms", "DSA", "OOP",
          "Excel", "Power BI", "Tableau", "Statistics", "Figma", "Verilog", "VHDL", "SystemVerilog", "RTL",
          "Embedded", "Microcontrollers", "Android", "iOS", "Flutter", "Selenium", "Networking", "Security",
          "Salesforce", "SAP", "Blockchain", "Communication",
          "FastAPI", "Streamlit", "Spring Boot", "JDBC", "Bootstrap", "SQLite", "Firebase", "FAISS", "Qdrant", "Keras", "XGBoost", "LightGBM", "OpenCV", "SHAP", "Hugging Face", "LangChain", "RAG", "Vector Database", "Embeddings", "Prompt Engineering", "Knowledge Graph", "Matplotlib", "Postman", "pytest", "Jupyter", "Agentic AI", "AI Agents", "Data Visualization", "Feature Engineering"]
SKILL_RE = [(s, re.compile(rf"(?<![A-Za-z0-9+#]){re.escape(s)}(?![A-Za-z0-9+#])", 0 if len(s) <= 2 else re.I))
            for s in SKILLS]
MONEY = r"(?:₹|INR|Rs\.?|USD|\$)\s?\d[\d,.]*(?:\s?[kK])?(?:\s?(?:-|–|to)\s?(?:₹|INR|Rs\.?)?\s?\d[\d,.]*(?:\s?[kK])?)?"
STIPEND_RE = re.compile(rf"{MONEY}(?:\s?(?:/|per)\s?(?:month|mo|annum|year|yr)|\s?(?:LPA|lpa|p\.?m\.?))?")
HEADINGS = re.compile(r"^\s*(what you.ll do|responsibilities|about the role|role overview|the role|job description"
                      r"|your role|what you will do|position summary|job summary)\s*:?", re.I | re.M)


def summarize(text: str) -> dict:
    """Short description, skills and stipend from a description. Plain rules, no AI:
    shortcut: keyword lists miss unusual skills; swap in an LLM call if quality matters more than cost."""
    skills = [s for s, rx in SKILL_RE if rx.search(text)]
    if "Golang" in skills and "Go" in skills:
        skills.remove("Go")
    stipend = "Not mentioned"
    for line in re.split(r"[\n.]", text):
        if re.search(r"stipend|salary|compensation|pay|ctc|per month", line, re.I) and (m := STIPEND_RE.search(line)):
            stipend = m.group(0).strip()
            break
    m = HEADINGS.search(text)
    body = text[m.end():] if m else text
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", body) if len(s.strip()) > 30]
    short = ""
    for s in sentences:
        if len(short) + len(s) > 260:
            break
        short = f"{short} {s}".strip()
    short = short or (sentences[0][:257] + "…" if sentences else "")
    return {"summary": short, "skills": skills[:8], "stipend": stipend, "batch": batch_years(text)}


BATCH_RE = re.compile(
    r"(?:batch|graduat\w*|pass(?:ing|ed)?[\s-]*out|passing|class\s+of|expected\s+to\s+graduate|degree\s+completion"
    r"|completing)[^.\n]{0,40}?\b(20[2-3]\d)\b"
    r"|\b(20[2-3]\d)\b[\s-]*(?:batch|graduat\w*|pass[\s-]*outs?|passing)", re.I)


def batch_years(text: str) -> list[int]:
    """Graduation years a posting asks for ("2027 batch", "graduating in 2026"), [] when not stated.
    Ranges like "2026 or 2027 graduates" yield both years."""
    years = set()
    for m in BATCH_RE.finditer(text):
        years.add(int(m.group(1) or m.group(2)))
        # pick up the other half of "2026/2027 batch", "2026 or 2027 graduates", "2026-2027"
        window = text[max(0, m.start() - 25): m.end() + 25]
        years.update(int(y) for y in re.findall(r"\b(20[2-3]\d)\b", window))
    return sorted(years)


def match(row: dict, profile: dict) -> tuple[int, list[str]]:
    """0-100 fit of a listing for the profile: role words in the title + overlapping skills."""
    if not profile:
        return 100, []
    title = row["title"]
    if any(words(w).search(title) for w in profile.get("avoid_roles", [])):
        return 0, []
    # other grad years named in the title (e.g. "2028 batch") are not for this profile
    year = profile.get("graduation_year")
    if year:
        # passing-year rule: a year in the title, or a batch stated in the description, must include ours
        title_years = {int(y) for y in re.findall(r"\b(20\d\d)\b", title)}
        if (title_years and year not in title_years) or (row.get("batch") and year not in row["batch"]):
            return 0, []
    role_hit = any(words(w).search(title) for w in profile.get("target_roles", []))
    mine = {s.lower() for s in profile.get("skills", [])}
    common = [s for s in row.get("skills", []) if s.lower() in mine and s != "Communication"]
    score = (50 if role_hit else 0) + min(50, 10 * len(common))
    if not role_hit and not common and words("intern", "internship").fullmatch(title.strip()):
        score = 40  # a bare "Intern" title: unknown role, worth a look
    return score, common


def enrich(listings: dict, companies: list, limit: int = 40) -> None:
    """Fill summary/skills/stipend for open listings that lack them (newest first, capped per run)."""
    by_name = {c["name"]: c for c in companies}
    todo = sorted(((k, r) for k, r in listings.items() if not r["closed"] and "batch" not in r
                   and r["company"] in by_name), key=lambda kr: kr[1]["first_seen"], reverse=True)[:limit]

    def one(kr):
        key, row = kr
        try:
            row.update(summarize(description(by_name[row["company"]], key.split(":", 2)[2], row["url"])))
        except Exception as e:  # leave it for the next run
            print(f"details failed: {row['company']}: {type(e).__name__}: {e}"[:160], file=sys.stderr)

    with ThreadPoolExecutor(6) as pool:
        list(pool.map(one, todo))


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
    min_score = load("profile.json", {}).get("min_score", 0)
    mine = [r for r in listings.values() if r.get("match", 100) >= min_score]  # pages show matches only
    open_rows = sorted((r for r in mine if not r["closed"]), key=lambda r: r["posted"], reverse=True)
    closed = sorted((r for r in mine if r["closed"]), key=lambda r: r["closed"], reverse=True)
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
        text = (f"🏢 {r['company']}\n💼 {r['title']}\n"
                + (f"🎯 Match: {r['match']}%" + (f" (you have {', '.join(r['matched'])})" if r.get("matched") else "")
                   + "\n" if "match" in r else "")
                + (f"📝 {r['summary']}\n" if r.get("summary") else "")
                + (f"🛠 Skills: {', '.join(r['skills'])}\n" if r.get("skills") else "")
                + f"🎓 Batch: {', '.join(map(str, r['batch'])) if r.get('batch') else 'Not mentioned'}\n"
                + f"💰 Stipend: {r.get('stipend') or 'Not mentioned'}\n📍 {r['locations'] or 'India'}\n"
                + f"🔗 Apply: {r['url']}")
        body = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
        try:
            urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", body, timeout=20)
        except Exception as e:
            print("telegram failed:", e, file=sys.stderr)
            return False
    return True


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
    enrich(listings, companies)  # before saving/alerting, so both carry the details
    profile = score_all(listings)
    save(DATA, listings)
    save(HEALTH, health)
    write_pages(listings, health)
    mine = [r for r in new if r["match"] >= profile.get("min_score", 0)]
    print(f"{len(new)} new listing(s), {len(mine)} match your profile")
    if not first_run:  # the first run would announce everything at once
        notify(mine)


def score_all(listings: dict) -> dict:
    """Re-score every listing against profile.json (cheap, so profile edits apply on the next run)."""
    profile = load("profile.json", {})
    for row in listings.values():
        row["match"], row["matched"] = match(row, profile)
    return profile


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
    facets = [{"facetParameter": "Location_Region", "values": [{"descriptor": "Indiana", "id": "x"}]},
              {"facetParameter": "locationMainGroup", "values": [
                  {"facetParameter": "locationCountry", "values": [{"descriptor": "India", "id": "in"}]}]}]
    assert india_country_facet(facets) == {"locationCountry": ["in"]}
    s = summarize("About us\nWe are big.\nWhat you'll do:\nBuild REST APIs in Python and Go for our payments platform. "
                  "Work with C++ teams.\nStipend: ₹40,000 per month")
    assert s["skills"] == ["Python", "C++", "Go", "REST"] and s["stipend"] == "₹40,000 per month", s
    assert s["summary"].startswith("Build REST APIs"), s
    assert summarize("No money talk here, great culture and learning.")["stipend"] == "Not mentioned"
    prof = {"graduation_year": 2027, "target_roles": ["software", "ai"], "avoid_roles": ["sales"],
            "skills": ["Python", "SQL"]}
    assert match({"title": "Software Engineer Intern", "skills": ["Python", "SQL", "Go"]}, prof) == (70, ["Python", "SQL"])
    assert match({"title": "Sales Intern", "skills": ["Python"]}, prof)[0] == 0
    assert match({"title": "Software Intern - 2029 batch", "skills": []}, prof)[0] == 0
    assert match({"title": "AI Intern 2027", "skills": []}, prof)[0] == 50
    assert match({"title": "Intern", "skills": []}, prof)[0] == 40
    assert batch_years("Open to students graduating in 2027.") == [2027]
    assert batch_years("Eligibility: 2026 or 2027 batch, B.Tech") == [2026, 2027]
    assert batch_years("2028 pass outs only") == [2028]
    assert batch_years("Founded in 2014, we build payments.") == []
    assert match({"title": "Software Intern", "skills": [], "batch": [2028]}, prof)[0] == 0
    assert match({"title": "Software Intern", "skills": [], "batch": [2026, 2027]}, prof)[0] == 50
    assert match({"title": "Software Intern - Summer 2028", "skills": []}, prof)[0] == 0
    print("self-test ok")


def telegram_test():
    if not (os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID")):
        sys.exit("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID first.")
    open_rows = [r for r in load(DATA, {}).values() if not r["closed"]]
    ok = notify(sorted(open_rows, key=lambda r: r["posted"], reverse=True)[:1] or
                [{"company": "Test", "title": "Telegram alerts work", "locations": "India", "url": "https://github.com"}])
    if not ok:  # 404 = wrong token, 400 = wrong chat id or you never pressed Start in the bot
        sys.exit("Test alert NOT sent. 404 = token wrong, 400 = chat ID wrong / press Start in your bot.")
    print("sent one test alert (check Telegram)")


def telegram_setup():
    """Ask for the bot token (hidden), find the chat ID from the bot's messages, send a test."""
    import getpass
    token = getpass.getpass("Paste your bot token and press Enter (it stays hidden): ").strip()
    try:
        me = http_json(f"https://api.telegram.org/bot{token}/getMe")["result"]["username"]
    except Exception:
        sys.exit("That token does not work. Copy it again from @BotFather (use /token or /revoke).")
    input(f"Now open @{me} in Telegram, press Start and send 'hi'. Then press Enter here...")
    updates = http_json(f"https://api.telegram.org/bot{token}/getUpdates").get("result", [])
    chats = [u["message"]["chat"]["id"] for u in updates if "message" in u]
    if not chats:
        sys.exit(f"No message found. Send 'hi' to @{me} first, then run this again.")
    os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"] = token, str(chats[-1])
    with open(".env", "w", encoding="utf-8") as f:  # local only; .gitignore keeps it off GitHub
        f.write(f"TELEGRAM_BOT_TOKEN={token}\nTELEGRAM_CHAT_ID={chats[-1]}\n")
    telegram_test()
    print(f"Saved to .env for local runs. For GitHub, add secret TELEGRAM_CHAT_ID = {chats[-1]} "
          "and TELEGRAM_BOT_TOKEN = your token.")


def load_env():
    try:
        with open(".env", encoding="utf-8") as f:
            for line in f:
                k, _, v = line.strip().partition("=")
                if k and v:
                    os.environ.setdefault(k, v)
    except FileNotFoundError:
        pass


if __name__ == "__main__":
    load_env()
    if "--telegram-setup" in sys.argv:
        telegram_setup()
        sys.exit()
    if "--test" in sys.argv:
        self_test()
    elif "--rescore" in sys.argv:  # apply profile.json edits without fetching anything
        rows = load(DATA, {})
        score_all(rows)
        save(DATA, rows)
        write_pages(rows, load(HEALTH, {}))
        print("rescored", len(rows), "listings")
    elif "--telegram-matches" in sys.argv:  # send every open match now (one-off catch-up)
        rows = load(DATA, {})
        prof = score_all(rows)
        mine = sorted((r for r in rows.values() if not r["closed"] and r["match"] >= prof.get("min_score", 0)),
                      key=lambda r: -r["match"])
        sys.exit(0 if notify(mine) else "Telegram send failed (see error above).")
    elif "--telegram-test" in sys.argv:
        telegram_test()
    else:
        main()
