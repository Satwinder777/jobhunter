#!/usr/bin/env python3
"""Flutter Job Hunter - local tracker, scorer and human-approval gate.

Pure standard library. Apify calls happen only with `fetch --yes`, using
APIFY_TOKEN from the environment. Applications are never auto-submitted.
"""
import argparse
import csv
import os
import json
import re
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlencode, urlparse
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).parent
CONFIG_PATH = ROOT / "config.json"
DATA_DIR = ROOT / "data"
STORE_PATH = DATA_DIR / "jobs.json"
TRACKER_PATH = ROOT / "tracker.csv"
APPS_DIR = ROOT / "applications"
DASHBOARD_PATH = ROOT / "dashboard.html"
APIFY_API_BASE = "https://api.apify.com"

STATUSES = ["Discovered", "Shortlisted", "Pending Approval", "Ready to Apply",
            "Applied", "Interview", "Rejected", "Follow-up Required"]

TRACKER_COLUMNS = [
    "job_id", "company", "title", "url", "location", "work_arrangement",
    "salary", "match_score", "match_category", "date_discovered",
    "date_applied", "status", "resume_version", "cover_letter",
    "follow_up_date", "recruiter", "source", "source_platform", "source_url",
    "user_reported_applied", "application_recording_note",
    "country_region", "experience_level", "visa_sponsorship",
    "application_deadline", "verified_date", "verification_status", "posted_date", "approved_at",
]

FIELD_ALIASES = {
    "title": ["title", "job_title", "jobTitle", "positionName", "position", "name"],
    "company": ["company", "companyName", "company_name", "employer", "organization"],
    "location": ["location", "job_location", "jobLocation", "city", "formattedLocation"],
    "url": ["applyUrl", "apply_url", "applicationUrl", "application_url", "jobUrl",
            "job_url", "url", "link", "externalApplyLink"],
    "id": ["id", "jobId", "job_id", "jobKey", "key", "externalId"],
    "description": ["description", "descriptionText", "job_description", "jobDescription",
                    "descriptionHtml", "text"],
    "posted": ["postedAt", "posted_at", "datePosted", "date_posted", "postedDate",
               "publishedAt", "published_at", "createdAt", "posted"],
    "salary": ["salary", "salaryRange", "salary_range", "compensation", "pay"],
    "experience": ["experience", "experienceRequired", "experience_level", "seniority"],
    "website": ["companyWebsite", "company_website", "companyUrl", "website"],
    "recruiter": ["recruiter", "recruiterName", "hiringContact", "posterName"],
    "source_platform": ["sourcePlatform", "source_platform", "platform", "via", "sourceName"],
    "source_url": ["sourceUrl", "source_url", "listingUrl", "listing_url", "originalUrl"],
    "experience_level": ["experienceLevel", "experience_level", "seniority"],
    "experience_band": ["experienceBand", "experience_band"],
    "work_arrangement": ["workArrangement", "work_arrangement", "workplaceType"],
    "country_region": ["countryRegion", "country_region", "country", "region"],
    "visa_sponsorship": ["visaSponsorship", "visa_sponsorship", "visaSupport", "visa_support"],
    "visa_notes": ["visaNotes", "visa_notes", "visaDetails", "visa_details"],
    "application_deadline": ["applicationDeadline", "application_deadline", "applyBy", "apply_by",
                             "expirationDate", "expiryDate", "validThrough", "valid_through",
                             "endDate", "end_date", "closeDate", "close_date"],
    "verified_date": ["verifiedDate", "verified_date", "lastVerified", "last_verified"],
}

SKILL_GROUPS = {
    "flutter_dart": ["flutter", "dart"],
    "state_arch": ["getx", "provider", "riverpod", "bloc", "clean architecture", "mvvm",
                   "mvc", "solid", "state management"],
    "firebase_api": ["firebase", "firestore", "fcm", "crashlytics", "rest api", "restful",
                     "dio", "api integration", "graphql"],
    "android_native": ["kotlin", "java", "android sdk", "android", "jetpack compose",
                       "native", "swift", "ios"],
    "other": ["sqlite", "hive", "sharedpreferences", "google maps", "mapbox", "git",
              "ci/cd", "play store", "app store", "payment gateway"],
}

INDIA_MARKERS = [
    "india", "amritsar", "chandigarh", "mohali", "panchkula", "ludhiana", "jalandhar",
    "delhi", "new delhi", "gurgaon", "gurugram", "noida", "ghaziabad", "faridabad",
    "mumbai", "pune", "bengaluru", "bangalore", "hyderabad", "chennai", "kolkata",
    "ahmedabad", "jaipur", "lucknow", "indore", "kochi", "cochin", "coimbatore",
    "thiruvananthapuram", "trivandrum", "nagpur", "bhopal", "surat", "vadodara",
    "visakhapatnam", "bhubaneswar", "dehradun", "kanpur", "patna", "ranchi",
    "mysuru", "mysore", "nashik", "navi mumbai", "thane",
]

US_MARKERS = [
    "united states", "united states of america", "usa", "u.s.a.", "u.s.",
    "new york", "nyc", "charlotte", "north carolina", "arizona", "georgia",
]
UAE_MARKERS = ["united arab emirates", "uae", "dubai", "abu dhabi", "sharjah"]


# ---------------------------------------------------------------- helpers
def load_config():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


def load_store():
    if STORE_PATH.exists():
        with open(STORE_PATH, encoding="utf-8") as f:
            return json.load(f)
    return {}


def resolve_input_template(value, context):
    """Resolve exact $name placeholders in an Actor input template."""
    if isinstance(value, str) and value.startswith("$"):
        name = value[1:]
        if name not in context:
            raise ValueError(f"Unknown Apify input-template value: {name}")
        return context[name]
    if isinstance(value, list):
        return [resolve_input_template(item, context) for item in value]
    if isinstance(value, dict):
        return {key: resolve_input_template(item, context) for key, item in value.items()}
    return value


