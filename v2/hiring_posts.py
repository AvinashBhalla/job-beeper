"""Bounded ingestion for India-relevant posts in the monthly HN hiring thread."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import requests
from bs4 import BeautifulSoup

from v2.dedupe import canonicalize_url, normalize_company
from v2.sqlite_store import DB_LOCK, connect as connect_sqlite


API = "https://hn.algolia.com/api/v1"
POLL_SECONDS = 15 * 60
THREAD_TITLE = re.compile(r"Ask HN: Who is hiring\? \([A-Za-z]+ \d{4}\)")
INDIA = re.compile(r"\b(?:india|bangalore|bengaluru|hyderabad|pune|mumbai|chennai|delhi|gurugram|gurgaon|noida)\b", re.I)
WORLDWIDE = re.compile(r"\bremote\s*[-–—(,/]?\s*(?:worldwide|anywhere)\b", re.I)
ROLE = re.compile(r"\b(?:engineer|developer|architect|designer|scientist|manager|analyst|director|specialist|marketer|account executive|intern|recruiter|lead)(?:s)?\b", re.I)
HIRING = re.compile(r"\b(?:hir(?:e|ing)|apply|opening[s]?|open roles?|looking for|join (?:us|our)|grow our team)\b", re.I)
JOB_SEEKER = re.compile(r"\b(?:i am|i['’]m) (?:a |an )?(?:software engineer|developer|looking for work|seeking|available for hire)\b|\b(?:willing to relocate|who['’]s hiring|seeking (?:a |an )?(?:job|role)|for hire)\b", re.I)
FOREIGN_ONLY = re.compile(r"\b(?:(?:us|u\.s\.|usa|united states|uk|united kingdom|canada|europe)\W{0,3}(?:only|based)\b|(?:except|excluding|outside)\s+india\b)", re.I)
CLOSED = re.compile(r"\b(?:no longer hiring|(?:the |this )?(?:position|role|opening) (?:has been filled|is filled|is closed)|applications are closed)\b", re.I)


def init_db(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS hiring_posts (
        id INTEGER PRIMARY KEY,
        company TEXT NOT NULL,
        title TEXT NOT NULL,
        location TEXT NOT NULL,
        posted_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL,
        job_id INTEGER
    )""")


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

    headline_html = re.split(r"<p\b|<br\b", raw, maxsplit=1, flags=re.I)[0]
    headline = BeautifulSoup(headline_html, "html.parser").get_text(" ", strip=True)
    fields = re.split(r"\s*\|\s*", headline, maxsplit=4)
    if len(fields) >= 3:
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
            or company.startswith(("http:", "https:")) or not ROLE.search(title)
            or "@" in company or "@" in title):
        return None
    if INDIA.search(geography):
        if re.search(r"\bremote\b", geography, re.I):
            location = "Remote, includes India" if re.search(r"[/,].*\bindia\b", geography, re.I) else "Remote, India"
        else:
            location = "India"
    elif WORLDWIDE.search(geography):
        location = "Remote, Worldwide"
    else:
        return None
    try:
        published = datetime.fromtimestamp(item["created_at_i"], tz=timezone.utc)
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None
    if published > datetime.now(timezone.utc):
        return None
    links = []
    for anchor in soup.select("a[href]")[:12]:
        href = anchor.get("href", "")
        try:
            url = urlsplit(href) if isinstance(href, str) and len(href) <= 2048 else None
            if url and url.scheme == "https" and url.hostname and url.username is None and url.password is None and url.path.strip("/"):
                links.append(canonicalize_url(href))
        except ValueError:
            continue
    return {"id": item["id"], "company": company.strip(), "title": title.strip(),
            "location": location, "posted_at": published.isoformat(), "links": links}


def scan(db_path: str | Path) -> int:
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
    seen_at = datetime.now(timezone.utc).isoformat()
    with DB_LOCK, connect_sqlite(db_path) as conn:
        existing = {row[0] for row in conn.execute("SELECT id FROM hiring_posts")}
        conn.executemany("DELETE FROM hiring_posts WHERE id=?", [(post_id,) for post_id in existing - leads.keys()])
        for lead in leads.values():
            job_id = None
            if lead["links"]:
                marks = ",".join("?" for _ in lead["links"])
                matches = conn.execute(f"""SELECT j.id, j.title, j.company FROM canonical_opportunities c
                    JOIN jobs j ON j.canonical_opportunity_id=c.id
                    WHERE c.canonical_url IN ({marks}) AND j.source_owner_user_id IS NULL
                    ORDER BY j.last_seen_at DESC, j.id DESC LIMIT 15""", lead["links"]).fetchall()
                headline = re.sub(r"\W+", " ", lead["title"].casefold()).strip()
                employer = normalize_company(lead["company"])
                job_id = next((row[0] for row in matches if employer == normalize_company(row[2])
                               and headline == re.sub(r"\W+", " ", row[1].casefold()).strip()), None)
            conn.execute("""INSERT INTO hiring_posts (id,company,title,location,posted_at,last_seen_at,job_id)
                VALUES (?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET company=excluded.company,
                title=excluded.title,location=excluded.location,posted_at=excluded.posted_at,
                last_seen_at=excluded.last_seen_at,job_id=excluded.job_id""",
                (lead["id"], lead["company"], lead["title"], lead["location"], lead["posted_at"], seen_at, job_id))
    return len(leads)


def recent(db_path: str | Path) -> list[dict]:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    with connect_sqlite(db_path) as conn:
        rows = conn.execute("""SELECT p.id,p.company,p.title,p.location,p.posted_at,j.id AS job_id
            FROM hiring_posts p LEFT JOIN jobs j ON j.id=p.job_id AND j.source_owner_user_id IS NULL
            WHERE p.last_seen_at>=? ORDER BY p.posted_at DESC,p.id DESC LIMIT 60""", (cutoff,)).fetchall()
    fields = ("id", "company", "title", "location", "posted_at", "job_id")
    return [{**dict(zip(fields, row)), "post_url": f"https://news.ycombinator.com/item?id={row[0]}"} for row in rows]
