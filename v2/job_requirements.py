"""Shared rules for requirement extraction and alert eligibility."""

import re
import unicodedata
import gzip
import json
from functools import lru_cache
from pathlib import Path

from bs4 import BeautifulSoup, Tag


ALERT_EXPERIENCE_COLUMNS = """
    CASE WHEN j.experience_min_years IS NOT NULL OR j.experience_max_years IS NOT NULL
        THEN j.experience_min_years ELSE e.experience_min_years END AS experience_min_years,
    CASE WHEN j.experience_min_years IS NOT NULL OR j.experience_max_years IS NOT NULL
        THEN j.experience_max_years ELSE e.experience_max_years END AS experience_max_years
"""


_WORKPLACE_LABELS = {
    "hybrid": "hybrid", "remote": "remote", "100% remote": "remote",
    "work from home": "remote", "work from office": "on_site",
    "on-site": "on_site", "on site": "on_site",
    "onsite": "on_site", "in-office": "on_site", "in office": "on_site",
}
_LOCATION_FIELD = re.compile(
    r"^\s*(?:#+\s+|[-*•]\s+|\d+\.\s+)?(?:available |work |job )?locations?"
    r"\s*(?::|[-–—])\s*(.*)$", re.I,
)
_BULLET = re.compile(r"^\s*(?:[-*•]|\d+\.)\s+(.+)$")
_LOCATION_END = re.compile(
    r"\s+\b(?:interview venue|work mode|workplace type|employment type|job type|"
    r"qualification|experience|key responsibilities|responsibilities|job summary|"
    r"job description|department)\s*:|[;|]|\.(?=\s|$)", re.I,
)
_LOCATION_NOISE = re.compile(
    r"(?:language\s+requirements?|requirements?)\s*:\s*.*$",
    re.I,
)
_LOCATION_MODE_SUFFIX = re.compile(
    r"\s*\((?P<mode>work\s+from\s+(?:home|office)|remote|hybrid(?:\s+mode)?|on[- ]?site|onsite|primary)\)\s*$",
    re.I,
)
_LOCATION_EXPERIENCE_SUFFIX = re.compile(r"\s*(?:exp|experience)\s*:\s*.*$", re.I)
_LOCATION_COMPANY_SUFFIX = re.compile(r"\s+company\s*:\s*.*$", re.I)
_LOCATION_POSTAL_SUFFIX = re.compile(r",\s*\d{4,6}(?:-\d{4})?(?:\s*\+\d+\s+more)?$", re.I)
_DESCRIPTION_WORK_MODE = re.compile(
    r"(?im)^\s*(?:work\s+(?:arrangement|mode)|workplace\s+type|location)\s*:\s*.*?"
    r"\b(?P<mode>remote|hybrid|on[- ]?site|onsite)\b",
)
_COUNTRY_NAMES = (
    "United States", "United Kingdom", "South Korea", "New Zealand",
    "United Arab Emirates", "Saudi Arabia", "Hong Kong", "India", "Japan",
    "Switzerland", "Canada", "Australia", "Germany", "France", "Sweden",
    "Singapore", "Ireland", "Portugal", "Spain", "Italy", "Netherlands",
    "Brazil", "Mexico", "China", "Taiwan", "Austria", "Belgium", "Denmark",
    "Norway", "Finland", "Poland", "Serbia", "Philippines", "Vietnam",
)
_CARD_LOCATION_MODE = re.compile(
    r"^(?P<location>.+?)\s*(?:,\s*|\s+|-\s*)"
    r"(?P<mode>100%\s*remote|remote|hybrid|on[- ]?site|onsite|work\s+from\s+home)$",
    re.I,
)
_CARD_MODE_LOCATION = re.compile(
    r"^(?P<mode>100%\s*remote|remote|hybrid|on[- ]?site|onsite|work\s+from\s+home)"
    r"\s*(?:,\s*|-\s*|\s+)?(?P<location>.*)$",
    re.I,
)
_CARD_PHRASE_LOCATION = re.compile(
    r"^(?:based\s+in|this\s+(?:position\s+will\s+be|role\s+is\s+based\s+in))\s+"
    r"(?:(?P<mode>remote|hybrid|on[- ]?site|onsite)\s+(?:in|at)\s+)?(?P<location>.+)$",
    re.I,
)
_TITLE_BASED_LOCATION = re.compile(
    r"\b(?:based|located)\s+in\s+(?P<location>[A-Za-z][A-Za-z.' -]{1,60}"
    r"(?:,\s*[A-Za-z][A-Za-z.' -]{1,60})?)(?=\s*[)\]}|–—-]|$)",
    re.I,
)
_CARD_ROLE_LOCATION = re.compile(
    r"^this\s+is\s+(?:a\s+)?(?P<mode>remote|hybrid|on[- ]?site|onsite)\s+role"
    r"(?:\s+(?:in|at)\s+)?(?P<location>.*)$",
    re.I,
)