def build_apify_inputs(cfg, source, limit):
    """Build schema-specific Actor inputs and per-run billable item caps."""
    apify_cfg = cfg.get("apify", {})
    sources = apify_cfg.get("sources", {})
    if source not in sources:
        choices = ", ".join(sorted(sources)) or "(none configured)"
        raise ValueError(f"Unknown Apify source '{source}'. Configured sources: {choices}")
    source_cfg = sources[source]
    if not source_cfg.get("enabled", False):
        raise ValueError(
            f"Apify source '{source}' is disabled. Enable apify.sources.{source}.enabled "
            "in config.json yourself before using it."
        )
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueError("--limit must be a positive integer")

    queries = cfg.get("search", {}).get("queries", [])
    if not queries:
        raise ValueError("config.json search.queries must contain at least one query")
    query_mode = source_cfg.get("query_mode", "all")
    country = cfg.get("search", {}).get("country", "India")
    posted_days = apify_cfg.get("posted_within_days", 7)
    template = source_cfg.get("input_template", {})
    minimum_input_limit = int(source_cfg.get("minimum_input_limit", 1))

    if query_mode == "all":
        context = {
            "queries": queries,
            "country": country,
            "limit": limit,
            "posted_within_days": posted_days,
            "actor_input_limit": max(limit, minimum_input_limit),
        }
        actor_input = resolve_input_template(template, context)
        return [{"input": actor_input, "max_items": limit}]

    if query_mode == "each":
        count = min(limit, len(queries))
        base, remainder = divmod(limit, count)
        result = []
        for i, query in enumerate(queries[:count]):
            query_limit = base + (1 if i < remainder else 0)
            context = {
                "query": query,
                "country": country,
                "limit": query_limit,
                "posted_within_days": posted_days,
                "actor_input_limit": max(query_limit, minimum_input_limit),
            }
            result.append({
                "input": resolve_input_template(template, context),
                "max_items": query_limit,
            })
        return result

    raise ValueError(f"Unsupported query_mode '{query_mode}' for Apify source '{source}'")


def apify_api_request(method, path, token, body=None, timeout=30):
    """Call Apify with a bearer header; credentials never enter URLs or errors."""
    url = APIFY_API_BASE + path
    encoded_body = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if encoded_body is not None:
        headers["Content-Type"] = "application/json"
    request = Request(url, data=encoded_body, headers=headers, method=method)
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except HTTPError as exc:
        # Do not print response bodies: they may echo request details.
        if method == "POST" and "/runs" in path and exc.code in (502, 504):
            raise RuntimeError(
                f"Apify returned HTTP {exc.code} while starting the Actor. The run may still "
                "have started; check Apify Console > Runs before retrying to avoid a duplicate charge."
            ) from None
        raise RuntimeError(f"Apify API returned HTTP {exc.code} for {method} request") from None
    except (URLError, TimeoutError, OSError):
        raise RuntimeError("Could not reach the Apify API; check your connection and retry") from None
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RuntimeError("Apify API returned a non-JSON response") from None


def response_data(response):
    return response.get("data", response) if isinstance(response, dict) else response


def fetch_apify_input(actor_id, actor_input, item_limit, token, cfg):
    """Start one Actor run, poll it, and return its dataset items."""
    actor_ref = quote(actor_id.replace("/", "~"), safe="~")
    request_timeout = int(cfg.get("apify", {}).get("request_timeout_seconds", 30))
    run_timeout = int(cfg.get("apify", {}).get("run_timeout_seconds", 900))
    poll_interval = max(1, int(cfg.get("apify", {}).get("poll_interval_seconds", 2)))
    start_path = f"/v2/acts/{actor_ref}/runs?{urlencode({'maxItems': item_limit})}"
    started = response_data(apify_api_request(
        "POST", start_path, token, body=actor_input, timeout=request_timeout
    ))
    run_id = started.get("id")
    if not run_id:
        raise RuntimeError("Apify did not return a run ID")

    status = started.get("status", "")
    run = started
    deadline = time.monotonic() + run_timeout
    terminal = {"SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT", "TIMED_OUT"}
    while status not in terminal:
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"Apify run {run_id} did not finish within {run_timeout}s. "
                "Check the run in Apify Console before retrying."
            )
        time.sleep(poll_interval)
        run = response_data(apify_api_request(
            "GET", f"/v2/actor-runs/{quote(str(run_id), safe='')}", token,
            timeout=request_timeout,
        ))
        status = run.get("status", "")

    if status != "SUCCEEDED":
        raise RuntimeError(f"Apify run {run_id} finished with status {status}")
    dataset_id = run.get("defaultDatasetId") or started.get("defaultDatasetId")
    if not dataset_id:
        raise RuntimeError(f"Apify run {run_id} succeeded without a default dataset")
    dataset_path = "/v2/datasets/{}/items?{}".format(
        quote(str(dataset_id), safe=""),
        urlencode({"format": "json", "clean": "true", "limit": item_limit}),
    )
    items = apify_api_request("GET", dataset_path, token, timeout=request_timeout)
    if isinstance(items, dict):
        items = items.get("items") or items.get("data") or [items]
    if not isinstance(items, list):
        raise RuntimeError("Apify dataset response was not a list of job records")
    return items


def save_store(store):
    DATA_DIR.mkdir(exist_ok=True)
    tmp = STORE_PATH.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(store, f, indent=2, ensure_ascii=False)
    tmp.replace(STORE_PATH)  # atomic write: no half-written store on crash
    export_tracker(store)


def export_tracker(store):
    with open(TRACKER_PATH, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=TRACKER_COLUMNS, extrasaction="ignore")
        w.writeheader()
        for rec in sorted(store.values(), key=lambda r: -r.get("match_score", 0)):
            w.writerow(rec)


def pick(raw, field):
    for key in FIELD_ALIASES[field]:
        val = raw.get(key)
        if val not in (None, "", [], {}):
            return val
    return None


def strip_html(text):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text or "")).strip()


