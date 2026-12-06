"""Conservative, deterministic resume parsing for onboarding suggestions.

Resume text is untrusted input. This module extracts only a small allowlist of
job-search preferences and never executes or follows instructions in the file.
"""
from __future__ import annotations

import io
import gzip
import json
import re
import zipfile
from functools import lru_cache
from datetime import date
from pathlib import Path
from typing import Any

from docx import Document
import phonenumbers
from pypdf import PdfReader

MAX_RESUME_BYTES = 5 * 1024 * 1024
MAX_PDF_PAGES = 10
MAX_EXTRACTED_CHARS = 100_000
MAX_DOCX_UNCOMPRESSED_BYTES = 20 * 1024 * 1024
MAX_DOCX_ENTRIES = 1_000
SUPPORTED_EXTENSIONS = {".pdf", ".docx"}

# Bounded vocabulary for deterministic matching. Short items in labeled skill
# sections are also retained when a resume uses a term not yet in this list.
SKILLS = (
    "Python", "Django", "FastAPI", "Flask", "JavaScript", "TypeScript",
    "React", "React Native", "Next.js", "Node.js", "Express", "Java",
    "Spring Boot", "SQL", "PostgreSQL", "MySQL", "MongoDB", "Redis",
    "Docker", "Kubernetes", "AWS", "Azure", "Google Cloud", "Firebase",
    "Git", "Linux", "CI/CD", "Jenkins", "REST API", "GraphQL",
    "HTML", "CSS", "Figma", "UI/UX", "Machine Learning", "PyTorch",
    "TensorFlow", "Pandas", "NumPy", "OpenCV", "Selenium", "Playwright",
    "C/C++", "C++", "R", "JUnit", "WordPress", "Material UI", "Travis CI",
    "VS Code", "Visual Studio", "PyCharm", "IntelliJ IDEA", "Eclipse",
    "Matplotlib", "Jest", "Cypress", "GitHub", "GitLab", "Bitbucket",
    "Postman", "Jira", "Confluence", "Vite", "Webpack", "Bash", "PowerShell",
    "C", "C#", ".NET", "Go", "Rust", "Kotlin", "Swift", "PHP", "Ruby",
    "Scala", "Perl", "MATLAB", "Tableau", "Power BI", "Apache Spark",
    "Airflow", "Hadoop", "LangChain", "Elasticsearch", "Kafka", "RabbitMQ",
    "Terraform", "Ansible", "Helm", "Prometheus", "Grafana", "Azure DevOps",
    "Business Partnering", "Commercial Finance", "Planning & Budgeting",
    "P&L Analysis", "SAP", "Oracle Database", "Microsoft Excel", "Google Sheets",
    "Financial Analysis", "Financial Reporting", "Cost Accounting",
    "Attention to Detail", "Cost Data Analysis", "Relationship Building",
    "Team Building", "Matrix Reporting", "Collaboration", "Communication",
    "Problem Solving", "Critical Thinking", "Decision Making",
    "Stakeholder Management", "Financial Planning", "Financial Modeling",
    "Budgeting", "Forecasting", "Variance Analysis", "Profitability Analysis",
    "Transfer Pricing", "Management Reporting", "Cost Management",
    "General Ledger", "Accounts Payable", "Accounts Receivable", "FP&A",
)
ROLES = (
    "Software Engineer", "Software Developer", "Full Stack Developer",
    "Frontend Developer", "Backend Developer", "Python Developer",
    "Java Developer", "React Developer", "React Native Developer",
    "Mobile App Developer", "DevOps Engineer", "QA Engineer",
    "Automation Engineer", "Data Analyst", "Data Scientist",
    "Machine Learning Engineer", "UI/UX Designer", "Product Designer",
    "Product Manager", "Business Analyst",
)
LOCATIONS = (
    "Bengaluru", "Bangalore", "Hyderabad", "Pune", "Mumbai", "Delhi",
    "New Delhi", "Gurugram", "Gurgaon", "Noida", "Chennai", "Kolkata",
    "Ahmedabad", "Jaipur", "Chandigarh", "Ambala", "Kochi", "Indore",
)