_PLACE_DATA_PATH = Path(__file__).resolve().parent / "data" / "geonames_cities5000.json.gz"
_SUBDIVISION_ALIASES = {
    "IN": {
        "ap": "Andhra Pradesh", "ar": "Arunachal Pradesh", "as": "Assam",
        "br": "Bihar", "ch": "Chandigarh", "ct": "Chhattisgarh",
        "dl": "Delhi", "ga": "Goa", "gj": "Gujarat", "hr": "Haryana",
        "hp": "Himachal Pradesh", "jk": "Jammu and Kashmir", "jh": "Jharkhand",
        "ka": "Karnataka", "kl": "Kerala", "mp": "Madhya Pradesh",
        "mh": "Maharashtra", "mn": "Manipur", "ml": "Meghalaya",
        "mz": "Mizoram", "nl": "Nagaland", "od": "Odisha", "or": "Odisha",
        "pb": "Punjab", "rj": "Rajasthan", "sk": "Sikkim", "tn": "Tamil Nadu",
        "ts": "Telangana", "tg": "Telangana", "tr": "Tripura",
        "up": "Uttar Pradesh", "uk": "Uttarakhand", "wb": "West Bengal",
    },
    "DE": {
        "bw": "Baden-Wurttemberg", "by": "Bavaria", "be": "State of Berlin",
        "bb": "Brandenburg", "hb": "Bremen", "hh": "Hamburg", "he": "Hesse",
        "mv": "Mecklenburg-Vorpommern", "ni": "Lower Saxony",
        "nw": "North Rhine-Westphalia", "rp": "Rheinland-Pfalz", "sl": "Saarland",
        "sn": "Saxony", "st": "Saxony-Anhalt", "sh": "Schleswig-Holstein",
        "th": "Thuringia",
    },
}


def _place_key(value: str) -> str:
    value = unicodedata.normalize("NFKD", str(value or ""))
    value = "".join(char for char in value if not unicodedata.combining(char))
    return " ".join(re.findall(r"[a-z0-9]+", value.casefold()))


@lru_cache(maxsize=1)
def _place_index() -> tuple[dict, dict, dict]:
    """Load the compact, offline GeoNames index once; feed requests never call a geocoder."""
    cities: dict[str, list[tuple]] = {}
    countries: dict[str, tuple[str, str]] = {}
    regions: dict[str, list[tuple[str, str, str]]] = {}
    try:
        with gzip.open(_PLACE_DATA_PATH, "rt", encoding="utf-8") as stream:
            header = json.loads(next(stream))
            country_names = header.get("countries", {})
            admin1 = header.get("admin1", {})
            for country_code, (country_name, aliases) in country_names.items():
                for alias in aliases:
                    key = _place_key(alias)
                    if key:
                        countries[key] = (country_code, country_name)
            for region_code, (region_name, ascii_name) in admin1.items():
                country_code, _, short_code = region_code.partition(".")
                display_name = _canonical_location_text(region_name)
                for alias in {region_name, ascii_name, display_name}:
                    key = _place_key(alias)
                    if key:
                        regions.setdefault(key, []).append((country_code, region_code, display_name))
                if len(short_code) == 2:
                    regions.setdefault(short_code.casefold(), []).append((country_code, region_code, display_name))
            for country_code, aliases in _SUBDIVISION_ALIASES.items():
                for short_code, expected_name in aliases.items():
                    expected_key = _place_key(expected_name)
                    region_code = next((code for code, names in admin1.items()
                                        if code.startswith(country_code + ".")
                                        and expected_key in {_place_key(names[0]), _place_key(names[1])}), "")
                    if region_code:
                        regions.setdefault(short_code, []).append(
                            (country_code, region_code, _canonical_location_text(expected_name))
                        )
            for line in stream:
                geoname_id, name, ascii_name, country_code, admin_code, population, aliases = json.loads(line)
                place = (geoname_id, name, ascii_name, country_code, admin_code, int(population))
                for alias in aliases:
                    key = _place_key(alias)
                    if key:
                        cities.setdefault(key, []).append(place)
    except (OSError, EOFError, StopIteration, ValueError, TypeError):
        # Keep the dashboard useful if a deployment omitted the optional gazetteer.
        return {}, {}, {}
    return cities, countries, regions