def norm(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def normalize_url(url):
    if not url:
        return ""
    p = urlparse(url.strip())
    return f"{p.netloc.lower()}{p.path.rstrip('/')}"  # drops tracking query strings


def dedupe_keys(rec):
    keys = set()
    if rec.get("url"):
        keys.add(f"{norm(rec['company'])}|{normalize_url(rec['url'])}")
    if rec.get("source_job_id"):
        keys.add(f"{norm(rec['company'])}|id:{rec['source_job_id']}")
    keys.add(f"{norm(rec['company'])}|{norm(rec['title'])}|{norm(rec['location'])}")
    if not rec.get("title") or not rec.get("company"):
        text_key = norm(rec.get("description", ""))[:180]
        if text_key:
            keys.add(f"incomplete:{text_key}")
    return keys


def next_job_id(store):
    """Allocate after the largest existing id, even when ids have gaps."""
    highest = 0
    for job_id in store:
        match = re.fullmatch(r"J(\d+)", str(job_id))
        if match:
            highest = max(highest, int(match.group(1)))
    return f"J{highest + 1:04d}"


def parse_date(value):
    if not value:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value / 1000 if value > 1e11 else value,
                                          tz=timezone.utc).date()
        except (OverflowError, OSError, ValueError):
            return None
    s = str(value).strip()
    m = re.match(r"(\d{4}-\d{2}-\d{2})", s)
    if m:
        try:
            return date.fromisoformat(m.group(1))
        except ValueError:
            return None
    m = re.match(r"(\d+)\s*(day|week|month|hour)s?\s+ago", s.lower())
    if m:
        n, unit = int(m.group(1)), m.group(2)
        days = {"hour": 0, "day": n, "week": n * 7, "month": n * 30}[unit]
        return date.fromordinal(date.today().toordinal() - days)
    return None


def parse_salary_lpa(raw):
    """Return (min_lpa, max_lpa) in INR lakhs per annum, or None.

    Only converts explicit INR figures. Foreign currencies and unparseable
    text return None so the salary is treated as undisclosed (never guessed).
    """
    if raw in (None, "", [], {}):
        return None
    if isinstance(raw, dict):
        lo, hi = raw.get("min") or raw.get("minValue"), raw.get("max") or raw.get("maxValue")
        text = f"{lo} {hi} {raw.get('currency', '')} {raw.get('unit', '')}"
        if lo is None and hi is None:
            return None
    else:
        text = str(raw)
    low = text.lower()
    if re.search(r"\$|usd|eur|gbp|€|£|aed|sgd|cad|aud", low):
        return None
    nums = [float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*\.?\d*", text)
            if n.replace(",", "").replace(".", "").isdigit()]
    if not nums:
        return None
    lakh_unit = bool(re.search(r"lpa|lakh|lac|\bl\b|lpm", low))
    monthly = bool(re.search(r"month|/mo|pm\b", low))
    vals = []
    for n in nums[:2]:
        if lakh_unit and n < 1000:
            v = n
        else:
            v = (n * 12 if monthly else n) / 100000
        vals.append(v)
    lo, hi = min(vals), max(vals)
    if hi > 200 or hi <= 0:  # implausible -> treat as unparseable
        return None
    return (lo, hi)


def detect_arrangement(text):
    t = text.lower()
    if "hybrid" in t:
        return "Hybrid"
    if re.search(r"\bremote\b|work from home|\bwfh\b", t):
        return "Remote"
    if re.search(r"on-?site|work from office|\bwfo\b", t):
        return "On-site"
    return "Not stated"


def skills_found(text):
    t = text.lower()
    found = []
    for group in SKILL_GROUPS.values():
        for kw in group:
            if re.search(rf"(?<![a-z]){re.escape(kw)}(?![a-z])", t):
                found.append(kw)
    return sorted(set(found))


def years_required(text):
    m = re.search(r"(\d+)\s*(?:\+|-|to|–)?\s*(\d+)?\s*(?:\+)?\s*(?:years|yrs)", text.lower())
    if not m:
        return None
    lo = int(m.group(1))
    hi = int(m.group(2)) if m.group(2) else lo
    return lo, hi


def inferred_region(location):
    """Return a coarse display region only when the location text supports it."""
    low = (location or "").lower()
    if any(marker in low for marker in INDIA_MARKERS):
        return "India"
    if "worldwide" in low or "globally remote" in low or "remote - global" in low:
        return "Worldwide"
    if any(marker in low for marker in US_MARKERS):
        return "United States"
    if any(marker in low for marker in UAE_MARKERS):
        return "United Arab Emirates"
    if "remote" in low:
        return "Remote (country not stated)"
    return "Other / not stated"


def location_is_eligible(rec, cfg):
    """Keep target countries, Indian roles, and remote roles open worldwide."""
    loc = f"{rec.get('location', '')} {rec.get('work_arrangement', '')}".lower()
    targets = cfg.get("search", {}).get("target_markets", ["India", "United States", "United Arab Emirates"])
    if any(marker in loc for marker in INDIA_MARKERS):
        return True
    region = inferred_region(rec.get("location", ""))
    if region.lower() in {str(market).lower() for market in targets}:
        return True
    if "remote" in loc and cfg.get("search", {}).get("remote_worldwide", True):
        return True
    return False


def source_platform_label(source, url=""):
    """Human-readable platform fallback when a provider omits origin metadata."""
    if source in ("employer-web-verified", "employer-verified-web"):
        return "Official employer site"
    host = urlparse(url or "").netloc.lower()
    if "greenhouse.io" in host:
        return "Greenhouse"
    if "lever.co" in host:
        return "Lever"
    labels = {
        "greenhouse-lever": "Greenhouse / Lever search",
        "google-jobs": "Google Jobs",
        "wellfound": "Wellfound",
        "linkedin": "LinkedIn",
        "indeed": "Indeed",
        "naukri": "Naukri",
    }
    return labels.get(source, source.replace("-", " ").title() or "Unknown")


