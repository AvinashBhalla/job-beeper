"""Parse selected fields from a LinkedIn data export into reviewable suggestions.

Input is treated as untrusted. The parser reads uploads in memory, accepts only
the named LinkedIn CSV files, and never writes uploaded or extracted content.
"""
from __future__ import annotations

import csv
import io
import re
import stat
import zipfile
import zlib
from pathlib import PurePosixPath
from typing import Any

from v2 import resume_parser
from v2.phone_numbers import normalize_parsed_phone

MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_ZIP_ENTRIES = 1_000
MAX_TOTAL_UNCOMPRESSED_BYTES = 40 * 1024 * 1024
MAX_CSV_BYTES = 5 * 1024 * 1024
MAX_COMPRESSION_RATIO = 100
MAX_ROWS_PER_FILE = 5_000
MAX_FIELD_CHARS = 20_000

FILE_FIELDS: dict[str, dict[str, tuple[str, ...]]] = {
    "profile.csv": {
        "first_name": ("first name", "firstname"),
        "last_name": ("last name", "lastname"),
        "headline": ("headline",),
        "summary": ("summary",),
    },
    "phonenumbers.csv": {
        "number": ("number", "phone number", "telephone number"),
        "type": ("type", "phone type"),
    },
    "positions.csv": {
        "title": ("title", "position", "job title"),
        "company": ("company name", "company", "organisation name", "organization name"),
        "description": ("description",),
        "started_on": ("started on", "start date", "from"),
        "finished_on": ("finished on", "end date", "to"),
    },
    "skills.csv": {"name": ("name", "skill name", "skill")},
    "education.csv": {
        "school": ("school name", "school", "institution", "institution name"),
        "degree": ("degree name", "degree"),
        "field_of_study": ("field of study", "field"),
        "description": ("notes", "description"),
        "started_on": ("start date", "started on", "from"),
        "finished_on": ("end date", "finished on", "to"),
    },
    "certifications.csv": {
        "name": ("name", "certification name", "certificate name"),
        "authority": ("authority", "issuing organisation", "issuing organization", "issuer"),
        "license_number": ("license number", "credential id", "credential id number"),
        "url": ("url", "credential url"),
        "started_on": ("start date", "issued date", "started on"),
        "finished_on": ("end date", "expiration date", "finished on"),
    },
    "projects.csv": {
        "title": ("title", "project name", "name"),
        "description": ("description",),
        "url": ("url", "project url"),
        "started_on": ("started on", "start date", "from"),
        "finished_on": ("finished on", "end date", "to"),
    },
}


class LinkedInProfileParseError(ValueError):
    """Safe error suitable for reporting an invalid LinkedIn export."""


def _header_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (value or "").strip().lower()).strip()


def _clean(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    value = re.sub(r"\s+", " ", value.replace("\x00", " ")).strip()
    return value[:MAX_FIELD_CHARS] or None


def _career_evidence(parsed: dict[str, list[dict[str, str]]], skills: list[str]) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    sections = (
        ("positions.csv", "positions", "experience", ("title", "company", "started_on", "finished_on", "description")),
        ("projects.csv", "projects", "project", ("title", "started_on", "finished_on", "description", "url")),
        ("education.csv", "education", "education", ("school", "degree", "field_of_study", "started_on", "finished_on", "description")),
        ("certifications.csv", "certifications", "certification", ("name", "authority", "started_on", "finished_on")),
    )
    labels = {
        "title": "Title", "company": "Company", "started_on": "Started", "finished_on": "Finished",
        "description": "Description", "url": "Link", "school": "School", "degree": "Degree",
        "field_of_study": "Field", "name": "Certification", "authority": "Issuer",
    }
    for filename, section, kind, fields in sections:
        for index, record in enumerate(parsed.get(filename, []), start=1):
            content = "\n".join(
                f"{labels[field]}: {record[field]}" for field in fields if record.get(field)
            )
            if content:
                entries.append({"kind": kind, "text": content[:1_800], "source_ref": f"{filename}:{index}"})
            if len(entries) >= 100:
                return entries
    for skill in skills:
        if len(entries) >= 120:
            break
        entries.append({"kind": "skill", "text": skill[:1_800], "source_ref": "skills.csv"})
    return entries[:120]


def _read_csv(filename: str, content: bytes) -> list[dict[str, str]]:
    if len(content) > MAX_CSV_BYTES:
        raise LinkedInProfileParseError("A LinkedIn CSV file exceeds the 5 MB limit.")
    try:
        text = content.decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(text, newline=""))
        if not reader.fieldnames:
            return []
        header_map = {_header_key(name): name for name in reader.fieldnames if name}
        mapping = FILE_FIELDS[filename]
        selected = {
            target: next((header_map[_header_key(alias)] for alias in aliases
                          if _header_key(alias) in header_map), None)
            for target, aliases in mapping.items()
        }
        rows: list[dict[str, str]] = []
        for index, row in enumerate(reader):
            if index >= MAX_ROWS_PER_FILE:
                raise LinkedInProfileParseError("A LinkedIn CSV file has too many rows.")
            normalized = {key: _clean(row.get(header)) for key, header in selected.items() if header}
            if any(normalized.values()):
                rows.append({key: value for key, value in normalized.items() if value is not None})
        return rows
    except LinkedInProfileParseError:
        raise
    except (UnicodeDecodeError, csv.Error, ValueError):
        raise LinkedInProfileParseError("A LinkedIn CSV file is malformed or is not UTF-8 text.") from None