@lru_cache(maxsize=50000)
def classify_location(value: str) -> dict:
    """Resolve a location to city/state/country when the offline gazetteer is unambiguous.

    The original label remains the fallback. Ambiguous city names are intentionally not
    assigned a jurisdiction unless the text supplies country or state context.
    """
    label = location_option_label(value)
    if not label:
        return {"label": "", "city": "", "state": "", "country": "", "place_ids": ()}
    cities, countries, regions = _place_index()
    parts = [part.strip() for part in label.split(",") if part.strip()]
    country_code = ""
    country_name = ""
    country_aliases = {
        "usa": "US", "u s a": "US", "united states of america": "US",
        "america": "US", "uk": "GB", "britain": "GB",
        "great britain": "GB", "uae": "AE",
    }
    for index, part in enumerate(parts):
        key = _place_key(part)
        # Explicit country aliases win over legacy subdivision abbreviations
        # (notably UK, which is also an older code for Uttarakhand).
        if key in country_aliases:
            code = country_aliases[key]
            country_code, country_name = countries.get(_place_key(code), (code, code))
            break
        # Two-letter subdivisions such as TX and CA overlap country codes. Inside a
        # city address they are treated as subdivision hints; a standalone code can
        # still identify a country (for example IN).
        if index > 0 and len(key) == 2 and regions.get(key):
            continue
        country = countries.get(key)
        if not country and key in country_aliases:
            code = country_aliases[key]
            country = countries.get(_place_key(code), (code, code))
        if country:
            country_code, country_name = country
            break
    if not country_code:
        country_code = country_aliases.get(_place_key(label), "")
        if country_code:
            country_name = countries.get(_place_key(country_code), (country_code, country_code))[1]

    region_candidates: list[tuple[str, str, str]] = []
    for part in parts[1:] if len(parts) > 1 else []:
        key = _place_key(part)
        matches = regions.get(key, [])
        region_candidates.extend(
            candidate for candidate in matches
            if not country_code or candidate[0] == country_code
        )
    if not country_code:
        region_countries = {cc for cc, _, _ in region_candidates}
        if len(region_countries) == 1:
            country_code = next(iter(region_countries))
            country_name = countries.get(_place_key(country_code), (country_code, country_code))[1]
    region_codes = {code for _, code, _ in region_candidates}
    if country_code and len(region_codes) > 1:
        region_candidates = []
        region_codes = set()

    city_input = parts[0]
    city_candidates = list(cities.get(_place_key(city_input), []))
    if not city_candidates and len(parts) > 1:
        # Some boards put a sub-city before the recognized city; try progressively
        # longer prefixes while preserving commas inside the original location.
        for length in range(2, len(parts) + 1):
            candidate = cities.get(_place_key(", ".join(parts[:length])), [])
            if candidate:
                city_candidates = list(candidate)
                city_input = ", ".join(parts[:length])
                break
    if not city_candidates and not region_candidates:
        for part in parts:
            region_candidates.extend(regions.get(_place_key(part), []))
        if not country_code:
            region_countries = {cc for cc, _, _ in region_candidates}
            if len(region_countries) == 1:
                country_code = next(iter(region_countries))
                country_name = countries.get(_place_key(country_code), (country_code, country_code))[1]
        region_codes = {code for cc, code, _ in region_candidates
                        if not country_code or cc == country_code}
    if country_code:
        city_candidates = [place for place in city_candidates if place[3] == country_code]
    if region_codes:
        city_candidates = [place for place in city_candidates if place[4] in region_codes]
    elif region_candidates and not country_code:
        candidate_regions = {code for _, code, _ in region_candidates}
        city_candidates = [place for place in city_candidates if place[4] in candidate_regions]
    exact_city = [place for place in city_candidates if _place_key(place[1]) == _place_key(city_input)
                  or _place_key(place[2]) == _place_key(city_input)]
    if exact_city:
        city_candidates = exact_city

    place_ids: tuple[str, ...] = ()
    city_name = ""
    if city_candidates:
        ids = {str(place[0]) for place in city_candidates}
        country_codes = {place[3] for place in city_candidates}
        admin_codes = {place[4] for place in city_candidates if place[4]}
        if not country_code and len(country_codes) == 1:
            country_code = next(iter(country_codes))
            country_name = countries.get(_place_key(country_code), (country_code, country_code))[1]
        if len(admin_codes) == 1:
            region_codes = admin_codes
        if len(ids) == 1:
            best = max(city_candidates, key=lambda place: place[5])
            city_name = best[1]
            place_ids = (next(iter(ids)),)
        else:
            canonical_names = {place[1].casefold() for place in city_candidates}
            if len(canonical_names) == 1:
                city_name = max(city_candidates, key=lambda place: place[5])[1]

    state_name = ""
    if region_codes:
        code = next(iter(region_codes))
        state_name = next((name for values in regions.values() for _, region_code, name in values
                           if region_code == code), "")
    if city_name and state_name and _place_key(city_name) == _place_key(state_name):
        state_name = ""

    if city_name and state_name and country_name:
        display = f"{city_name}, {state_name}, {country_name}"
    elif city_name and country_name:
        display = f"{city_name}, {country_name}"
    elif city_name:
        display = city_name
    elif state_name and country_name:
        display = f"{state_name}, {country_name}"
    elif country_name and not parts[:-1]:
        display = country_name
    else:
        display = label
    return {
        "label": display, "city": city_name, "state": state_name,
        "country": country_name, "country_code": country_code,
        "place_ids": place_ids,
    }