_MONTHS = {
    name.casefold(): index
    for index, names in enumerate((
        ("jan", "january"), ("feb", "february"), ("mar", "march"),
        ("apr", "april"), ("may",), ("jun", "june"), ("jul", "july"),
        ("aug", "august"), ("sep", "sept", "september"),
        ("oct", "october"), ("nov", "november"), ("dec", "december"),
    ), start=1)
    for name in names
}
_DATE_TOKEN = r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?|\d{1,2})\.?\s+\d{4}|\d{1,2}[/-]\d{4}|\d{4}-\d{1,2}|\d{4}"
_DATE_RANGE = re.compile(
    rf"(?P<start>{_DATE_TOKEN})\s*(?:[-–—−]|to|through)\s*"
    rf"(?P<end>{_DATE_TOKEN}|present|current|now)", re.I,
)
_SECTION_HEADINGS = {
    "education", "projects", "skills", "technical skills", "certifications",
    "awards", "publications", "volunteering", "interests", "summary",
    "professional summary", "profile", "objective", "languages", "experience",
    "work experience", "professional experience", "employment history", "work history",
    "leadership", "achievements", "core skills", "core competencies",
    "competencies", "areas of expertise", "proficiencies", "key skills",
    "skills and tools", "tools and technologies", "technology stack",
    "technical proficiencies",
}

_SKILL_SECTION_HEADINGS = {
    "skills", "technical skills", "core skills", "core competencies",
    "competencies", "areas of expertise", "proficiencies", "key skills",
    "skills and tools", "tools and technologies", "technology stack",
    "technical proficiencies",
}

_CAREER_EVIDENCE_HEADINGS = {
    "experience": ("experience", "work experience", "professional experience", "employment history", "work history"),
    "project": ("projects", "project experience", "personal projects"),
    "education": ("education", "academic background"),
    "certification": ("certifications", "certificates", "licenses", "licenses and certifications"),
    "skill": tuple(sorted(_SKILL_SECTION_HEADINGS)),
    "achievement": ("awards", "publications", "volunteering", "leadership", "achievements"),
    "summary": ("summary", "professional summary", "profile", "objective"),
}
_CAREER_EVIDENCE_HEADING_KIND = {
    re.sub(r"[^a-z ]", "", heading.casefold()).strip(): kind
    for kind, headings in _CAREER_EVIDENCE_HEADINGS.items()
    for heading in headings
}


@lru_cache(maxsize=1)
def _city_names() -> frozenset[str]:
    """Load the bundled city gazetteer once, only when location parsing needs it."""
    path = Path(__file__).parent / "data" / "geonames_city_names.txt.gz"
    try:
        with gzip.open(path, "rt", encoding="utf-8") as stream:
            return frozenset(line.strip().casefold() for line in stream if line.strip())
    except OSError:
        return frozenset()


@lru_cache(maxsize=1)
def _country_names() -> dict[str, str]:
    path = Path(__file__).parent / "data" / "geonames_cities5000.json.gz"
    try:
        with gzip.open(path, "rt", encoding="utf-8") as stream:
            metadata = json.loads(next(stream))
        result: dict[str, str] = {}
        for country in metadata.get("countries", {}).values():
            if not country:
                continue
            canonical = str(country[0]).strip()
            for alias in country[1] if len(country) > 1 else [canonical]:
                result[str(alias).casefold()] = canonical
        return result
    except (OSError, ValueError, json.JSONDecodeError, StopIteration):
        return {}


def _parse_month_year(value: str, *, is_end: bool = False) -> tuple[int, int] | None:
    value = value.replace(".", "").strip()
    if re.fullmatch(r"\d{4}", value):
            return int(value), 12 if is_end else 1
    if re.fullmatch(r"\d{4}-\d{1,2}", value):
        year, month = map(int, value.split("-"))
        return (year, month) if 1 <= month <= 12 else None
    if re.fullmatch(r"\d{1,2}[/-]\d{4}", value):
        month, year = map(int, re.split(r"[/-]", value))
        return (year, month) if 1 <= month <= 12 else None
    match = re.fullmatch(r"([A-Za-z]+|\d{1,2})\s+(\d{4})", value)
    if not match:
        return None
    month_text, year_text = match.groups()
    month = int(month_text) if month_text.isdigit() else _MONTHS.get(month_text.casefold())
    if not month or month > 12:
        return None
    return int(year_text), month


def _extract_experience_section(text: str) -> list[str]:
    lines = [re.sub(r"\s+", " ", line).strip(" \t•*-–—") for line in text.splitlines()]
    start = None
    for index, line in enumerate(lines):
        normalized = re.sub(r"[^a-z ]", "", line.casefold()).strip()
        if normalized in {"experience", "work experience", "professional experience", "employment history", "work history"}:
            start = index + 1
            break
    if start is None:
        return []
    result = []
    for line in lines[start:]:
        normalized = re.sub(r"[^a-z ]", "", line.casefold()).strip()
        if normalized in _SECTION_HEADINGS:
            break
        if line:
            result.append(line)
    return result


