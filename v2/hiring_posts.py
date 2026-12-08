"""Bounded ingestion for India-relevant posts in the monthly HN hiring thread."""

from __future__ import annotations

import json
import ipaddress
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

import requests
from bs4 import BeautifulSoup

from v2.dedupe import canonicalize_url, extract_experience_signature, normalize_company
from v2.job_requirements import description_to_markdown
from v2.skills_extractor import extract_job_skills
from v2.sqlite_store import DB_LOCK, connect as connect_sqlite


API = "https://hn.algolia.com/api/v1"
POLL_SECONDS = 15 * 60
THREAD_TITLE = re.compile(r"Ask HN: Who is hiring\? \([A-Za-z]+ \d{4}\)")
INDIA = re.compile(r"\b(?:india|bangalore|bengaluru|hyderabad|pune|mumbai|chennai|delhi|gurugram|gurgaon|noida)\b", re.I)
WORLDWIDE = re.compile(r"\bremote\s*[-–—(,/]?\s*(?:worldwide|anywhere)\b", re.I)
ROLE = re.compile(
    r"\b(?:engineer|developer|architect|designer|scientist|manager|analyst|director|specialist|"
    r"marketer|marketing|writer|copywriter|editor|communications|public relations|graphic|"
    r"finance|financial|accountant|accounting|bookkeeper|investment|banker|sales|"
    r"customer success|customer support|support|human resources|talent acquisition|people ops|hr|"
    r"operations|administrative|legal|lawyer|counsel|teacher|educator|nurse|clinical|healthcare|medical|"
    r"researcher|product|ux|ui|intern|recruiter|lead)(?:s)?\b",
    re.I,
)
HIRING = re.compile(r"\b(?:hir(?:e|ing)|apply|opening[s]?|open roles?|looking for|join (?:us|our)|grow our team)\b", re.I)
JOB_SEEKER = re.compile(r"\b(?:i am|i['’]m) (?:a |an )?(?:software engineer|developer|looking for work|seeking|available for hire)\b|\b(?:willing to relocate|who['’]s hiring|seeking (?:a |an )?(?:job|role)|for hire)\b", re.I)
FOREIGN_ONLY = re.compile(r"\b(?:(?:us|u\.s\.|usa|united states|uk|united kingdom|canada|europe)\W{0,3}(?:only|based)\b|(?:except|excluding|outside)\s+india\b)", re.I)
CLOSED = re.compile(r"\b(?:no longer hiring|(?:the |this )?(?:position|role|opening) (?:has been filled|is filled|is closed)|applications are closed)\b", re.I)
APPLY_TEXT = re.compile(r"\b(?:apply|application|job details|view (?:the )?(?:job|role)|careers|job posting)\b", re.I)
APPLY_PATH = re.compile(r"\b(?:jobs?|careers?|apply|openings?)\b", re.I)
WORK_MODE = re.compile(r"\b(remote|hybrid|onsite|on-site|in-office|office-based)\b", re.I)
EMPLOYMENT_TYPE = re.compile(r"\b(full[ -]?time|part[ -]?time|contract(?:or)?|internship|temporary|freelance)\b", re.I)