def location_matches_filter(job_location: str, selected_location: str) -> bool:
    """Match hierarchical user locations against precise or broad job locations.

    A country-wide or state-wide opening also covers a selected child city. Work-mode
    filtering is applied separately, so a remote country-wide role is still excluded
    when the user requests on-site work only.
    """
    job = classify_location(job_location)
    selected = classify_location(selected_location)
    if not selected.get("label"):
        return False
    if selected.get("city"):
        same_country = (
            not selected.get("country_code")
            or job.get("country_code") == selected["country_code"]
        )
        if not same_country:
            return False
        if job.get("place_ids") and selected.get("place_ids"):
            return bool(set(job["place_ids"]) & set(selected["place_ids"]))
        if job.get("city"):
            if job.get("state") and selected.get("state"):
                if _place_key(job["state"]) != _place_key(selected["state"]):
                    return False
            return _place_key(job["city"]) == _place_key(selected["city"])
        # City was not specified on the posting. Treat its country/state as a
        # geographic scope that includes the selected city, rather than requiring
        # a literal city-name match against a label such as "Remote - India".
        if selected.get("state") and job.get("state"):
            return _place_key(job["state"]) == _place_key(selected["state"])
        return bool(job.get("country_code") or job.get("state"))
    if selected.get("place_ids"):
        return bool(set(job.get("place_ids", ())) & set(selected["place_ids"]))
    if selected.get("state"):
        return job.get("state", "").casefold() == selected["state"].casefold()
    if selected.get("country_code"):
        return job.get("country_code") == selected["country_code"]
    return _place_key(job_location) == _place_key(selected_location)


def canonical_location_display(value: str) -> str:
    """Return normalized multi-location labels with known place hierarchy appended."""
    labels = []
    for part in split_location_values(value):
        normalized = location_option_label(part)
        if not valid_location_option(normalized):
            continue
        resolved = classify_location(normalized)["label"]
        labels.append(resolved if valid_location_option(resolved) else normalized)
    return " / ".join(dict.fromkeys(labels))