def experience_band(title, experience):
    """Broad filter group based only on the employer's stated level/years."""
    text = f"{title} {experience}".lower()
    if re.search(r"entry|junior|intern|trainee|fresher", text):
        return "Entry"
    if re.search(r"senior|staff|lead|principal|architect", text):
        return "Senior"
    years = years_required(text)
    if years:
        lo, hi = years
        if hi <= 2:
            return "Entry"
        if lo >= 6:
            return "Senior"
        return "Mid"
    return "Not stated"


# ---------------------------------------------------------------- scoring
def score_job(rec, cfg):
    """Deterministic 0-100 score with a written reason for every component.

    Qualitative review (resume fit, project relevance) is done by Claude in the
    chat on top of this baseline, so no API credits are used.
    """
    text = f"{rec['title']} {rec['description']}".lower()
    title = rec["title"].lower()
    pts, why = {}, []

    # Flutter and Dart (30)
    s = 0
    if "flutter" in title:
        s += 18
    elif "flutter" in text:
        s += 10
    if "dart" in text:
        s += 6
    if "flutter" in text and "dart" in text:
        s += 6
    elif "flutter" in title:
        s += 3
    pts["Flutter/Dart"] = min(s, 30)
    why.append(f"Flutter/Dart {pts['Flutter/Dart']}/30")

    # Experience relevance (10) - uses candidate years only if the user supplied them
    cand = cfg["candidate"].get("experience_years")
    req = years_required(text)
    if cand is None:
        pts["Experience"] = 5
        why.append("Experience 5/10 (neutral: your years of experience are not set in config.json)")
    elif req is None:
        pts["Experience"] = 7
        why.append("Experience 7/10 (no years requirement stated)")
    else:
        lo, hi = req
        if lo <= cand <= hi + 1:
            pts["Experience"] = 10
        elif cand < lo:
            pts["Experience"] = max(0, 10 - 3 * (lo - cand))
        else:
            pts["Experience"] = 7
        why.append(f"Experience {pts['Experience']}/10 (asks {lo}-{hi} yrs, you have {cand})")

    # Architecture and state management (10)
    arch = [k for k in SKILL_GROUPS["state_arch"] if re.search(rf"(?<![a-z]){k}(?![a-z])", text)]
    pts["Architecture"] = min(10, 4 * len(arch))
    why.append(f"Architecture/state mgmt {pts['Architecture']}/10 ({', '.join(arch) or 'none mentioned'})")

    # Firebase and API (10)
    fa = [k for k in SKILL_GROUPS["firebase_api"] if re.search(rf"(?<![a-z]){re.escape(k)}(?![a-z])", text)]
    pts["Firebase/API"] = min(10, 4 * len(fa))
    why.append(f"Firebase/API {pts['Firebase/API']}/10 ({', '.join(fa) or 'none mentioned'})")

    # Android / native (10)
    an = [k for k in SKILL_GROUPS["android_native"] if re.search(rf"(?<![a-z]){re.escape(k)}(?![a-z])", text)]
    pts["Android/native"] = min(10, 4 * len(an))
    why.append(f"Android/native {pts['Android/native']}/10 ({', '.join(an) or 'none mentioned'})")

    # Salary (10)
    sal = parse_salary_lpa(rec.get("salary_raw"))
    pmin, pmax = cfg["salary"]["priority_min_lpa"], cfg["salary"]["priority_max_lpa"]
    floor = cfg["salary"]["acceptable_min_lpa"]
    if sal is None:
        pts["Salary"] = 5
        why.append("Salary 5/10 (not disclosed or not in INR - not estimated)")
    else:
        lo, hi = sal
        if hi >= pmin and lo <= pmax:
            pts["Salary"] = 10
        elif hi >= floor:
            pts["Salary"] = 7
        else:
            pts["Salary"] = 2
        why.append(f"Salary {pts['Salary']}/10 (listed {lo:g}-{hi:g} LPA vs target {pmin}-{pmax})")

    # Location (10): keep the India search strong while allowing the user's
    # requested worldwide remote, UAE, and US opportunities into the tracker.
    loc = f"{rec['location']} {rec['work_arrangement']}".lower()
    region = inferred_region(rec.get("location", ""))
    if any(m in loc for m in INDIA_MARKERS):
        pts["Location"] = 10
        why.append("Location 10/10 (India)")
    elif region in ("United States", "United Arab Emirates"):
        pts["Location"] = 8
        why.append(f"Location 8/10 ({region}; check work authorization/visa details)")
    elif "worldwide" in loc or "globally remote" in loc:
        pts["Location"] = 10
        why.append("Location 10/10 (employer says worldwide remote)")
    elif "remote" in loc:
        pts["Location"] = 8
        why.append("Location 8/10 (remote; eligible hiring country must be checked)")
    else:
        pts["Location"] = 0
        why.append("Location 0/10 (outside current target markets)")

    # Seniority (10)
    if re.search(r"intern|trainee|fresher", title):
        pts["Seniority"] = 2
    elif re.search(r"lead|principal|staff|architect|manager|head|director|vp\b", title):
        pts["Seniority"] = 3
    elif "senior" in title or re.search(r"\bsr\b", title):
        pts["Seniority"] = 8
    elif re.search(r"junior|jr\b|associate", title):
        pts["Seniority"] = 7
    else:
        pts["Seniority"] = 10
    why.append(f"Seniority {pts['Seniority']}/10 (from title)")

    total = sum(pts.values())
    if total >= 85:
        cat = "Excellent Match"
    elif total >= 70:
        cat = "Good Match"
    elif total >= 50:
        cat = "Moderate Match"
    else:
        cat = "Not Recommended"
    return total, cat, "; ".join(why)