def _location_from_line(line: str) -> str | None:
    """Recognize a resume location only when its city is in the bundled gazetteer."""
    normalized = re.sub(r"\s+", " ", line.replace("\ufffd", ",")).strip()
    country_names = _country_names()

    # Country-qualified places, including "City, State, Country" and "City, Country".
    country_match = re.search(r"(?:,\s*|\s+)([A-Z][A-Za-z .'-]{1,40})\s*$", normalized)
    if country_match:
        possible_country = country_match.group(1).strip().casefold()
        canonical_country = country_names.get(possible_country)
        if canonical_country:
            prefix = normalized[:country_match.start()].rstrip(" ,")
            state_match = re.search(r",\s*([A-Z]{2,3})\s*$", prefix)
            if state_match:
                prefix = prefix[:state_match.start()].rstrip(" ,")
            city = _longest_city_suffix(prefix, _city_names())
            if city:
                return f"{city}, {canonical_country}"
            if re.search(r"\bremote\b", prefix, re.I):
                return canonical_country

    region_match = re.search(r",\s*([A-Z]{2,3})(?:,\s*(?:US|USA|United States))?\s*$", normalized)
    if region_match:
        prefix = normalized[:region_match.start()].rstrip(" ,")
        city = _longest_city_suffix(prefix, _city_names())
        if city:
            return f"{city}, {region_match.group(1)}"
    return None


def _longest_city_suffix(text: str, city_names: frozenset[str]) -> str | None:
    words = re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿ.'’-]+", text)
    for count in range(min(5, len(words)), 0, -1):
        candidate = " ".join(words[-count:]).strip(" .'-").casefold()
        if candidate in city_names:
            return " ".join(words[-count:]).strip(" .'-")
    return None


def _extract_positions(text: str, today: date | None = None) -> tuple[list[dict[str, str]], float | None]:
    today = today or date.today()
    lines = _extract_experience_section(text)
    positions: list[dict[str, str]] = []
    intervals: list[tuple[int, int]] = []
    for index, line in enumerate(lines):
        match = _DATE_RANGE.search(line)
        if not match:
            continue
        title = line[:match.start()].strip(" ,|•-–—")
        title = re.sub(r"\b([A-Z])\s+([a-z]{3,})\b", r"\1\2", title)
        title = re.sub(r"\s+", " ", title).strip()
        if not title and index:
            title = lines[index - 1].strip(" ,|•-–—")
        start = _parse_month_year(match.group("start"))
        end_value = match.group("end")
        end = (today.year, today.month) if end_value.casefold() in {"present", "current", "now"} else _parse_month_year(end_value, is_end=True)
        if not title or not start or not end:
            continue
        start_index = start[0] * 12 + start[1] - 1
        end_index = end[0] * 12 + end[1] - 1
        if start_index > end_index or start[0] < 1950 or end[0] > today.year + 1:
            continue
        intervals.append((start_index, end_index))

        company = ""
        location = None
        for next_line in lines[index + 1:index + 3]:
            if _DATE_RANGE.search(next_line):
                break
            location = _location_from_line(next_line)
            if location:
                company = next_line[:next_line.lower().rfind(location.split(",")[0].lower())].strip(" ,-|")
                break
            if next_line.startswith(("•", "-")):
                continue
            if not company and not re.match(r"^[•*-]", next_line):
                company = next_line
        positions.append({
            "title": title[:160], "company": company[:160], "location": location or "",
            "start_date": match.group("start"), "end_date": end_value,
        })

    merged_intervals: list[list[int]] = []
    for start, end in sorted(intervals):
        if not merged_intervals or start > merged_intervals[-1][1] + 1:
            merged_intervals.append([start, end])
        else:
            merged_intervals[-1][1] = max(merged_intervals[-1][1], end)
    if intervals:
        total_months = sum(end - start + 1 for start, end in merged_intervals)
        estimate = round(total_months / 12, 1)
    else:
        estimate = None
    return positions, estimate


class ResumeParseError(ValueError):
    """Safe, user-displayable resume validation or extraction error."""