def split_location_values(value: str) -> list[str]:
    """Split common multi-location separators without splitting city/state commas."""
    text = " ".join(str(value or "").replace("\xa0", " ").split()).strip()
    if not text:
        return []
    text = re.sub(r"\bor(?=[A-Z])", " / ", text)
    parts = re.split(r"\s+(?:or|and|/|\|)\s+|\s*;\s*", text, flags=re.I)
    return [part.strip(" ,") for part in parts if part.strip(" ,")]


def _canonical_location_text(value: str) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = text.replace("\u2013", "-").replace("\u2014", "-").replace("\u2212", "-")
    text = " ".join(text.replace("\xa0", " ").split()).strip(" ,;|/.-_`~*")
    text = re.sub(r"\s*,\s*", ", ", text)
    text = re.sub(r",(?:\s*,)+", ",", text)
    text = re.sub(r"\s*/\s*", " / ", text)
    return text


def _format_location_label(value: str) -> str:
    text = _canonical_location_text(value)
    for country in sorted(_COUNTRY_NAMES, key=len, reverse=True):
        match = re.fullmatch(rf"(.+?)\s+({re.escape(country)})", text, re.I)
        if match and "," not in match[1][-4:]:
            text = f"{match[1]}, {match[2]}"
            break
    words = []
    for word in text.split(" "):
        clean = word.strip(" ,")
        suffix = "," if word.rstrip().endswith(",") else ""
        if clean.casefold() in _LOCATION_REGION_CODES:
            words.append(clean.upper() + suffix)
        elif clean.casefold() in {"apac", "emea", "usa"}:
            words.append(clean.upper() + suffix)
        elif clean.isupper() and len(clean) <= 3:
            words.append(clean + suffix)
        else:
            words.append((clean[:1].upper() + clean[1:].lower() if clean else clean) + suffix)
    return " ".join(words)


def normalize_location(value: str) -> str:
    """Return a readable, stable display value for one or more locations."""
    labels = []
    for part in split_location_values(value):
        label = location_option_label(part)
        if valid_location_option(label):
            labels.append(label)
    return " / ".join(dict.fromkeys(labels))


_INVALID_LOCATION_OPTION = re.compile(
    r"\b(?:do\s+not|not\s+specified|unspecified|unknown|unavailable)\b|"
    r"\b(?:about\s+(?:team|role)|this\s+(?:role|position)\s+(?:is\s+based|will\s+be))\b|"
    r"[*]{2,}|[{}<>\[\]]",
    re.I,
)
_LOCATION_SOURCE_FRAGMENT = re.compile(
    r"\b(?:with\s+up\s+to|language\s+requirements?|time\s+preferred|"
    r"customer\s+site|client\s+site|data\s+center|company\s*:|"
    r"department|office|street|road|avenue|floor|suite|unit|building|"
    r"from\s+description|this\s+is\s+a\s+(?:remote|hybrid|on[- ]?site)\s+role|"
    r"this\s+(?:role|position)\s+(?:is|will\s+be)\s+(?:based|located)\s+in|"
    r"(?:based|located)\s+in)\b",
    re.I,
)
_LOCATION_ADDRESS_FRAGMENT = re.compile(
    r"^(?:\d{1,6}\s+(?:[NSEW]\s+)?[A-Za-z]+(?:\s+[A-Za-z]+){0,3}\s*,\s*\d+[A-Za-z]?$|"
    r"\d{1,6}\s+[NSEW]\s+\S+)",
    re.I,
)
_LOCATION_LABEL_ARTIFACT = re.compile(
    r"\s+-\s+|,\s*,|\+\d+\s+more\b|\bcompany\s*:|"
    r"\([^)]*\bonly\)|\(\s*(?:bangalore|bengaluru)\s*\)|\s*/\s*$",
    re.I,
)
_LOCATION_REGION_CODES = {
    "us", "uk", "uae", "in", "ca", "tx", "va", "ny", "nj", "wa", "ma", "il",
    "ga", "fl", "co", "or", "az", "bc", "on", "qc", "ka", "tn", "mh", "dl",
    "hr", "up", "wb", "ap", "ts", "rj", "mp", "kl", "pb", "ch", "vic", "nsw",
    "act", "nt", "qld", "sa",
}