# ---------------------------------------------------------------- ingest
def build_record(raw, source, cfg):
    title = str(pick(raw, "title") or "").strip()
    company = str(pick(raw, "company") or "").strip()
    if isinstance(pick(raw, "company"), dict):
        company = str(pick(raw, "company").get("name", "")).strip()
    loc = pick(raw, "location")
    loc = (loc.get("name") or loc.get("text") or "") if isinstance(loc, dict) else (loc or "")
    desc = strip_html(str(pick(raw, "description") or ""))
    salary_raw = pick(raw, "salary")
    posted = parse_date(pick(raw, "posted"))
    arr_text = f"{loc} {title} {desc[:600]}"
    job_url = str(pick(raw, "url") or "").strip()
    source_url = str(pick(raw, "source_url") or job_url).strip()
    explicitly_verified = (
        source in ("employer-web-verified", "employer-verified-web")
        or (source == "public-dashboard-seed" and raw.get("verification_status") == "verified")
    )
    experience = str(pick(raw, "experience") or "").strip()
    rec = {
        "title": title, "company": company, "location": str(loc).strip(),
        "url": job_url,
        "source_url": source_url,
        "source_platform": str(pick(raw, "source_platform") or raw.get("source")
                                 or source_platform_label(source, source_url)).strip(),
        "source_job_id": str(pick(raw, "id") or "").strip(),
        "description": desc, "salary_raw": salary_raw,
        "salary": json.dumps(salary_raw) if isinstance(salary_raw, dict) else (str(salary_raw) if salary_raw else "Not disclosed"),
        "work_arrangement": str(pick(raw, "work_arrangement") or detect_arrangement(arr_text)).strip(),
        "country_region": str(pick(raw, "country_region") or inferred_region(str(loc))).strip(),
        "experience_required": experience,
        "experience_level": str(pick(raw, "experience_level") or experience).strip(),
        "experience_band": str(pick(raw, "experience_band") or experience_band(title, experience)).strip(),
        "visa_sponsorship": str(pick(raw, "visa_sponsorship") or "Not stated").strip(),
        "visa_notes": str(pick(raw, "visa_notes") or "").strip(),
        "application_deadline": str(pick(raw, "application_deadline") or "").strip(),
        "verified_date": (str(pick(raw, "verified_date") or date.today().isoformat()).strip()
                          if source in ("employer-web-verified", "employer-verified-web")
                          else str(pick(raw, "verified_date") or "").strip()
                          if explicitly_verified else ""),
        "verification_status": "verified" if explicitly_verified else "unverified",
        "verification_note": "",
        "skills_found": skills_found(f"{title} {desc}"),
        "company_website": str(pick(raw, "website") or ""),
        "recruiter": str(pick(raw, "recruiter") or ""),
        "posted_date": posted.isoformat() if posted else "",
        "source": source,
    }
    return rec


def title_relevant(title, cfg):
    t = title.lower()
    return any(k.lower() in t for k in cfg["search"]["title_keywords"])


def ingest_items(raw_items, source, cfg=None):
    cfg = cfg or load_config()
    store = load_store()
    if isinstance(raw_items, dict):
        raw_items = raw_items.get("items") or raw_items.get("data") or [raw_items]
    seen = {k for r in store.values() for k in r["dedupe_keys"]}
    stats = {"read": 0, "added": 0, "duplicate": 0, "irrelevant": 0, "stale": 0,
             "outside_targets": 0, "invalid": 0, "invalid_identity": 0,
             "invalid_placeholder": 0, "placeholder_description": 0,
             "needs_review_added": 0, "missing_apply_url": 0, "unverified_added": 0}
    today = date.today()
    for raw in raw_items:
        stats["read"] += 1
        if not isinstance(raw, dict):
            stats["invalid"] += 1
            stats["invalid_identity"] += 1
            continue
        rec = build_record(raw, source, cfg)
        parsed_url = urlparse(rec["url"])
        has_apply_url = parsed_url.scheme in {"https", "http"} and bool(parsed_url.netloc)
        parsed_source_url = urlparse(rec["source_url"])
        has_source_url = parsed_source_url.scheme in {"https", "http"} and bool(parsed_source_url.netloc)
        placeholder_description = re.search(
            r"sample description for a .* role|real listings include the full job description",
            rec["description"], re.IGNORECASE,
        )
        if not rec["title"] and not rec["company"] and not rec["description"]:
            stats["invalid"] += 1
            stats["invalid_identity"] += 1
            continue
        if not title_relevant(rec["title"] or rec["description"], cfg):
            stats["irrelevant"] += 1
            continue
        incomplete_fields = []
        inherited_review = source == "public-dashboard-seed" and bool(raw.get("needs_review"))
        if inherited_review:
            incomplete_fields.append(str(raw.get("verification_note") or
                                          "Previous sync marked this source result for review."))
        if placeholder_description:
            stats["placeholder_description"] += 1
            # Placeholder records are not job leads and must not enter either tracker
            # or public listing data. Keep a dedicated counter for the sync report.
            stats["invalid"] += 1
            stats["invalid_placeholder"] += 1
            continue
        if not rec["title"]:
            incomplete_fields.append("Role title not provided by source.")
        if not rec["company"]:
            incomplete_fields.append("Company name not provided by source.")
        if not rec["location"]:
            incomplete_fields.append("Location not provided by source.")
        if not has_apply_url:
            rec["url"] = ""
            stats["missing_apply_url"] += 1
        if not has_source_url:
            rec["source_url"] = rec["url"] if has_apply_url else ""
        if not has_apply_url:
            incomplete_fields.append("No valid apply URL was returned; review the source listing before applying.")
        needs_review = bool(incomplete_fields)
        if needs_review:
            rec["verification_status"] = "unverified"
            rec["verified_date"] = ""
        if rec["verification_status"] != "verified" and not incomplete_fields:
            incomplete_fields.append("Collected from a job source; not manually verified. Confirm details before applying.")
        rec["verification_note"] = " ".join(incomplete_fields)
        rec["needs_review"] = needs_review
        if rec["posted_date"]:
            age = (today - date.fromisoformat(rec["posted_date"])).days
            if age > cfg["search"]["max_age_days"]:
                stats["stale"] += 1
                continue
        keys = dedupe_keys(rec)
        if keys & seen:
            stats["duplicate"] += 1
            continue
        score, cat, reasons = score_job(rec, cfg)
        if rec["location"] and not location_is_eligible(rec, cfg):
            stats["outside_targets"] += 1
            continue
        job_id = next_job_id(store)
        rec.update({
            "job_id": job_id, "match_score": score, "match_category": cat,
            "score_reasons": reasons, "dedupe_keys": sorted(keys),
            "date_discovered": today.isoformat(), "date_applied": "",
            "status": "Shortlisted" if score >= cfg["search"]["shortlist_min_score"] else "Discovered",
            "resume_version": "", "cover_letter": "", "follow_up_date": "",
            "approved_at": "",
        })
        store[job_id] = rec
        seen |= keys
        stats["added"] += 1
        if rec["verification_status"] != "verified":
            stats["unverified_added"] += 1
        if rec["needs_review"]:
            stats["needs_review_added"] += 1
    save_store(store)
    print("Ingest report:", json.dumps(stats))
    return stats


