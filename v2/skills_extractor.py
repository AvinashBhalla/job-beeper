"""Bounded, deterministic skill extraction from job-description text."""
from __future__ import annotations

import html
import re
from typing import Any

from bs4 import BeautifulSoup


MAX_JOB_DESCRIPTION_CHARS = 100_000
MAX_EXTRACTED_SKILLS = 50

# Canonical labels and common spelling variants. This covers technical and
# non-technical roles; explicit skill sections can additionally contribute
# short, custom terms that are not in this vocabulary.
_SKILL_ALIASES: dict[str, tuple[str, ...]] = {
    "JavaScript": ("javascript", "js"),
    "TypeScript": ("typescript", "ts"),
    "Python": ("python",),
    "Ruby": ("ruby",),
    "Java": ("java",),
    "Elixir": ("elixir",),
    "C#": ("c#", "c sharp"),
    "C++": ("c++", "cpp"),
    "ASP.NET Core": ("asp.net core", "asp net core"),
    ".NET": (".net", "dotnet", "dot net"),
    ".NET Full Stack": (".net full stack", ".net fullstack", "net fullstack", "dotnet full stack", "dotnet fullstack"),
    "React": ("react.js", "reactjs", "react"),
    "React Native": ("react native",),
    "Angular": ("angular", "angular.js", "angularjs"),
    "Vue.js": ("vue.js", "vuejs", "vue"),
    "Next.js": ("next.js", "nextjs"),
    "Node.js": ("node.js", "nodejs"),
    "Express.js": ("express.js", "expressjs"),
    "HTML": ("html5", "html"),
    "CSS": ("css3", "css"),
    "Tailwind CSS": ("tailwind css", "tailwind"),
    "Bootstrap": ("bootstrap",),
    "Sass": ("sass", "scss"),
    "Redux": ("redux",),
    "REST APIs": ("rest api", "rest apis", "restful api", "restful apis"),
    "GraphQL": ("graphql",),
    "FastAPI": ("fastapi", "fast api"),
    "Django": ("django",),
    "Flask": ("flask",),
    "Spring Boot": ("spring boot",),
    "Spring Framework": ("spring framework",),
    "Hibernate": ("hibernate",),
    "SQL": ("sql",),
    "PostgreSQL": ("postgresql", "postgres"),
    "MySQL": ("mysql",),
    "SQL Server": ("sql server", "microsoft sql server"),
    "SQLite": ("sqlite",),
    "MongoDB": ("mongodb", "mongo db"),
    "Redis": ("redis",),
    "Elasticsearch": ("elasticsearch", "elastic search"),
    "Kafka": ("apache kafka", "kafka"),
    "RabbitMQ": ("rabbitmq", "rabbit mq"),
    "Docker": ("docker",),
    "Kubernetes": ("kubernetes", "k8s"),
    "AWS": ("amazon web services", "aws"),
    "Microsoft Azure": ("microsoft azure", "azure"),
    "Google Cloud": ("google cloud platform", "google cloud", "gcp"),
    "Terraform": ("terraform",),
    "Jenkins": ("jenkins",),
    "GitHub Actions": ("github actions",),
    "CI/CD": ("ci/cd", "continuous integration", "continuous delivery", "continuous deployment"),
    "Git": ("git",),
    "Linux": ("linux",),
    "Microservices": ("microservice", "microservices"),
    "Distributed Systems": ("distributed system", "distributed systems"),
    "Object-Oriented Programming": ("object-oriented programming", "object oriented programming", "oop"),
    "Data Structures": ("data structures", "data structure"),
    "Algorithms": ("algorithms", "algorithm design"),
    "System Design": ("system design", "systems design"),
    "Unit Testing": ("unit testing", "unit tests"),
    "Integration Testing": ("integration testing", "integration tests"),
    "Selenium": ("selenium",),
    "Playwright": ("playwright",),
    "Cypress": ("cypress",),
    "Jest": ("jest",),
    "pytest": ("pytest",),
    "Agile": ("agile",),
    "Scrum": ("scrum",),
    "Jira": ("jira",),
    "Azure DevOps": ("azure devops",),
    "Figma": ("figma",),
    "UI/UX Design": ("ui/ux", "user experience design", "user interface design"),
    "Machine Learning": ("machine learning", "ml"),
    "Deep Learning": ("deep learning",),
    "Natural Language Processing": ("natural language processing", "nlp"),
    "Large Language Models": ("large language model", "large language models", "llm", "llms"),
    "Generative AI": ("generative ai", "genai"),
    "Artificial Intelligence": ("artificial intelligence",),
    "LangChain": ("langchain",),
    "LangGraph": ("langgraph",),
    "TensorFlow": ("tensorflow",),
    "PyTorch": ("pytorch",),
    "scikit-learn": ("scikit-learn", "scikit learn", "sklearn"),
    "pandas": ("pandas",),
    "NumPy": ("numpy",),
    "Apache Spark": ("apache spark", "pyspark", "spark"),
    "Apache Airflow": ("apache airflow", "airflow"),
    "dbt": ("dbt",),
    "ETL": ("etl", "extract transform load"),
    "Data Analysis": ("data analysis", "data analytics"),
    "Tableau": ("tableau",),
    "Power BI": ("power bi",),
    "Microsoft Excel": ("microsoft excel", "excel"),
    "Product Management": ("product management",),
    "Project Management": ("project management",),
    "Requirements Analysis": ("requirements analysis", "requirements gathering"),
    "Stakeholder Management": ("stakeholder management",),
    "Salesforce": ("salesforce",),
    "HubSpot": ("hubspot",),
    "Customer Relationship Management": ("customer relationship management", "crm"),
    "Search Engine Optimization": ("search engine optimization", "seo"),
    "Search Engine Marketing": ("search engine marketing", "sem"),
    "Google Analytics": ("google analytics", "ga4"),
    "Content Marketing": ("content marketing",),
    "Social Media Marketing": ("social media marketing",),
    "Financial Analysis": ("financial analysis",),
    "Financial Modeling": ("financial modeling", "financial modelling"),
    "Accounting": ("accounting",),
    "GAAP": ("gaap",),
    "IFRS": ("ifrs",),
    "Financial Reporting": ("financial reporting",),
    "Budgeting": ("budgeting",),
    "Forecasting": ("forecasting",),
    "Payroll": ("payroll",),
    "Human Resources Information Systems": ("human resources information system", "human resources information systems", "hris"),
    "Talent Acquisition": ("talent acquisition", "recruiting", "recruitment"),
    "Customer Support": ("customer support", "technical support"),
    "Customer Success": ("customer success",),
    "Zendesk": ("zendesk",),
    "Intercom": ("intercom",),
    "Supply Chain Management": ("supply chain management",),
    "Procurement": ("procurement",),
    "Inventory Management": ("inventory management",),
    "Logistics": ("logistics",),
    "Quality Assurance": ("quality assurance", "qa testing"),
    "Six Sigma": ("six sigma",),
    "Lean Manufacturing": ("lean manufacturing", "lean methodology"),
    "Regulatory Compliance": ("regulatory compliance", "compliance"),
    "Risk Management": ("risk management",),
    "AutoCAD": ("autocad",),
    "SolidWorks": ("solidworks",),
    "MATLAB": ("matlab",),
    "Embedded C": ("embedded c",),
    "CAN bus": ("can bus",),
    "AUTOSAR": ("autosar",),
}