def location_option_label(value: str) -> str:
    """Canonicalize one location for stable dropdown labels and matching."""
    text = _LOCATION_EXPERIENCE_SUFFIX.sub("", _LOCATION_NOISE.sub("", _canonical_location_text(value)))
    text = _LOCATION_COMPANY_SUFFIX.sub("", text)
    text = _LOCATION_POSTAL_SUFFIX.sub("", text)
    text = _LOCATION_MODE_SUFFIX.sub("", text)
    text = re.sub(r"\s*\([^()]+\s+only\)$", "", text, flags=re.I)
    alias = re.match(r"^(Bengaluru|Bangalore)\s*\((Bengaluru|Bangalore)\)(?=,|$)", text, re.I)
    if alias:
        text = text[:alias.start()] + alias[1] + text[alias.end():]
    text = re.sub(r"^Bangalore(?=,|$)", "Bengaluru", text, flags=re.I)
    mode_prefix = re.match(
        r"^(?:100%\s*)?(?:remote|hybrid|on[- ]?site|work\s+from\s+(?:home|office))\s*(?:-|:|,)\s*(.+)$",
        text, re.I,
    )
    if mode_prefix:
        text = mode_prefix[1].strip()
    if text.casefold() == "in":
        text = "India"
    elif text.startswith("IN "):
        text = f"{text[3:]}, India"
    dash = re.match(r"^(.+?)\s+-\s+(.+)$", text)
    if dash:
        if dash[2].count(",") >= 3:
            text = dash[2]
        elif dash[2].casefold() in _LOCATION_REGION_CODES:
            text = f"{dash[1]}, {dash[2]}"
    text = re.sub(r"^[-,|]+\s*", "", text)
    if not text:
        return ""
    return _format_location_label(text)


def valid_location_option(value: str) -> bool:
    """Reject workplace labels and obvious source garbage from filter options."""
    raw = str(value or "").strip()
    text = location_option_label(value)
    if not text or len(text) > 80 or not any(char.isalpha() for char in text):
        return False
    if text.startswith(('(', '\\')) or text.count('(') != text.count(')'):
        return False
    if (_INVALID_LOCATION_OPTION.search(raw) or _LOCATION_LABEL_ARTIFACT.search(raw)
            or raw == "IN" or raw.startswith("IN ")):
        return False
    if (re.match(r"^(?:available\s+|work\s+|job\s+)?locations?\s*:", text, re.I)
            or _LOCATION_SOURCE_FRAGMENT.search(text)
            or _LOCATION_ADDRESS_FRAGMENT.search(text)
            or re.search(r"\b(?:pte\.?\s+ltd\.?|llc|inc\.?|corporation|limited)\b", text, re.I)
            or text.casefold() in {"distributed", "in person", "available locations", "locations"}):
        return False
    return (
        text.casefold() not in {"remote", "hybrid", "on site", "onsite", "not specified"}
        and not re.search(r"\b(?:100%\s*)?(?:remote|hybrid|on[- ]?site|in[- ]?office|work from (?:home|office))\b", text, re.I)
    )


def _card_location_and_mode(value: str) -> tuple[str, str | None]:
    text = _LOCATION_EXPERIENCE_SUFFIX.sub("", _LOCATION_NOISE.sub("", _canonical_location_text(value)))
    if not text:
        return "", None

    suffix = _LOCATION_MODE_SUFFIX.search(text)
    if suffix:
        mode_name = suffix["mode"].casefold().replace(" mode", "")
        mode = _WORKPLACE_LABELS.get(mode_name)
        return normalize_location(text[:suffix.start()]), mode

    for pattern in (_CARD_ROLE_LOCATION, _CARD_PHRASE_LOCATION):
        match = pattern.match(text)
        if match:
            mode = _WORKPLACE_LABELS.get((match["mode"] or "").casefold())
            return normalize_location(match["location"]), mode

    match = _CARD_MODE_LOCATION.match(text)
    if match:
        mode = _WORKPLACE_LABELS.get(match["mode"].casefold().replace("100% ", ""))
        return normalize_location(match["location"]), mode

    match = _CARD_LOCATION_MODE.match(text)
    if match:
        mode = _WORKPLACE_LABELS.get(match["mode"].casefold().replace("100% ", ""))
        return normalize_location(match["location"]), mode

    return normalize_location(text), None