def cmd_ingest(args):
    cfg = load_config()
    with open(args.file, encoding="utf-8") as f:
        raw_items = json.load(f)
    ingest_items(raw_items, args.source, cfg)


def cmd_fetch(args):
    cfg = load_config()
    source_cfg = cfg.get("apify", {}).get("sources", {}).get(args.source)
    if source_cfg is None:
        choices = ", ".join(sorted(cfg.get("apify", {}).get("sources", {})))
        sys.exit(f"Unknown Apify source '{args.source}'. Configured sources: {choices}")
    try:
        runs = build_apify_inputs(cfg, args.source, args.limit)
    except ValueError as exc:
        sys.exit(str(exc))

    if args.limit > 100:
        sys.exit("The maximum fetch limit is 100 until the --force cost override is implemented.")

    actor_id = source_cfg["actor_id"]
    if not args.yes:
        print(f"DRY RUN — no Apify request was sent.\nActor: {actor_id}")
        print(f"Source: {args.source} | maximum billable items: {args.limit}")
        for index, run in enumerate(runs, start=1):
            if len(runs) > 1:
                print(f"Input {index}/{len(runs)} (maxItems={run['max_items']}):")
            else:
                print(f"Input (maxItems={run['max_items']}):")
            print(json.dumps(run["input"], indent=2, ensure_ascii=False))
        if not source_cfg.get("supports_posted_filter", False):
            print("Note: this Actor has no posted-within-days input; local date validation is required.")
        print("Pass --yes to start this Actor run.")
        return

    if not source_cfg.get("supports_posted_filter", False):
        sys.exit(
            f"No Apify request was sent: '{args.source}' has no Actor-side 7-day posting filter. "
            "A verified output-date field and local filter are needed before live runs from this source."
        )

    token = os.environ.get("APIFY_TOKEN")
    if not token:
        sys.exit(
            "APIFY_TOKEN is missing. Create an Apify API token, then set it in this terminal:\n"
            "  export APIFY_TOKEN='your-token'\n"
            "Run the fetch command again after setting it. The token is read only from the environment."
        )

    all_items = []
    for index, run in enumerate(runs, start=1):
        if len(runs) > 1:
            print(f"Starting {args.source} query {index}/{len(runs)} (max {run['max_items']} items).")
        all_items.extend(fetch_apify_input(
            actor_id, run["input"], run["max_items"], token, cfg
        ))
    ingest_items(all_items, args.source, cfg)


# ---------------------------------------------------------------- workflow
def get_job(store, job_id):
    if job_id not in store:
        sys.exit(f"Unknown job id {job_id}. Run `list` to see ids.")
    return store[job_id]


def cmd_list(args):
    store = load_store()
    rows = [r for r in store.values()
            if (not args.status or r["status"] == args.status) and r["match_score"] >= args.min_score]
    rows.sort(key=lambda r: (-r["match_score"], r.get("posted_date", "")), reverse=False)
    for r in rows:
        print(f"{r['job_id']}  {r['match_score']:>3}  {r['status']:<16} {r['company'][:24]:<24} "
              f"{r['title'][:40]:<40} {r['location'][:22]}")
    print(f"{len(rows)} job(s)")


def packet_path(rec):
    return APPS_DIR / f"{rec['job_id']}_{norm(rec['company']).replace(' ', '-')}.md"


def cmd_show(args):
    r = get_job(load_store(), args.job_id)
    for k in ["job_id", "title", "company", "location", "work_arrangement", "salary",
              "country_region", "experience_level", "visa_sponsorship", "visa_notes",
              "application_deadline", "posted_date", "url", "source_platform", "source_url",
              "source", "user_reported_applied", "application_recording_note",
              "date_applied", "follow_up_date", "match_score", "match_category",
              "score_reasons", "skills_found", "status"]:
        print(f"{k}: {r.get(k, '')}")


def cmd_export_review(args):
    """Print one job's review packet. Does not approve or submit."""
    r = get_job(load_store(), args.job_id)
    path = packet_path(r)
    details = [
        "job_id", "title", "company", "location", "country_region", "work_arrangement", "salary",
        "experience_level", "visa_sponsorship", "visa_notes", "application_deadline",
        "posted_date", "url", "source_platform", "source_url", "source",
        "user_reported_applied", "application_recording_note", "date_applied",
        "follow_up_date", "match_score", "match_category",
        "skills_found", "status", "approved_at",
    ]
    print(f"=== Job details ({args.job_id}) ===")
    for k in details:
        print(f"{k}: {r.get(k, '')}")
    print("\n=== Score reasons ===")
    print(r.get("score_reasons") or "(none)")
    print("\n=== Packet file path ===")
    print(path)
    print("\n=== Packet contents ===")
    if path.exists():
        print(path.read_text(encoding="utf-8"))
    else:
        print(f"(not created yet — run: python3 jobhunter.py prepare {args.job_id})")
    print("This command does not approve or submit. Review, then run prepare/approve if ready.")