_ALIASES = sorted(
    ((alias, canonical) for canonical, aliases in _SKILL_ALIASES.items() for alias in aliases),
    key=lambda pair: len(pair[0]),
    reverse=True,
)
_ALIAS_TO_CANONICAL = {alias.casefold(): canonical for alias, canonical in _ALIASES}
_SKILL_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    + "|".join(re.escape(alias).replace(r"\ ", r"\s+") for alias, _ in _ALIASES)
    + r")(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_SKILL_SECTION = re.compile(
    r"^\s*(?:(?:key|technical|core|required|preferred|desired|relevant)\s+)?"
    r"(?:skills|technologies|technology stack|tech stack)"
    r"(?:\s+(?:and|&|/|\+|,)?\s*(?:technologies|experience|qualifications))?\s*:?\s*(.*)$",
    re.IGNORECASE,
)
_SECTION_STOP = re.compile(
    r"^\s*(?:responsibilities|what you(?:'|’)ll do|what you(?:'|’)ll bring|"
    r"qualifications|about the (?:job|role|team|company)|experience|education|"
    r"benefits|about us|who you are|who we are|the opportunity|your impact)\s*:?[\s]*$",
    re.IGNORECASE,
)
_SENTENCE_LIKE = re.compile(
    r"\b(?:experience|proficiency|proficient|knowledge|familiarity|ability|"
    r"responsible|responsibilities|candidate|years? of|must have|will be|"
    r"you will|we are|is required|are required)\b",
    re.IGNORECASE,
)