def _description_work_mode(description: str) -> str | None:
    match = _DESCRIPTION_WORK_MODE.search(description or "")
    return _WORKPLACE_LABELS.get((match["mode"] or "").casefold()) if match else None


def extract_explicit_work_location(description: str) -> str | None:
    """Read geography from labeled JD fields in plain text or normalized Markdown."""
    lines = (description or "").splitlines()
    for index, line in enumerate(lines):
        field = _LOCATION_FIELD.match(line.replace("**", "").replace("__", ""))
        if not field:
            continue
        value = field[1]
        if value:
            entries = [value]
        else:
            entries = []
            for entry in lines[index + 1:]:
                if not entries and not entry.strip():
                    continue
                bullet = _BULLET.match(entry)
                if not bullet:
                    break
                entries.append(bullet[1])
        locations = []
        for entry in entries:
            if field[1]:
                entry = _LOCATION_END.split(entry, maxsplit=1)[0]
            value = _card_location_and_mode(entry)[0].strip(" *,;|.-_")
            if (value and len(value) <= 80 and len(value.split()) <= 8
                    and value.casefold() not in _WORKPLACE_LABELS):
                locations.append(value)
        if locations:
            return normalize_location(" / ".join(dict.fromkeys(locations)))
    return None


def extract_title_work_location(title: str) -> str | None:
    """Extract geography only from explicit title phrases such as 'Based in Melbourne'."""
    title_text = str(title or "")
    match = _TITLE_BASED_LOCATION.search(title_text)
    if not match:
        return None
    candidate = normalize_location(match["location"].strip(" ,.-"))
    if not candidate or not all(valid_location_option(part) for part in split_location_values(candidate)):
        return None

    # Titles that include ANZ can disambiguate cities shared by multiple countries.
    # Keep the plain city when that regional hint does not resolve it uniquely.
    if re.search(r"\bANZ\b", title_text, re.I) and not classify_location(candidate).get("country_code"):
        resolved = {
            place["label"]
            for country in ("Australia", "New Zealand")
            if (place := classify_location(f"{candidate}, {country}")).get("city")
            or place.get("state")
        }
        if len(resolved) == 1:
            return next(iter(resolved))
    return candidate


def resolve_work_location(
    description: str, card_location: str, title: str = "",
) -> tuple[str, str | None]:
    """Return JD-first geography, title fallback, and any supplied workplace mode."""
    card_location, workplace = _card_location_and_mode(card_location)
    if not workplace:
        workplace = _WORKPLACE_LABELS.get(card_location.casefold())
    explicit = extract_explicit_work_location(description)
    if explicit:
        explicit_location, explicit_mode = _card_location_and_mode(explicit)
        if explicit_location:
            return explicit_location, explicit_mode or _description_work_mode(description) or workplace
    # Keep the geography extracted beside a workplace mode; bare modes already resolve to "".
    location = normalize_location(card_location)
    return location or extract_title_work_location(title) or "", workplace


def experience_mismatch(low: float | None, high: float | None, preferences: dict) -> str | None:
    minimum = low if low is not None else high
    maximum = high if high is not None else low
    if minimum is None or maximum is None:
        return None
    candidate = preferences.get("candidate_experience_years")
    floor = preferences.get("min_experience_years")
    cap = float(preferences.get("max_experience_years", 3))
    if candidate is not None and minimum > float(candidate):
        return f"experience minimum {minimum:g} exceeds candidate {float(candidate):g} years"
    if floor is not None and high is not None and high < float(floor):
        return f"job maximum experience {high:g} is below configured minimum {float(floor):g} years"
    if maximum > cap:
        return f"experience range exceeds configured maximum of {cap:g} years"
    return None