def _extract_text(filename: str, content: bytes) -> str:
    suffix = Path(filename or "").suffix.lower()
    if suffix not in SUPPORTED_EXTENSIONS:
        raise ResumeParseError("Upload a PDF or DOCX resume.")
    if not content or len(content) > MAX_RESUME_BYTES:
        raise ResumeParseError("Resume must be non-empty and no larger than 5 MB.")

    try:
        if suffix == ".pdf":
            if not content.startswith(b"%PDF-"):
                raise ResumeParseError("The uploaded file is not a valid PDF.")
            reader = PdfReader(io.BytesIO(content), strict=True)
            if reader.is_encrypted:
                raise ResumeParseError("Password-protected PDFs are not supported.")
            if len(reader.pages) > MAX_PDF_PAGES:
                raise ResumeParseError("PDF resumes must contain 10 pages or fewer.")
            text = "\n".join((page.extract_text() or "") for page in reader.pages)
        else:
            if not content.startswith(b"PK") or not zipfile.is_zipfile(io.BytesIO(content)):
                raise ResumeParseError("The uploaded file is not a valid DOCX document.")
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                entries = archive.infolist()
                if len(entries) > MAX_DOCX_ENTRIES or sum(item.file_size for item in entries) > MAX_DOCX_UNCOMPRESSED_BYTES:
                    raise ResumeParseError("This DOCX file expands beyond the supported document limits.")
                if any(item.file_size > 0 and item.compress_size == 0 for item in entries):
                    raise ResumeParseError("This DOCX file contains an invalid compressed entry.")
                if any(item.compress_size and item.file_size / item.compress_size > 200 for item in entries):
                    raise ResumeParseError("This DOCX file has an unsafe compression ratio.")
            document = Document(io.BytesIO(content))
            parts = [paragraph.text for paragraph in document.paragraphs]
            for table in document.tables:
                for row in table.rows:
                    parts.extend(cell.text for cell in row.cells)
            text = "\n".join(parts)
    except ResumeParseError:
        raise
    except Exception:
        raise ResumeParseError("We could not read this resume. Try a text-based PDF or DOCX file.") from None

    text = text.replace("\x00", " ").replace("\ufffd", " - ")
    text = re.sub(r"[ \t]+", " ", text)
    text = text[:MAX_EXTRACTED_CHARS]
    if not text.strip():
        raise ResumeParseError("No readable text was found. Try a text-based PDF or DOCX resume.")
    return text


def _find_terms(text: str, terms: tuple[str, ...]) -> list[str]:
    found: list[str] = []
    for term in terms:
        if re.search(rf"(?<![A-Za-z0-9+#]){re.escape(term)}(?![A-Za-z0-9+#])", text, re.I):
            found.append(term)
    return found


_SKILL_ALIASES = {
    "Google Cloud": ("Google Cloud", "Google Cloud Platform", "GCP"),
    "Material UI": ("Material UI", "Material-UI", "MUI"),
    "Travis CI": ("Travis CI", "TravisCI"),
    "VS Code": ("VS Code", "VSCode", "Visual Studio Code"),
    "IntelliJ IDEA": ("IntelliJ IDEA", "IntelliJ"),
    "PostgreSQL": ("PostgreSQL", "Postgres"),
    "Pandas": ("Pandas", "pandas"),
    "NumPy": ("NumPy", "Numpy", "numpy"),
    "C/C++": ("C/C++", "C / C++"),
    "Oracle Database": ("Oracle Database", "Oracle", "Oracle ERP"),
    "Microsoft Excel": ("Microsoft Excel", "MS Excel", "Excel"),
    "P&L Analysis": ("P&L Analysis", "Profit and Loss Analysis", "Profit & Loss Analysis"),
    "Business Partnering": ("Business Partnering", "Business Parterning"),
}


def _technical_skill_excerpt(text: str) -> str:
    """Return skill-list sections so ambiguous one-letter skills need context."""
    sections: list[str] = []
    active = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        key = _skill_heading_key(line)
        section_key = _skill_heading_key(re.split(r"[:|–—-]", line, maxsplit=1)[0])
        inline = _inline_skill_heading(line)
        if key in _NORMALIZED_SKILL_SECTION_HEADINGS:
            active = True
            sections.append(line)
        elif inline:
            active = True
            sections.append(inline)
        elif key in _NORMALIZED_SECTION_HEADINGS or section_key in _NORMALIZED_SECTION_HEADINGS:
            active = False
        elif active and line:
            if _DATE_RANGE.search(line):
                active = False
                continue
            sections.append(line)
    return "\n".join(sections)


def _skill_heading_key(value: str) -> str:
    value = re.sub(r"&", " and ", value.casefold())
    return re.sub(r"[^a-z ]", " ", value).strip()


_NORMALIZED_SKILL_SECTION_HEADINGS = frozenset(_skill_heading_key(value) for value in _SKILL_SECTION_HEADINGS)
_NORMALIZED_SECTION_HEADINGS = frozenset(_skill_heading_key(value) for value in _SECTION_HEADINGS)


def _inline_skill_heading(line: str) -> str:
    match = re.match(r"^\s*(?P<heading>[^:|–—-]{2,50})\s*[:|–—-]\s*(?P<body>.+?)\s*$", line)
    if match and _skill_heading_key(match.group("heading")) in _NORMALIZED_SKILL_SECTION_HEADINGS:
        return match.group("body")
    return ""