def description_to_text(value: Any, *, max_chars: int = MAX_JOB_DESCRIPTION_CHARS) -> str:
    """Convert HTML or plain job text into readable, bounded text with list breaks."""
    if not isinstance(value, str) or not value:
        return ""
    raw = html.unescape(value.replace("\ufb01", "fi").replace("\ufb02", "fl").replace("\u00ad", ""))
    soup = BeautifulSoup(raw, "html.parser")
    for node in soup.find_all(("script", "style", "noscript", "template", "iframe", "svg")):
        node.decompose()
    for node in soup.find_all("br"):
        node.replace_with("\n")
    for node in soup.find_all("li"):
        node.insert_before("• ")
        node.append("\n")
    for node in soup.find_all(("p", "div", "section", "article", "h1", "h2", "h3", "h4", "h5", "h6", "tr")):
        node.insert_before("\n")
        node.append("\n")
    text = soup.get_text("", strip=False).replace("\xa0", " ")
    lines = [re.sub(r"[\t\f\v ]+", " ", line).strip() for line in text.splitlines()]
    compact: list[str] = []
    blank_pending = False
    for line in lines:
        if not line:
            blank_pending = bool(compact)
            continue
        if blank_pending and compact and compact[-1] != "":
            compact.append("")
        compact.append(line)
        blank_pending = False
    return "\n".join(compact).strip()[:max(0, int(max_chars))]


def _section_terms(text: str) -> list[str]:
    lines = text.splitlines()
    collecting = False
    terms: list[str] = []
    for line in lines:
        match = _SKILL_SECTION.match(line)
        if match:
            collecting = True
            line = match.group(1)
        elif collecting and _SECTION_STOP.match(line):
            collecting = False
            continue
        elif not collecting:
            continue

        for item in re.split(r"[,;|\u2022\u25aa\u25cf\n]+|\s+\u2022\s+", line):
            candidate = re.sub(r"^\s*(?:[-*+•]|\d+[.)])\s*", "", item).strip(" \t:()[]{}")
            candidate = re.sub(r"\s+", " ", candidate)
            if (
                not candidate
                or len(candidate) > 80
                or len(candidate.split()) > 8
                or _SENTENCE_LIKE.search(candidate)
                or not re.search(r"[A-Za-z]", candidate)
            ):
                continue
            # Slash-separated lists are common in skill fields; keep named
            # frameworks together when the slash belongs to a known term.
            pieces = [candidate]
            if " / " in candidate:
                pieces = [part.strip() for part in candidate.split(" / ") if part.strip()]
            terms.extend(pieces)
    return terms


def extract_job_skills(value: Any, *, limit: int = MAX_EXTRACTED_SKILLS) -> list[str]:
    """Extract skills named in a JD, including free-form skills sections."""
    text = description_to_text(value)
    if not text:
        return []

    ordered: list[str] = []
    seen: set[str] = set()

    def add(value: str) -> None:
        # Keep a leading dot in canonical names such as .NET.
        cleaned = re.sub(r"\s+", " ", str(value or "")).strip(" \t,;:-")
        key = cleaned.casefold()
        if cleaned and key not in seen and len(ordered) < max(0, int(limit)):
            seen.add(key)
            ordered.append(cleaned)

    # Named labels in an explicit skills block retain the employer's spelling.
    for term in _section_terms(text):
        match = _SKILL_PATTERN.search(term)
        if match:
            add(_ALIAS_TO_CANONICAL.get(match.group().casefold(), term))
        else:
            add(term)

    # Also scan the entire description for a known skill when the employer did
    # not provide a dedicated list or used prose such as "built with React".
    occupied_until = -1
    for match in _SKILL_PATTERN.finditer(text):
        if match.start() < occupied_until:
            continue
        occupied_until = match.end()
        add(_ALIAS_TO_CANONICAL.get(match.group().casefold(), match.group()))
        if len(ordered) >= max(0, int(limit)):
            break
    return ordered


def merge_description_skills(source_details: dict[str, Any], description: Any) -> dict[str, Any]:
    """Return source metadata with explicit and inferred JD skills combined."""
    details = dict(source_details)
    explicit = details.get("key_skills")
    explicit_values = explicit if isinstance(explicit, list) else []
    prior_skill_source = str(details.get("key_skills_source") or "").strip().casefold()
    # A previous pass may already have stored inferred skills in key_skills.
    # Do not mistake those for skills supplied by the job board on the next
    # poll, or a description-only job changes provenance on every scan.
    if prior_skill_source == "job_description":
        explicit_values = []
    extracted = extract_job_skills(description)
    merged: list[str] = []
    seen: set[str] = set()
    for value in [*explicit_values, *extracted]:
        text = re.sub(r"\s+", " ", str(value or "")).strip()
        key = text.casefold()
        if text and key not in seen and len(merged) < MAX_EXTRACTED_SKILLS:
            seen.add(key)
            merged.append(text)
    if merged:
        details["key_skills"] = merged
        details["key_skills_source"] = (
            "source_and_job_description" if explicit_values and extracted
            else "source" if explicit_values
            else "job_description"
        )
    elif prior_skill_source == "job_description":
        details.pop("key_skills", None)
        details.pop("key_skills_source", None)
    return details