def clean_skills(values: object) -> list[str]:
    if not isinstance(values, list):
        return []
    return list(dict.fromkeys(
        value.strip() for value in values
        if isinstance(value, str) and 0 < len(value.strip()) <= 60
        and not re.search(r"\[\[|\{\{|\bhiddenSkillsCount\b|^\s*\+\d+\s+more\s*$", value, re.I)
        and any(char.isalpha() for char in value)
    ))


_TECH_SKILL_NAMES = (
    "Apache Spark", "Spring Boot", "React Native", "Machine Learning",
    "Distributed Systems", "System Design", "Experiment Design", "Microservices",
    "TypeScript", "JavaScript", "PostgreSQL", "Kubernetes", "TensorFlow", "PyTorch",
    "Power BI", "SQL", "Python", "Java", "Scala", "Rust", "C++", "C#", ".NET",
    "Node.js", "React", "Kafka", "Docker", "Terraform", "Azure", "AWS", "GCP",
    "Spark", "Hive", "Redshift", "Linux", "GraphQL",
)
@lru_cache(maxsize=1)
def _skill_detection_catalog() -> tuple[tuple[str, ...], re.Pattern[str]]:
    names = list(_TECH_SKILL_NAMES)
    # Use the same broader vocabulary as resume parsing so descriptions and
    # resumes recognize the same common technologies. Imported lazily to keep
    # this shared rules module light during CLI and source-scheduler startup.
    try:
        from v2.resume_parser import SKILLS as resume_skill_names
        names.extend(resume_skill_names)
    except (ImportError, AttributeError):
        pass
    canonical = tuple(dict.fromkeys(name.strip() for name in names if name.strip()))
    alternatives = sorted(canonical, key=len, reverse=True)
    pattern = re.compile(
        r"(?<![\w.])(?:" + "|".join(map(re.escape, alternatives)) + r")(?![\w+#])",
        re.I,
    )
    return canonical, pattern


def listed_skills(description: str) -> list[str]:
    """Read short, delimited skill lists supplied as a labeled JD field."""
    match = re.search(
        r"(?im)^\s*(?:#{1,6}\s+|[-•]\s+)?\**(?:key skills|technical skills|required skills|skills|tech stack)"
        r"\**[ \t]*:\**[ \t]*(?P<skills>[^\r\n]{2,200})$",
        description,
    )
    if match:
        skills = clean_skills([part.strip().strip("*") for part in re.split(r"[,;|]", match["skills"])
                               if 0 < len(part.split()) <= 5])
        if skills:
            return skills
    names, pattern = _skill_detection_catalog()
    observed = {value.casefold() for value in pattern.findall(description)}
    return [name for name in names if name.casefold() in observed]


def description_to_markdown(soup: BeautifulSoup | Tag) -> str:
    """Keep the job's paragraphs, emphasis and lists in the dashboard's safe format."""
    for node in soup.select("script, style, template, iframe, form"):
        node.decompose()
    for node in soup.find_all(["strong", "b", "em", "i"]):
        marker = "**" if node.name in {"strong", "b"} else "*"
        text = node.get_text().strip()
        node.replace_with(f"{marker}{text}{marker}" if text else "")
    for node in soup.find_all("br"):
        node.replace_with("\n")
    for node in soup.find_all(["li", "p", "h1", "h2", "h3", "h4", "h5", "h6"]):
        if node.parent is None:
            continue
        value = node.get_text().strip()
        if node.name == "li":
            prefix = "1. " if node.parent.name == "ol" else "- "
            node.insert_before("\n" + prefix)
            node.insert_after("\n")
        elif node.name == "p":
            node.insert_before("\n\n")
            node.insert_after("\n\n")
        elif value:
            node.insert_before("\n\n### ")
            node.insert_after("\n\n")
    for node in soup.find_all(["ul", "ol", "div"]):
        node.insert_before("\n\n")
        node.insert_after("\n\n")
    lines = (re.sub(r"[^\S\n]+", " ", line).strip() for line in soup.get_text().splitlines())
    markdown = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    # Newlines between successive list items are enough. A blank line would
    # cause the dashboard's Markdown renderer to split the list.
    return re.sub(r"(?m)(^[-] .+|^1\. .+)\n\n(?=- |1\. )", r"\1\n", markdown)