def cmd_prepare(args):
    """Create the application packet and move the job to Pending Approval."""
    store = load_store()
    r = get_job(store, args.job_id)
    if r.get("user_reported_applied"):
        sys.exit(f"{args.job_id} is marked as previously applied. Use record-existing-application "
                 "to log the already-submitted application and its actual date.")
    if r["status"] in ("Applied", "Interview", "Rejected"):
        sys.exit(f"{args.job_id} is already '{r['status']}'. Not preparing again.")
    APPS_DIR.mkdir(exist_ok=True)
    path = packet_path(r)
    if not path.exists():
        path.write_text(
            f"# {r['title']} - {r['company']}\n\n"
            f"- Source platform: {r.get('source_platform') or source_platform_label(r.get('source', ''), r.get('url', ''))}\n"
            f"- Source listing: {r.get('source_url') or r['url']}\n"
            f"- Application URL (official listing): {r['url']}\n- Location: {r['location']} ({r['work_arrangement']})\n"
            f"- Experience: {r.get('experience_level') or r.get('experience_required') or 'Not stated'}\n"
            f"- Visa sponsorship: {r.get('visa_sponsorship') or 'Not stated'}\n"
            f"- Salary listed: {r['salary']}\n- Match: {r['match_score']} ({r['match_category']})\n"
            f"- Why: {r['score_reasons']}\n- Skills in posting: {', '.join(r['skills_found'])}\n\n"
            "## Resume version\nTODO (Claude recommends one, based on your real resume)\n\n"
            "## Cover letter\nTODO (draft only from facts in your resume)\n\n"
            "## Screening answers\nTODO (anything not in your resume is marked ASK-USER, never guessed)\n\n"
            "## Recruiter message\nTODO (optional)\n\n"
            "## Approval\nNot approved. Run: python jobhunter.py approve " + r["job_id"] + "\n",
            encoding="utf-8")
    r["status"] = "Pending Approval"
    r["cover_letter"] = str(path.relative_to(ROOT))
    save_store(store)
    print(f"Prepared {args.job_id}. Packet: {path}\nStatus: Pending Approval")


def cmd_approve(args):
    """Record explicit human approval for ONE job. This does not submit anything."""
    store = load_store()
    r = get_job(store, args.job_id)
    if r["status"] != "Pending Approval":
        sys.exit(f"{args.job_id} is '{r['status']}', not 'Pending Approval'. Run `prepare` first.")
    r["status"] = "Ready to Apply"
    r["approved_at"] = datetime.now().isoformat(timespec="seconds")
    save_store(store)
    print(f"Approved {args.job_id}. Submit it yourself (or approve the browser step), "
          f"then run: mark-applied {args.job_id} --confirm-submitted")


def cmd_mark_applied(args):
    store = load_store()
    r = get_job(store, args.job_id)
    if r["status"] == "Applied" or r["date_applied"]:
        sys.exit(f"{args.job_id} was already applied on {r['date_applied']}. Refusing duplicate.")
    if r["status"] != "Ready to Apply" or not r["approved_at"]:
        sys.exit("Blocked: job has no recorded approval. Run prepare -> approve first.")
    if not args.confirm_submitted:
        sys.exit("Add --confirm-submitted once the application was actually submitted.")
    r["status"] = "Applied"
    r["date_applied"] = date.today().isoformat()
    r["follow_up_date"] = date.fromordinal(date.today().toordinal() + 7).isoformat()
    save_store(store)
    print(f"Recorded {args.job_id} as Applied. Follow-up set for {r['follow_up_date']}.")


def cmd_record_existing_application(args):
    """Record an application the user already submitted on an external website."""
    if not args.confirm_submitted:
        sys.exit("Blocked: this only records an application already submitted elsewhere. "
                 "Pass --confirm-submitted to confirm it was sent.")
    try:
        applied_on = date.fromisoformat(args.applied_date)
    except ValueError:
        sys.exit("Use --applied-date YYYY-MM-DD with the actual submission date.")
    if applied_on > date.today():
        sys.exit("Applied date cannot be in the future.")
    store = load_store()
    r = get_job(store, args.job_id)
    if r["status"] == "Applied" or r.get("date_applied"):
        sys.exit(f"{args.job_id} is already recorded as Applied. Refusing duplicate.")
    r["status"] = "Applied"
    r["date_applied"] = applied_on.isoformat()
    r["follow_up_date"] = date.fromordinal(applied_on.toordinal() + 7).isoformat()
    r["user_reported_applied"] = False
    r["application_recording_note"] = "User-confirmed prior submission on an external website."
    save_store(store)
    print(f"Recorded {args.job_id} as Applied for {r['date_applied']}. "
          f"Follow-up date: {r['follow_up_date']}. No application was submitted by this command.")


def cmd_set_status(args):
    store = load_store()
    r = get_job(store, args.job_id)
    if args.status not in STATUSES:
        sys.exit(f"Status must be one of: {', '.join(STATUSES)}")
    if args.status in ("Applied", "Ready to Apply"):
        sys.exit("Use approve / mark-applied for these statuses so the approval gate is kept.")
    r["status"] = args.status
    save_store(store)
    print(f"{args.job_id} -> {args.status}")


DASHBOARD_HTML = (ROOT / "dashboard_template.html").read_text(encoding="utf-8")