def _explicit_skill_phrases(text: str, known_skills: tuple[str, ...]) -> list[str]:
    """Keep short, user-written entries from named skill and proficiency sections."""
    active = False
    candidates: list[tuple[str, int]] = []
    lines = text.splitlines()
    role_title = re.compile(
        r"\b(?:analyst|accountant|engineer|developer|manager|consultant|specialist|"
        r"executive|director|officer|intern|coordinator|lead|partner|designer|"
        r"scientist|administrator|associate|president|professional)\b", re.I,
    )
    prose_start = re.compile(
        r"^(?:responsible|worked|provided|prepare|prepared|preparing|manage|managed|"
        r"monitor|monitored|monitoring|drive|drove|driving|conduct|conducted|"
        r"conducting|create|created|lead|leading|supporting|supported|liaise|"
        r"ensure|ensuring|perform|performed|performing|assist|assisted|take|taking|"
        r"discuss|discussed|discussing|looking|analyze|analyzed|analyzing|"
        r"organize|organized|build|built|deliver|delivered)\b", re.I,
    )
    known_fragments = {
        re.sub(r"\s+", " ", str(value or "")).strip().casefold()
        for value in (*SKILLS, *known_skills) if str(value or "").strip()
    }
    for index, raw_line in enumerate(lines):
        line = raw_line.strip()
        key = _skill_heading_key(line)
        section_key = _skill_heading_key(re.split(r"[:|–—-]", line, maxsplit=1)[0])
        inline = _inline_skill_heading(line)
        if key in _NORMALIZED_SKILL_SECTION_HEADINGS:
            active = True
            continue
        if inline:
            active = True
            line = inline
        elif key in _NORMALIZED_SECTION_HEADINGS or section_key in _NORMALIZED_SECTION_HEADINGS:
            active = False
            continue
        if not active:
            continue
        if _DATE_RANGE.search(line):
            # In multi-column PDFs, the skill list may be followed by work history
            # without a second heading. A dated role starts that next section.
            if index and role_title.search(lines[index - 1]):
                candidates = [entry for entry in candidates if entry[1] != index - 1]
            active = False
            continue

        line = re.sub(r"^\s*(?:[•·▪◦*\-–—]+|\d+[.)])\s*", "", line).strip()
        line = re.sub(
            r"^(?:strong\s+hands[ -]*on|well\s+versed\s+(?:in|with)|"
            r"proficient\s+(?:in|with)|experienced\s+(?:in|with))\s+",
            "", line, flags=re.I,
        )
        for piece in re.split(r"\s*(?:[,;|•·▪◦])\s*", line):
            phrase = piece.strip(" \t•·▪◦*|,;:-–—")
            words = phrase.split()
            if (not 2 <= len(phrase) <= 100 or len(words) > 8
                    or re.search(r"[.!?@\n]", phrase)
                    or prose_start.search(phrase)
                    or _skill_match_labels(phrase, known_skills)):
                continue
            phrase_key = phrase.casefold()
            if len(words) == 1 and any(
                phrase_key != known and re.search(rf"(?<!\w){re.escape(phrase_key)}(?!\w)", known)
                for known in known_fragments
            ):
                continue
            if phrase_key not in {item.casefold() for item, _line in candidates}:
                candidates.append((phrase, index))
    return [phrase for phrase, _line in candidates]


def _compile_skill_pattern(labels: dict[str, str]) -> re.Pattern[str] | None:
    if not labels:
        return None
    alternatives = sorted(labels, key=lambda value: (-len(value), value))
    expression = "|".join(re.escape(value).replace(r"\ ", r"\s+") for value in alternatives)
    return re.compile(rf"(?<![A-Za-z0-9+#])({expression})(?![A-Za-z0-9+#])", re.I)


@lru_cache(maxsize=8)
def _compiled_skill_matchers(
    extra_skills: tuple[str, ...],
) -> tuple[re.Pattern[str] | None, dict[str, str], re.Pattern[str] | None, dict[str, str]]:
    """Compile one cached matcher for the shared skill catalog instead of scanning each label."""
    catalog: dict[str, str] = {}
    for value in (*SKILLS, *extra_skills):
        label = " ".join(str(value or "").split()).strip()
        if label and len(label) <= 120:
            catalog.setdefault(label.casefold(), label)

    direct: dict[str, str] = {}
    aliases: dict[str, str] = {}
    for key, label in catalog.items():
        target = direct if key not in {"c", "r"} else aliases
        target.setdefault(label, label)
        for alias in _SKILL_ALIASES.get(label, ())[1:]:
            aliases.setdefault(" ".join(alias.split()), label)

    regular_labels: dict[str, str] = {}
    single_labels: dict[str, str] = {}
    for phrase, label in (*direct.items(), *aliases.items()):
        normalized = " ".join(phrase.split()).casefold()
        target = single_labels if normalized in {"c", "r"} else regular_labels
        target.setdefault(normalized, label)
    return (
        _compile_skill_pattern(regular_labels), regular_labels,
        _compile_skill_pattern(single_labels), single_labels,
    )