def _archive_csvs(content: bytes) -> dict[str, bytes]:
    if not content.startswith(b"PK") or not zipfile.is_zipfile(io.BytesIO(content)):
        raise LinkedInProfileParseError("Upload a valid LinkedIn export ZIP or one supported CSV file.")
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_ZIP_ENTRIES:
                raise LinkedInProfileParseError("The LinkedIn ZIP contains too many entries.")
            total_size = 0
            selected: dict[str, bytes] = {}
            for entry in entries:
                path = PurePosixPath(entry.filename)
                mode = entry.external_attr >> 16
                if (path.is_absolute() or ".." in path.parts or "\\" in entry.filename
                        or (mode and stat.S_ISLNK(mode))):
                    raise LinkedInProfileParseError("The LinkedIn ZIP contains an unsafe path.")
                if entry.flag_bits & 0x1:
                    raise LinkedInProfileParseError("Password-protected LinkedIn ZIPs are not supported.")
                if entry.is_dir():
                    continue
                total_size += entry.file_size
                if total_size > MAX_TOTAL_UNCOMPRESSED_BYTES:
                    raise LinkedInProfileParseError("The LinkedIn ZIP expands beyond the supported size limit.")
                if entry.file_size > MAX_CSV_BYTES:
                    if path.name.lower() in FILE_FIELDS:
                        raise LinkedInProfileParseError("A LinkedIn CSV file exceeds the 5 MB limit.")
                    continue
                if entry.file_size and not entry.compress_size:
                    raise LinkedInProfileParseError("The LinkedIn ZIP contains an invalid compressed entry.")
                if entry.compress_size and entry.file_size / entry.compress_size > MAX_COMPRESSION_RATIO:
                    raise LinkedInProfileParseError("The LinkedIn ZIP has an unsafe compression ratio.")
                basename = path.name.lower()
                if basename not in FILE_FIELDS:
                    continue
                if basename in selected:
                    raise LinkedInProfileParseError("The LinkedIn ZIP contains duplicate profile CSV files.")
                data = archive.read(entry)
                if len(data) != entry.file_size:
                    raise LinkedInProfileParseError("A LinkedIn ZIP entry has an invalid size.")
                selected[basename] = data
            return selected
    except LinkedInProfileParseError:
        raise
    except (zipfile.BadZipFile, RuntimeError, OSError, EOFError, NotImplementedError, zlib.error):
        raise LinkedInProfileParseError("The LinkedIn ZIP is malformed or cannot be read.") from None