def init_db(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS hiring_posts (
        id INTEGER PRIMARY KEY,
        company TEXT NOT NULL,
        title TEXT NOT NULL,
        location TEXT NOT NULL,
        posted_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL,
        job_id INTEGER,
        description TEXT NOT NULL DEFAULT '',
        apply_url TEXT NOT NULL DEFAULT '',
        experience_min_years REAL,
        experience_max_years REAL,
        work_mode TEXT NOT NULL DEFAULT '',
        employment_type TEXT NOT NULL DEFAULT '',
        salary TEXT NOT NULL DEFAULT '',
        seniority TEXT NOT NULL DEFAULT '',
        skills_json TEXT NOT NULL DEFAULT '[]'
    )""")
    columns = {row[1] for row in conn.execute("PRAGMA table_info(hiring_posts)")}
    for name, definition in (
        ("description", "TEXT NOT NULL DEFAULT ''"),
        ("apply_url", "TEXT NOT NULL DEFAULT ''"),
        ("experience_min_years", "REAL"),
        ("experience_max_years", "REAL"),
        ("work_mode", "TEXT NOT NULL DEFAULT ''"),
        ("employment_type", "TEXT NOT NULL DEFAULT ''"),
        ("salary", "TEXT NOT NULL DEFAULT ''"),
        ("seniority", "TEXT NOT NULL DEFAULT ''"),
        ("skills_json", "TEXT NOT NULL DEFAULT '[]'"),
    ):
        if name not in columns:
            conn.execute(f"ALTER TABLE hiring_posts ADD COLUMN {name} {definition}")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_hiring_posts_job_last_seen "
        "ON hiring_posts(job_id, last_seen_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_hiring_posts_recent_job "
        "ON hiring_posts(last_seen_at, job_id)"
    )


def _valid_public_url(value: object) -> str:
    raw = str(value or "").strip().rstrip(".,;)")
    if not raw or len(raw) > 2048 or any(char.isspace() for char in raw):
        return ""
    try:
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").casefold().rstrip(".")
        port = parsed.port
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or port not in (None, 443)
                or host in {
                    "news.ycombinator.com", "hn.algolia.com"
                } or host == "localhost" or host.endswith((".localhost", ".local"))):
            return ""
        try:
            if not ipaddress.ip_address(host).is_global:
                return ""
        except ValueError:
            pass
    except ValueError:
        return ""
    return raw


def _post_links(soup: BeautifulSoup) -> list[str]:
    links = []
    for anchor in soup.select("a[href]")[:20]:
        url = _valid_public_url(anchor.get("href"))
        if url:
            canonical = canonicalize_url(url)
            if canonical and canonical not in links:
                links.append(canonical)
    return links


def _apply_url(soup: BeautifulSoup) -> str:
    choices = []
    for index, anchor in enumerate(soup.select("a[href]")[:20]):
        url = _valid_public_url(anchor.get("href"))
        if not url:
            continue
        parsed = urlsplit(url)
        block = anchor.find_parent(["p", "li"]) or anchor.parent
        context = block.get_text(" ", strip=True) if block else ""
        previous = block.find_previous_sibling() if block else None
        if previous:
            context = f"{previous.get_text(' ', strip=True)} {context}"
        label = f"{anchor.get_text(' ', strip=True)} {context}"
        score = 4 if APPLY_TEXT.search(label) else 0
        if APPLY_PATH.search(parsed.path):
            score += 2
        choices.append((score, -index, url))

    if not choices:
        return ""
    best = max(choices)
    return best[2] if best[0] > 0 or len(choices) == 1 else ""


def _plain_text_apply_url(text: str) -> str:
    choices = []
    for index, match in enumerate(re.finditer(r"https://[^\s<>\"']+", text)):
        url = _valid_public_url(match.group(0))
        if not url:
            continue
        context = text[max(0, match.start() - 140):match.start()]
        score = 4 if APPLY_TEXT.search(context) else 0
        if APPLY_PATH.search(urlsplit(url).path):
            score += 2
        choices.append((score, -index, url))
    if not choices:
        return ""
    best = max(choices)
    return best[2] if best[0] > 0 or len(choices) == 1 else ""


def _header_details(fields: list[str], description: str, title: str) -> tuple[str, str, str, str, str]:
    geography = fields[2] if len(fields) > 2 else ""
    place = geography.strip()
    header_metadata = " ".join(fields[3:])
    mode_match = WORK_MODE.search(header_metadata)
    if not mode_match:
        mode_match = re.search(r"(?im)^\s*(?:work mode|work arrangement|workplace type)\s*:\s*(remote|hybrid|onsite|on-site|in-office|office-based)", description)
    work_mode = mode_match.group(1).casefold().replace("onsite", "on-site").replace("office-based", "on-site") if mode_match else ""
    if "remote" in work_mode:
        work_mode = "remote"
    elif work_mode == "in-office":
        work_mode = "on-site"
    employment_match = EMPLOYMENT_TYPE.search(header_metadata)
    employment = employment_match.group(1).casefold().replace(" ", "-") if employment_match else ""
    if WORLDWIDE.search(geography):
        location = "Remote, Worldwide"
    elif INDIA.search(geography):
        if re.search(r"\bremote\b", geography, re.I):
            city = re.sub(r"\bremote\b|\bhybrid\b|\bon[ -]?site\b|\bonsite\b", "", place, flags=re.I).strip(" ,-|/")
            location = f"Remote, {city}" if city and city.casefold() != "india" else "Remote, India"
        else:
            location = re.sub(r"\bhybrid\b|\bon[ -]?site\b|\bonsite\b", "", place, flags=re.I).strip(" ,-|/") or "India"
    else:
        location = "Remote, Worldwide" if WORLDWIDE.search(description) else "India"
    salary_match = re.search(r"(?im)\b(?:salary|compensation|pay|ctc)\s*[:\-]\s*([^\n.;]{2,100})", description)
    salary = salary_match.group(1).strip() if salary_match else ""
    seniority_match = re.search(r"\b(intern|junior|entry[ -]?level|mid[ -]?level|senior|staff|principal|lead)\b", title, re.I)
    seniority = seniority_match.group(1).replace("-", " ").title() if seniority_match else ""
    return location, work_mode, employment, salary, seniority


def _get_json(route: str, *, params=None):
    with requests.get(f"{API}/{route}", params=params, timeout=(4, 8),
                      stream=True, allow_redirects=False) as response:
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("Unexpected hiring feed response.")
        body = bytearray()
        for chunk in response.iter_content(chunk_size=65536):
            if len(body) + len(chunk) > 2 * 1024 * 1024:
                raise ValueError("Hiring feed response exceeds the size limit.")
            body.extend(chunk)
    return json.loads(body)


def _lead(item: dict, thread_id: int) -> dict | None:
    if item.get("parent_id") != thread_id or item.get("type") != "comment" or type(item.get("id")) is not int:
        return None
    raw = item.get("text")
    if (not isinstance(raw, str) or not 30 <= len(raw) <= 16_000
            or not (INDIA.search(raw) or WORLDWIDE.search(raw))):
        return None
    soup = BeautifulSoup(raw, "html.parser")
    for node in soup.select("script, style, template"):
        node.decompose()
    text = " ".join(soup.get_text(" ", strip=True).split())
    if JOB_SEEKER.search(text) or FOREIGN_ONLY.search(text) or CLOSED.search(text) or not HIRING.search(text):
        return None

    # Keep links and line structure from the comment body for detail rendering.
    links = _post_links(soup)
    apply_url = _apply_url(soup)
    description = description_to_markdown(soup)
    first_paragraph = re.match(r"(?is)^\s*<p\b[^>]*>(.*?)</p\s*>", raw)
    headline_html = (
        first_paragraph.group(1)
        if first_paragraph
        else re.split(r"<p\b|<br\b", raw, maxsplit=1, flags=re.I)[0]
    )
    headline = BeautifulSoup(headline_html, "html.parser").get_text(" ", strip=True)
    fields = re.split(r"\s*\|\s*", headline, maxsplit=4)
    structured_listing = len(fields) >= 3
    if structured_listing:
        company, title = fields[:2]
        geography = fields[2]
    else:
        match = re.match(r"(.{2,80}?) is (?:currently )?hiring\b", headline, re.I)
        role = re.search(r"\b(?:looking for|hiring)\s+(?:an?\s+)?([^.!?:]{3,100})", text, re.I)
        if not match or not role:
            return None
        company, title, geography = match[1], role[1], headline[:250]
        # In prose, the first clause may specify coverage before giving a role.
        if not ROLE.search(title):
            role = re.search(r"\blooking for\s+(?:an?\s+)?([^.!?:]{3,100})", text, re.I)
            title = role[1] if role else ""
    if (not 1 <= len(company.strip()) <= 100 or not 3 <= len(title.strip()) <= 170
            or company.startswith(("http:", "https:"))
            or (not structured_listing and not ROLE.search(title))
            or "@" in company or "@" in title):
        return None
    if not (INDIA.search(geography) or WORLDWIDE.search(geography)
            or INDIA.search(text) or WORLDWIDE.search(text)):
        return None
    location, work_mode, employment, salary, seniority = _header_details(
        fields, description, title,
    )
    try:
        published = datetime.fromtimestamp(item["created_at_i"], tz=timezone.utc)
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None
    if published > datetime.now(timezone.utc):
        return None
    experience_min, experience_max = extract_experience_signature(
        f"{' '.join(fields[3:])} {description}"
    )
    skills = extract_job_skills(description)
    if not apply_url:
        apply_url = _plain_text_apply_url(text)
    if apply_url:
        canonical_apply = canonicalize_url(apply_url)
        if canonical_apply and canonical_apply not in links:
            links.append(canonical_apply)
    return {
        "id": item["id"], "company": company.strip(), "title": title.strip(),
        "location": location, "posted_at": published.isoformat(), "links": links,
        "description": description, "apply_url": apply_url,
        "experience_min_years": experience_min, "experience_max_years": experience_max,
        "work_mode": work_mode, "employment_type": employment, "salary": salary,
        "seniority": seniority, "skills": skills,
    }


def scan(
    db_path: str | Path,
    on_leads: Callable[[list[dict]], dict[int, int]] | None = None,
) -> int:
    search = _get_json("search_by_date", params={
        "query": "Who is hiring", "tags": "story,author_whoishiring", "hitsPerPage": 5,
    })
    thread_id = next((int(hit["objectID"]) for hit in search["hits"]
                      if hit.get("author") == "whoishiring" and THREAD_TITLE.fullmatch(hit.get("title") or "")
                      and re.fullmatch(r"\d{1,12}", str(hit.get("objectID")))), None)
    if thread_id is None:
        raise ValueError("No official HN hiring thread found.")
    thread = _get_json(f"items/{thread_id}")
    children = thread.get("children")
    if (thread.get("id") != thread_id or thread.get("author") != "whoishiring"
            or not THREAD_TITLE.fullmatch(thread.get("title") or "") or not isinstance(children, list)):
        raise ValueError("Unexpected hiring thread payload.")
    leads = {lead["id"]: lead for child in children if isinstance(child, dict)
             if (lead := _lead(child, thread_id)) is not None}
    job_ids = on_leads(list(leads.values())) if on_leads and leads else {}
    job_ids = job_ids if isinstance(job_ids, dict) else {}
    seen_at = datetime.now(timezone.utc).isoformat()
    with DB_LOCK, connect_sqlite(db_path) as conn:
        existing = {row[0] for row in conn.execute("SELECT id FROM hiring_posts")}
        conn.executemany("DELETE FROM hiring_posts WHERE id=?", [(post_id,) for post_id in existing - leads.keys()])
        for lead in leads.values():
            job_id = job_ids.get(lead["id"])
            if job_id is None and lead["links"]:
                marks = ",".join("?" for _ in lead["links"])
                matches = conn.execute(f"""SELECT j.id, j.title, j.company FROM canonical_opportunities c
                    JOIN jobs j ON j.canonical_opportunity_id=c.id
                    WHERE c.canonical_url IN ({marks}) AND j.source_owner_user_id IS NULL
                    ORDER BY j.last_seen_at DESC, j.id DESC LIMIT 15""", lead["links"]).fetchall()
                headline = re.sub(r"\W+", " ", lead["title"].casefold()).strip()
                employer = normalize_company(lead["company"])
                job_id = next((row[0] for row in matches if employer == normalize_company(row[2])
                               and headline == re.sub(r"\W+", " ", row[1].casefold()).strip()), None)
            conn.execute("""INSERT INTO hiring_posts (
                id,company,title,location,posted_at,last_seen_at,job_id,description,apply_url,
                experience_min_years,experience_max_years,work_mode,employment_type,salary,seniority,skills_json
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET company=excluded.company,
                title=excluded.title,location=excluded.location,posted_at=excluded.posted_at,
                last_seen_at=excluded.last_seen_at,job_id=excluded.job_id,
                description=excluded.description,apply_url=excluded.apply_url,
                experience_min_years=excluded.experience_min_years,
                experience_max_years=excluded.experience_max_years,work_mode=excluded.work_mode,
                employment_type=excluded.employment_type,salary=excluded.salary,
                seniority=excluded.seniority,skills_json=excluded.skills_json""",
                (lead["id"], lead["company"], lead["title"], lead["location"], lead["posted_at"], seen_at,
                 job_id, lead["description"], lead["apply_url"], lead["experience_min_years"],
                 lead["experience_max_years"], lead["work_mode"], lead["employment_type"],
                 lead["salary"], lead["seniority"], json.dumps(lead["skills"], ensure_ascii=False)))
    return len(leads)


def recent(db_path: str | Path, user_id: int | None = None, is_admin: bool = False) -> list[dict]:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    evaluation_join = ""
    evaluation = "NULL,NULL,NULL,NULL"
    params: list[object] = []
    if user_id is not None:
        if is_admin:
            evaluation_join = """
                LEFT JOIN user_job_evaluations ue ON ue.job_id=j.id AND ue.user_id=?
                LEFT JOIN job_evaluations ge ON ge.job_id=j.id
            """
            params.append(int(user_id))
            evaluation = (
                "COALESCE(ue.score,ge.score),COALESCE(ue.match,ge.match),"
                "COALESCE(ue.alertable,ge.alertable),COALESCE(ue.reasons_json,ge.reasons_json),"
                "COALESCE(ue.experience_min_years,ge.experience_min_years),"
                "COALESCE(ue.experience_max_years,ge.experience_max_years)"
            )
        else:
            evaluation_join = "LEFT JOIN user_job_evaluations e ON e.job_id=j.id AND e.user_id=?"
            params.append(int(user_id))
            evaluation = (
                "e.score,e.match,e.alertable,e.reasons_json,"
                "e.experience_min_years,e.experience_max_years"
            )
    else:
        evaluation += ",NULL,NULL"
    params.append(cutoff)
    with connect_sqlite(db_path) as conn:
        rows = conn.execute(f"""SELECT p.id,p.company,p.title,p.location,p.posted_at,p.job_id,
                p.description,p.apply_url,p.experience_min_years,p.experience_max_years,
                p.work_mode,p.employment_type,p.salary,p.seniority,p.skills_json,{evaluation}
            FROM hiring_posts p LEFT JOIN jobs j ON j.id=p.job_id AND j.source_owner_user_id IS NULL
            {evaluation_join}
            WHERE p.last_seen_at>=? ORDER BY p.posted_at DESC,p.id DESC LIMIT 60""", params).fetchall()
    fields = ("id", "company", "title", "location", "posted_at", "job_id", "description", "apply_url",
              "experience_min_years", "experience_max_years", "work_mode", "employment_type", "salary",
              "seniority", "skills_json", "score", "match", "alertable", "reasons_json",
              "evaluated_experience_min_years", "evaluated_experience_max_years")
    posts = []
    for row in rows:
        post = dict(zip(fields, row))
        try:
            post["skills"] = json.loads(post.pop("skills_json") or "[]")
        except (TypeError, json.JSONDecodeError):
            post["skills"] = []
        try:
            post["match_reasons"] = json.loads(post.pop("reasons_json") or "[]")
        except (TypeError, json.JSONDecodeError):
            post["match_reasons"] = []
        post["match_score"] = post.pop("score")
        if post["match_score"] is not None:
            post["experience_min_years"] = post.pop("evaluated_experience_min_years")
            post["experience_max_years"] = post.pop("evaluated_experience_max_years")
        else:
            post.pop("evaluated_experience_min_years")
            post.pop("evaluated_experience_max_years")
        posts.append({**post, "post_url": f"https://news.ycombinator.com/item?id={post['id']}"})
    return posts