def _skill_match_labels(text: str, extra_skills: tuple[str, ...] | list[str] = ()) -> list[str]:
    catalog = tuple(str(value) for value in extra_skills)
    matcher, labels, single_matcher, single_labels = _compiled_skill_matchers(catalog)
    found: list[str] = []
    seen: set[str] = set()
    combined_c_cpp = bool(re.search(
        r"(?<![A-Za-z0-9+#])C\s*/\s*C\+\+(?![A-Za-z0-9+#])", text, re.I,
    ))

    def collect(pattern: re.Pattern[str] | None, mapping: dict[str, str], source: str) -> None:
        if pattern is None:
            return
        for match in pattern.finditer(source):
            label = mapping.get(" ".join(match.group(1).split()).casefold(), "")
            key = label.casefold()
            if combined_c_cpp and key in {"c", "c++"}:
                continue
            if label and key not in seen:
                seen.add(key)
                found.append(label)

    collect(matcher, labels, text)
    collect(single_matcher, single_labels, _technical_skill_excerpt(text))
    return found


def _find_skills(text: str, extra_skills: tuple[str, ...] | list[str] = ()) -> list[str]:
    """Find catalog skills in one text scan and retain uncatalogued listed skills."""
    catalog = tuple(extra_skills)
    found = _skill_match_labels(text, catalog)
    known = (*SKILLS, *catalog)
    seen = {item.casefold() for item in found}
    for phrase in _explicit_skill_phrases(text, known):
        if phrase.casefold() not in seen:
            found.append(phrase)
            seen.add(phrase.casefold())
        if len(found) >= 100:
            break
    return found[:100]


def _extract_career_evidence(text: str, skills: list[str]) -> list[dict[str, str]]:
    """Return bounded source snippets; uploaded files and full extracted text are discarded."""
    items: list[dict[str, str]] = []
    active_kind = ""
    active_ref = ""
    known_headings = {
        re.sub(r"[^a-z ]", "", heading.casefold()).strip()
        for heading in _SECTION_HEADINGS
    }
    for raw_line in text.splitlines():
        line = re.sub(r"\s+", " ", raw_line).strip()
        if not line:
            continue
        heading = re.sub(r"[^a-z ]", "", line.casefold()).strip()
        if heading in _CAREER_EVIDENCE_HEADING_KIND:
            active_kind = _CAREER_EVIDENCE_HEADING_KIND[heading]
            active_ref = line.strip(" :-")[:100]
            continue
        if heading in known_headings:
            active_kind = ""
            active_ref = ""
            continue
        if not active_kind:
            continue
        line = re.sub(r"^[\s•·*\-–—]+", "", line).strip()
        line = re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", "[email]", line)
        if len(line) < 8:
            continue
        item = {"kind": active_kind, "text": line[:1_800], "source_ref": active_ref}
        if items and items[-1]["kind"] == active_kind and items[-1]["source_ref"] == active_ref:
            previous = items[-1]["text"]
            # Join obvious PDF line wraps without combining separate completed bullets.
            if (not re.match(r"^[•·*\-–—]", raw_line.strip()) and previous
                    and not re.search(r"[.!?;:]$", previous) and len(previous) < 1_000):
                items[-1]["text"] = (previous + " " + line)[:1_800]
                continue
        items.append(item)
        if len(items) >= 100:
            break

    positions, _ = _extract_positions(text)
    for position in positions:
        fields = [
            ("Role", position.get("title")), ("Company", position.get("company")),
            ("Dates", f"{position.get('start_date', '')} - {position.get('end_date', '')}".strip(" -")),
            ("Location", position.get("location")),
        ]
        content = "; ".join(f"{label}: {value}" for label, value in fields if value)
        if content:
            items.append({"kind": "experience", "text": content[:1_800], "source_ref": "Dated work history"})

    for skill in skills:
        items.append({"kind": "skill", "text": skill[:1_800], "source_ref": "Detected in resume"})
    return items[:120]


_RESUME_ROLE_RULES = (
    ("Full Stack", r"\bfull.?stack\b"),
    ("Backend", r"\bback.?end\b|\bserver.?side\b"),
    ("Frontend", r"\bfront.?end\b|\bui engineer\b|\bweb ui\b"),
    ("Mobile", r"\bmobile\b|\bandroid\b|\bios\b"),
    ("DevOps & SRE", r"\bdevops\b|\bsre\b|site reliability|platform|cloud|infrastructure"),
    ("QA & Testing", r"\bqa\b|quality assurance|test engineer|testing|automation test"),
    ("Data & AI", r"\bdata\b|artificial intelligence|machine learning|deep learning|\bml\b|\bai\b|analytics|\bnlp\b|computer vision"),
    ("Security", r"security|cybersecurity|infosec"),
    ("Product", r"product manager|product owner|product management"),
    ("Design", r"design|\bux\b|ui/ux|user experience"),
    ("Sales", r"sales|account executive|business development|presales|pre sales"),
    ("Marketing", r"marketing|communications|growth marketing"),
    ("Customer Success", r"customer success|customer experience|client success"),
    ("Business & Finance", r"finance|accounting|business analyst|financial|risk analyst"),
    ("HR & Recruiting", r"recruit|talent acquisition|human resources|\bhr\b"),
    ("Operations", r"operations|program manager|project manager|supply chain"),
    ("Support", r"\b(?:technical|customer|client|it) support\b|\b(?:support (?:engineer|specialist|analyst|representative|agent|associate)|help desk|service desk)\b|technical assistance"),
    ("Research", r"research|scientist"),
    ("Engineering", r"engineer|developer|programmer|software|web"),
)