def cmd_dashboard(args):
    """Write a local dashboard or a privacy-safe GitHub Pages copy."""
    store = load_store()
    github_pages = bool(getattr(args, "github_pages", False))
    jobs = []
    for rec in sorted(store.values(), key=lambda r: -r.get("match_score", 0)):
        verification_status = rec.get("verification_status") or (
            "verified" if rec.get("source") in ("employer-web-verified", "employer-verified-web")
            else "unverified")
        if github_pages:
            apply_url = urlparse(str(rec.get("url") or ""))
            if (verification_status != "verified" or rec.get("needs_review")
                    or apply_url.scheme not in {"https", "http"} or not apply_url.netloc):
                continue
        jobs.append({
            "job_id": rec.get("job_id", ""),
            "match_score": None if github_pages else rec.get("match_score", 0),
            "match_category": "Unscored" if github_pages else rec.get("match_category", ""),
            "status": "Discovered" if github_pages else rec.get("status", ""),
            "user_reported_applied": False if github_pages else bool(rec.get("user_reported_applied", False)),
            "date_applied": "" if github_pages else rec.get("date_applied", ""),
            "follow_up_date": "" if github_pages else rec.get("follow_up_date", ""),
            "company": rec.get("company", ""),
            "title": rec.get("title", ""),
            "location": rec.get("location", ""),
            "country_region": rec.get("country_region") or inferred_region(rec.get("location", "")),
            "salary": rec.get("salary", "Not disclosed"),
            "source": rec.get("source", ""),
            "source_platform": rec.get("source_platform") or source_platform_label(
                rec.get("source", ""), rec.get("source_url") or rec.get("url")),
            "source_url": rec.get("source_url") or rec.get("url", ""),
            "url": rec.get("url", ""),
            "work_arrangement": rec.get("work_arrangement", "Not stated"),
            "experience_required": rec.get("experience_required", ""),
            "experience_level": rec.get("experience_level") or rec.get("experience_required") or "Not stated",
            "experience_band": rec.get("experience_band") or experience_band(
                rec.get("title", ""), rec.get("experience_required", "")),
            "visa_sponsorship": rec.get("visa_sponsorship", "Not stated"),
            "visa_notes": rec.get("visa_notes", ""),
            "application_deadline": rec.get("application_deadline", ""),
            "verified_date": rec.get("verified_date", "") if verification_status == "verified" else "",
            "verification_status": verification_status,
            "verification_note": rec.get("verification_note", ""),
            "needs_review": bool(rec.get("needs_review", False)),
            "posted_date": rec.get("posted_date", ""),
            "description": rec.get("description", ""),
            "skills_found": rec.get("skills_found", []),
        })
        if github_pages:
            for private_field in ("user_reported_applied", "date_applied", "follow_up_date"):
                jobs[-1].pop(private_field, None)
    payload = json.dumps(jobs, ensure_ascii=False).replace("<", "\\u003c")
    statuses = json.dumps(STATUSES)
    html = (DASHBOARD_HTML
            .replace("__JOBS_JSON__", payload)
            .replace("__STATUSES_JSON__", statuses)
            .replace("__PUBLIC_MODE__", "true" if github_pages else "false"))
    if github_pages:
        pages_dir = ROOT / "docs"
        pages_dir.mkdir(exist_ok=True)
        output_path = pages_dir / "index.html"
    else:
        output_path = DASHBOARD_PATH
    output_path.write_text(html, encoding="utf-8")
    mode = "privacy-safe GitHub Pages site" if github_pages else "offline dashboard"
    print(f"Wrote {output_path} ({len(jobs)} job(s); {mode}).")


def cmd_summary(args):
    store = load_store()
    today = date.today().isoformat()
    by_status = {}
    for r in store.values():
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
    print(f"Daily summary {today}")
    print(f"Total tracked: {len(store)}  |  new today: "
          f"{sum(1 for r in store.values() if r['date_discovered'] == today)}")
    print("By status:", json.dumps(by_status))
    print("Score 70+: ", sum(1 for r in store.values() if r["match_score"] >= 70))
    print("\nAwaiting your approval:")
    pend = [r for r in store.values() if r["status"] == "Pending Approval"]
    for r in pend:
        print(f"  {r['job_id']} {r['match_score']} {r['company']} - {r['title']}")
    if not pend:
        print("  (none)")
    due = [r for r in store.values() if r["follow_up_date"] and r["follow_up_date"] <= today
           and r["status"] == "Applied"]
    if due:
        print("\nFollow-ups due:")
        for r in due:
            print(f"  {r['job_id']} {r['company']} - {r['title']} (due {r['follow_up_date']})")


def main():
    p = argparse.ArgumentParser(description="Flutter Job Hunter")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("fetch", help="fetch jobs from a configured Apify Actor")
    s.add_argument("--source", required=True, help="configured Apify source name")
    s.add_argument("--limit", type=int, default=20, help="maximum billable job results (default: 20)")
    s.add_argument("--yes", action="store_true", help="start the paid Apify Actor run")
    s.set_defaults(fn=cmd_fetch)
    s = sub.add_parser("ingest", help="ingest an Apify dataset JSON file")
    s.add_argument("file")
    s.add_argument("--source", required=True, help="e.g. greenhouse-lever, linkedin, indeed")
    s.set_defaults(fn=cmd_ingest)
    s = sub.add_parser("list")
    s.add_argument("--status", choices=STATUSES)
    s.add_argument("--min-score", type=int, default=0)
    s.set_defaults(fn=cmd_list)
    for name, fn in [("show", cmd_show), ("prepare", cmd_prepare), ("approve", cmd_approve),
                     ("export-review", cmd_export_review)]:
        s = sub.add_parser(name)
        s.add_argument("job_id")
        s.set_defaults(fn=fn)
    s = sub.add_parser("mark-applied")
    s.add_argument("job_id")
    s.add_argument("--confirm-submitted", action="store_true")
    s.set_defaults(fn=cmd_mark_applied)
    s = sub.add_parser(
        "record-existing-application",
        help="record an application already submitted on an external site",
    )
    s.add_argument("job_id")
    s.add_argument("--applied-date", required=True, help="actual submission date (YYYY-MM-DD)")
    s.add_argument("--confirm-submitted", action="store_true")
    s.set_defaults(fn=cmd_record_existing_application)
    s = sub.add_parser("set-status")
    s.add_argument("job_id")
    s.add_argument("status")
    s.set_defaults(fn=cmd_set_status)
    s = sub.add_parser("summary")
    s.set_defaults(fn=cmd_summary)
    s = sub.add_parser("dashboard", help="write a static job dashboard")
    s.add_argument("--github-pages", action="store_true",
                   help="write a public-safe site to docs/index.html")
    s.set_defaults(fn=cmd_dashboard)
    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