def parse_linkedin_export(
    filename: str,
    content: bytes,
    *,
    extra_skills: tuple[str, ...] | list[str] = (),
    extra_roles: tuple[str, ...] | list[str] = (),
) -> dict[str, Any]:
    """Parse supported LinkedIn CSV export data into editable suggestions.

    Evidence contains only the source filename and mapped field names; raw
    document text and original files are not stored or attached to evidence.
    """
    if not content or len(content) > MAX_UPLOAD_BYTES:
        raise LinkedInProfileParseError("The LinkedIn export must be non-empty and no larger than 20 MB.")
    suffix = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
    if suffix == "zip":
        files = _archive_csvs(content)
    elif suffix == "csv":
        basename = filename.replace("\\", "/").rsplit("/", 1)[-1].lower()
        if basename not in FILE_FIELDS:
            raise LinkedInProfileParseError("Use Profile, PhoneNumbers, Positions, Skills, Education, Certifications, or Projects CSV.")
        files = {basename: content}
    else:
        raise LinkedInProfileParseError("Upload a LinkedIn export ZIP or a supported LinkedIn CSV file.")

    parsed = {name: _read_csv(name, data) for name, data in files.items()}
    profile_rows = parsed.get("profile.csv", [{}])
    profile = profile_rows[0] if profile_rows else {}
    name = " ".join(part for part in (profile.get("first_name"), profile.get("last_name")) if part) or None
    if name:
        name = resume_parser._readable_name(name)
    phone_rows = parsed.get("phonenumbers.csv", [])
    phone_rows = sorted(
        phone_rows,
        key=lambda row: (0 if row.get("type", "").casefold() in {"mobile", "primary"} else 1),
    )
    phone = normalize_parsed_phone(phone_rows[0].get("number", "")) if phone_rows else ""
    sections: dict[str, list[dict[str, Any]]] = {}
    for filename_key, section_key in (
        ("positions.csv", "positions"), ("skills.csv", "skills"),
        ("education.csv", "education"), ("certifications.csv", "certifications"),
        ("projects.csv", "projects"),
    ):
        records = parsed.get(filename_key, [])
        if records:
            sections[section_key] = [
                {"fields": record, "source": filename_key,
                 "evidence": [f"{filename_key}:{field}" for field in record]}
                for record in records
            ]

    default_skills = list(extra_skills) if extra_skills else list(resume_parser.SKILLS)
    skill_aliases: dict[str, str] = {label.casefold(): label for label in default_skills}
    for canonical, aliases in resume_parser._SKILL_ALIASES.items():
        if canonical.casefold() in skill_aliases:
            for alias in aliases:
                skill_aliases[alias.casefold()] = skill_aliases[canonical.casefold()]
    skills: list[str] = []
    skill_keys: set[str] = set()
    for row in parsed.get("skills.csv", []):
        raw_label = " ".join(str(row.get("name", "")).split()).strip(" ,;|")
        label = skill_aliases.get(raw_label.casefold(), raw_label)
        if len(label) > 120 or not re.search(r"[a-z0-9]", label, re.I):
            continue
        key = label.casefold()
        if label and key not in skill_keys:
            skills.append(label)
            skill_keys.add(key)
            if len(skills) >= 100:
                break

    role_labels = list(extra_roles) if extra_roles else [category for category, _pattern in resume_parser._RESUME_ROLE_RULES]
    position_titles = [
        record["title"] for record in parsed.get("positions.csv", []) if record.get("title")
    ]
    role_evidence: list[str] = position_titles or [
        profile[key] for key in ("headline", "summary") if profile.get(key)
    ]
    evidence_fields = {
        "positions": ("title", "description"),
        "education": ("degree", "field_of_study", "description"),
        "certifications": ("name", "authority"),
        "projects": ("title", "description"),
    }
    roles = list(dict.fromkeys(
        category
        for evidence in role_evidence
        for category in resume_parser._classify_resume_roles(evidence, role_labels)
    ))

    combined_text = "\n".join(
        record[field]
        for section_name, fields in evidence_fields.items()
        for record in parsed.get(f"{section_name}.csv", [])
        for field in fields
        if record.get(field)
    )
    combined_text = "\n".join((profile.get("headline", ""), profile.get("summary", ""), combined_text))
    inferred_skills = resume_parser._find_skills(combined_text, default_skills)
    skills.extend(item for item in inferred_skills if item.casefold() not in skill_keys)
    skill_keys.update(item.casefold() for item in inferred_skills)
    skills = skills[:100]
    career_evidence = _career_evidence(parsed, skills)
    certifications = list(dict.fromkeys(
        row["name"] for row in parsed.get("certifications.csv", []) if row.get("name")
    ))
    profile_details: dict[str, Any] = {}
    if sections.get("certifications"):
        profile_details["certifications"] = sections["certifications"]
    return {
        "career_evidence": career_evidence,
        "suggestions": {
            "name": name,
            "phone": phone,
            "target_roles": roles,
            "skills": skills,
            "locations": [],
            "candidate_experience_years": None,
            "remote_only": False,
            "work_modes": [],
            "certifications": certifications,
            "profile_details": profile_details,
        },
        "found_fields": [
            key for key, value in (
                ("name", name), ("phone", phone), ("target_roles", roles), ("skills", skills),
                ("certifications", certifications),
                ("profile_details", profile_details),
            ) if value
        ],
        "requires_confirmation": True,
    }