def _classify_resume_role(value: str) -> str:
    text = re.sub(r"[^a-z0-9+#./ -]+", " ", str(value or "").casefold())
    for category, pattern in _RESUME_ROLE_RULES:
        if re.search(pattern, text):
            return category
    return "Other"


@lru_cache(maxsize=8)
def _available_role_catalog(taxonomy_roles: tuple[str, ...]) -> dict[str, str]:
    return {
        str(role).strip().casefold(): str(role).strip()
        for role in taxonomy_roles if str(role).strip()
    }


def _classify_resume_roles(value: str, taxonomy_roles: tuple[str, ...] | list[str] = ()) -> list[str]:
    """Return only role category labels supported by the shared catalog."""
    text = re.sub(r"[^a-z0-9+#./ -]+", " ", str(value or "").casefold())
    builtins = {category.casefold(): category for category, _pattern in _RESUME_ROLE_RULES}
    role_catalog = taxonomy_roles if isinstance(taxonomy_roles, tuple) else tuple(str(role) for role in taxonomy_roles)
    available = _available_role_catalog(role_catalog)
    if not available:
        available = builtins.copy()
    found: list[str] = []
    found_keys: set[str] = set()
    for category, pattern in _RESUME_ROLE_RULES:
        canonical = available.get(category.casefold())
        if canonical and re.search(pattern, text) and canonical.casefold() not in found_keys:
            found.append(canonical)
            found_keys.add(canonical.casefold())
    normalized_text = re.sub(r"\s+", " ", text)
    for key, canonical in available.items():
        if key in builtins or key == "other":
            continue
        phrase = re.sub(r"[^a-z0-9+#./ -]+", " ", key)
        phrase = re.sub(r"\s+", " ", phrase).strip()
        if phrase and (not phrase.isascii() or phrase in normalized_text) and re.search(
            r"(?<![\w])" + re.escape(phrase).replace(r"\ ", r"\s+") + r"(?![\w])", text
        ) and canonical.casefold() not in found_keys:
            found.append(canonical)
            found_keys.add(canonical.casefold())
    return found


def _extract_position_titles(text: str) -> list[str]:
    """Extract job titles from dated experience lines without reading locations."""
    lines = _extract_experience_section(text)
    titles: list[str] = []
    for index, line in enumerate(lines):
        match = _DATE_RANGE.search(line)
        if not match:
            continue
        title = line[:match.start()].strip(" ,|•-–—")
        title = re.sub(r"\b([A-Z])\s+([a-z]{3,})\b", r"\1\2", title)
        title = re.sub(r"\s+", " ", title).strip()
        if not title and index:
            title = lines[index - 1].strip(" ,|•-–—")
        if title and title.casefold() not in {item.casefold() for item in titles}:
            titles.append(title[:160])
    return titles


def _readable_name(value: str) -> str:
    """Make parsed all-caps or lower-case names readable without changing edits."""
    def proper_case_word(match: re.Match[str]) -> str:
        word = match.group(0)
        return word[:1].upper() + word[1:].lower()

    return re.sub(r"[^\W\d_]+(?:['’-][^\W\d_]+)*", proper_case_word, value, flags=re.UNICODE)


def _experience_years(text: str) -> float | None:
    patterns = (
        r"(?m)^\s*(?:total\s+)?experience\s*[:\-]\s*(\d{1,2}(?:\.\d)?)\s*\+?\s*years?\b",
        r"(?:total|overall|professional)\s+(?:work\s+)?experience\s*[:\-]?\s*(\d{1,2}(?:\.\d)?)\s*\+?\s*years?",
        r"(\d{1,2}(?:\.\d)?)\s*\+?\s*years?\s+(?:of\s+)?(?:total|overall|professional)\s+(?:work\s+)?experience",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.I)
        if match:
            value = float(match.group(1))
            if 0 <= value <= 30:
                return value
    return None


def _contact_details(text: str) -> tuple[str, str]:
    """Suggest contact details from the header or its nearby contact block."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    header = lines[:15]
    contact_anchors = [
        index for index, line in enumerate(lines)
        if re.search(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}|linkedin\.com/", line, re.I)
    ]
    contact_line_indexes = {
        index
        for anchor in contact_anchors
        for index in range(max(0, anchor - 4), min(len(lines), anchor + 5))
    }
    phone_lines = list(dict.fromkeys(header + [lines[index] for index in sorted(contact_line_indexes)]))
    phone = ""
    for line in phone_lines:
        for match in phonenumbers.PhoneNumberMatcher(line, None):
            number = match.number
            if phonenumbers.is_possible_number(number) and phonenumbers.is_valid_number(number):
                phone = phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.INTERNATIONAL)
                break
        if phone:
            break

    # Keep support for local/national formats that do not include a country code.
    phone_pattern = re.compile(
        r"(?<![\w])(?:\+\d{1,3}[\s().-]*)?(?:\(?\d{2,4}\)?[\s().-]*)?\d{3,4}[\s().-]*\d{4}(?![\w])"
    )
    if not phone:
        for line in phone_lines:
            for match in phone_pattern.finditer(line):
                value = match.group().strip(" .-()")
                if 10 <= len(re.sub(r"\D", "", value)) <= 15:
                    phone = value
                    break
            if phone:
                break

    name = ""
    excluded = re.compile(
        r"\b(resume|curriculum|vitae|profile|contact|experience|education|skills|"
        r"engineer|developer|analyst|manager|scientist|designer|student|university|"
        r"professional|financial|accountant|finance|support|executive|associate|"
        r"specialist|director|officer|consultant|expert|results|driven|proven)\b", re.I
    )
    def name_candidate(candidate: str) -> str:
        candidate = re.split(r"\s*[|•·]\s*", candidate, maxsplit=1)[0].strip(" ,:-")
        words = candidate.split()
        if (candidate.casefold().startswith(("a ", "an ", "the "))
            or not 2 <= len(words) <= 4 or len(candidate) > 80
            or excluded.search(candidate)
            or not all(re.fullmatch(r"[^\W\d_]+(?:['’-][^\W\d_]+)*", word, re.U) for word in words)
            ):
            return ""
        return _readable_name(candidate)

    # Two-column PDF extraction can emit the sidebar after the main column.
    # Prefer short name-like text immediately before the email/LinkedIn block,
    # including names split across adjacent lines.
    candidates: list[tuple[int, str]] = []
    for anchor in contact_anchors:
        start = max(0, anchor - 8)
        for first in range(start, anchor):
            for end in range(first + 1, min(anchor, first + 4) + 1):
                candidate = name_candidate(" ".join(lines[first:end]))
                if candidate:
                    candidates.append((anchor - end, candidate))
    if candidates:
        name = min(candidates, key=lambda item: item[0])[1]
    else:
        for line in header[:6]:
            name = name_candidate(line)
            if name:
                break
    return name, phone


def parse_resume(
    filename: str,
    content: bytes,
    *,
    extra_skills: tuple[str, ...] | list[str] = (),
    extra_roles: tuple[str, ...] | list[str] = (),
) -> dict[str, Any]:
    """Return editable suggestions; caller must obtain user confirmation to save."""
    extra_roles = tuple(str(role) for role in extra_roles)
    text = _extract_text(filename, content)
    name, phone = _contact_details(text)
    positions, timeline_experience_years = _extract_positions(text)
    position_titles = list(dict.fromkeys(
        str(position.get("title") or "").strip()
        for position in positions if str(position.get("title") or "").strip()
    ))
    roles = _find_terms(text, ROLES)
    # When dated work titles are available, classify those instead of unrelated
    # role words in skills, projects, or education. Fall back to recognized
    # resume role terms when no dated title could be extracted.
    role_evidence = position_titles or roles
    target_roles = list(dict.fromkeys(
        category
        for evidence in role_evidence
        for category in _classify_resume_roles(evidence, extra_roles)
    ))
    candidate_experience_years = _experience_years(text)
    if candidate_experience_years is None:
        candidate_experience_years = timeline_experience_years
    skills = _find_skills(text, extra_skills)
    career_evidence = _extract_career_evidence(text, skills)
    suggestions = {
        "name": name,
        "phone": phone,
        "target_roles": target_roles[:10],
        "skills": skills[:100],
        "locations": [],
        "candidate_experience_years": candidate_experience_years,
        "remote_only": False,
        "work_modes": [],
        "profile_details": {},
    }
    return {
        "suggestions": suggestions,
        "career_evidence": career_evidence,
        "found_fields": [key for key, value in suggestions.items() if value not in ([], None, False, {}, "")],
        "missing_required_fields": [key for key in ("target_roles", "locations") if not suggestions[key]],
        "requires_confirmation": True,
    }
