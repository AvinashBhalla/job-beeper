"""Shared, bounded role, skill, and hierarchical location catalogs."""
from __future__ import annotations

import gzip
import json
import re
import sqlite3
import threading
import unicodedata
import uuid
from pathlib import Path
from typing import Any, Iterable

from v2.sqlite_store import DB_LOCK, connect as connect_sqlite

_CATALOG_VERSION = "geonames-cities5000-v1"
_GEO_DATA_PATH = Path(__file__).resolve().parent / "data" / "geonames_cities5000.json.gz"
_INIT_LOCK = threading.RLock()
_LOCATION_CATALOG_CACHE_LOCK = threading.RLock()
_LOCATION_CATALOG_CACHE: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}
_LOCATION_CATALOG_JSON_CACHE: dict[str, bytes] = {}
_BUILTIN_LABELS: dict[str, tuple[str, ...]] = {"role": (), "skill": ()}
_FTS_AVAILABLE = True
_SEARCH_TOKEN = re.compile(r"[\w+#]+", re.UNICODE)
_SKILL_CANONICAL = {
    "gcp": "Google Cloud", "google cloud platform": "Google Cloud",
    "postgres": "PostgreSQL", "postgresql database": "PostgreSQL",
    "nodejs": "Node.js", "node js": "Node.js",
    "javascript": "JavaScript", "typescript": "TypeScript",
    "k8s": "Kubernetes", "amazon web services": "AWS",
    "microsoft azure": "Azure", "reactjs": "React", "react js": "React",
    "vue": "Vue.js", "ci cd": "CI/CD",
}

# A curated base for technology resumes; resume_parser.SKILLS is merged at startup.
_CURATED_SKILLS = (
    "Python", "Java", "JavaScript", "TypeScript", "C", "C++", "C#", "Go", "Rust", "Kotlin", "Swift", "Scala", "R", "PHP", "Ruby", "Bash", "PowerShell",
    "Django", "FastAPI", "Flask", "Spring", "Spring Boot", ".NET", "ASP.NET", "Laravel", "Rails",
    "React", "React Native", "Angular", "Vue.js", "Next.js", "Node.js", "Express", "NestJS", "HTML", "CSS", "Sass", "Tailwind CSS",
    "SQL", "PostgreSQL", "MySQL", "SQLite", "Microsoft SQL Server", "Oracle Database", "MongoDB", "Redis", "Elasticsearch", "DynamoDB", "Cassandra",
    "REST API", "GraphQL", "gRPC", "Microservices", "Distributed Systems", "Apache Kafka", "RabbitMQ",
    "AWS", "Azure", "Google Cloud", "GCP", "Firebase", "Docker", "Kubernetes", "Terraform", "Linux", "Git", "GitHub Actions", "Jenkins", "CI/CD",
    "Machine Learning", "Deep Learning", "Artificial Intelligence", "NLP", "Computer Vision", "PyTorch", "TensorFlow", "scikit-learn", "Pandas", "NumPy", "Apache Spark", "Databricks", "Airflow", "dbt", "Tableau", "Power BI",
    "Selenium", "Playwright", "Cypress", "JUnit", "pytest", "Postman", "Figma", "UI/UX", "Agile", "Scrum",
)

# Starter criteria are stored once so administrators can edit or remove them
# without the next service restart restoring a deleted rule. A category with
# stored criteria uses these signals instead of its legacy hard-coded rules.
_DEFAULT_ROLE_CATEGORY_SIGNALS = {
    "Finance & Accounting": {
        "title": ["accountant", "accounting", "financial analyst", "finance analyst", "auditor", "bookkeeper", "payroll specialist", "tax analyst", "finance manager", "fp&a analyst", "financial controller"],
        "skill": ["financial reporting", "general ledger", "accounts payable", "accounts receivable", "gaap", "budgeting", "forecasting", "reconciliation", "tax compliance", "financial modeling", "financial analysis", "cost accounting"],
        "keyword": ["investment banking", "financial planning", "month-end close", "financial statements", "accounts payable", "accounts receivable", "fp&a"],
    },
    "Business Analysis": {
        "title": ["business analyst", "business systems analyst", "requirements analyst", "process analyst", "business process analyst"],
        "skill": ["business requirements", "requirements gathering", "process mapping", "business process analysis", "use cases", "user stories", "stakeholder interviews", "functional specifications", "business process modeling"],
        "keyword": ["requirements elicitation", "gap analysis", "acceptance criteria", "workflow analysis", "business process improvement"],
    },
    "Software Development": {
        "title": ["software engineer", "software development engineer", "software developer", "javascript developer", "application developer", "programmer", "web developer"],
        "skill": ["software development", "application development", "microservices", "Python", "Java", "JavaScript", "TypeScript", "C++", "Go", "Rust"],
        "keyword": ["software engineering", "backend services", "web application development", "REST API development"],
    },
    "Backend": {
        "title": ["backend engineer", "backend developer", "server-side engineer", "API engineer"],
        "skill": ["server-side development", "API development", "distributed systems", "database schema", "REST API", "GraphQL", "microservices"],
        "keyword": ["backend services", "server-side", "API development", "distributed systems"],
    },
    "Frontend": {
        "title": ["frontend engineer", "frontend developer", "UI engineer", "web UI developer"],
        "skill": ["frontend development", "React", "Angular", "Vue.js", "CSS", "HTML", "accessibility"],
        "keyword": ["frontend application", "user interface development", "web UI"],
    },
    "Data Science & Analytics": {
        "title": ["data scientist", "data analyst", "analytics engineer", "business intelligence analyst", "BI analyst"],
        "skill": ["statistical modeling", "data visualization", "predictive analytics", "Tableau", "Power BI", "Looker", "experimentation"],
        "keyword": ["business intelligence", "predictive analytics", "data visualization", "statistical analysis"],
    },
    "Data Engineering": {
        "title": ["data engineer", "data platform engineer", "ETL developer"],
        "skill": ["data pipeline", "ETL", "ELT", "data warehouse", "lakehouse", "Apache Spark", "Airflow", "dbt", "Kafka"],
        "keyword": ["data pipeline development", "data warehouse", "lakehouse architecture"],
    },
    "AI & Machine Learning": {
        "title": ["machine learning engineer", "ML engineer", "AI engineer", "NLP engineer", "deep learning engineer"],
        "skill": ["machine learning", "deep learning", "large language models", "neural networks", "PyTorch", "TensorFlow", "computer vision", "natural language processing"],
        "keyword": ["machine learning models", "deep learning", "large language models", "neural networks"],
    },
    "DevOps & SRE": {
        "title": ["DevOps engineer", "site reliability engineer", "SRE", "release engineer", "build and release engineer"],
        "skill": ["infrastructure as code", "continuous integration", "continuous delivery", "CI/CD", "observability", "Kubernetes", "Terraform", "deployment automation"],
        "keyword": ["site reliability", "infrastructure as code", "continuous integration", "continuous delivery", "on-call"],
    },
    "Cybersecurity": {
        "title": ["cybersecurity analyst", "information security analyst", "penetration tester", "security engineer", "infosec analyst"],
        "skill": ["cybersecurity", "penetration testing", "threat detection", "incident response", "security operations", "vulnerability management"],
        "keyword": ["information security", "security operations center", "threat detection", "incident response"],
    },
    "QA & Test Engineering": {
        "title": ["QA engineer", "test engineer", "test automation engineer", "software tester"],
        "skill": ["test automation", "automated testing", "quality assurance", "software testing", "Selenium", "Playwright", "Cypress", "pytest"],
        "keyword": ["automated testing", "quality assurance", "test automation", "regression testing"],
    },
    "Product Management": {
        "title": ["product manager", "product owner", "technical product manager"],
        "skill": ["product strategy", "roadmap planning", "product discovery", "product analytics", "backlog management"],
        "keyword": ["product roadmap", "product strategy", "product discovery", "go-to-market strategy"],
    },
    "Operations & Supply Chain": {
        "title": ["operations manager", "supply chain analyst", "logistics manager", "procurement specialist", "inventory manager"],
        "skill": ["supply chain management", "logistics", "procurement", "inventory management", "warehouse operations", "demand planning"],
        "keyword": ["supply chain", "inventory management", "procurement", "warehouse operations"],
    },
    "Mobile": {
        "title": ["mobile app developer", "mobile engineer", "Android developer", "iOS developer", "React Native developer"],
        "skill": ["mobile application development", "Android", "iOS", "Swift", "Kotlin", "React Native", "Flutter"],
        "keyword": ["mobile application", "mobile app development", "iOS and Android"],
    },
    "Cloud & Platform Engineering": {
        "title": ["cloud engineer", "cloud architect", "platform engineer", "cloud support engineer"],
        "skill": ["cloud architecture", "cloud infrastructure", "AWS", "Azure", "Google Cloud", "Terraform", "Kubernetes"],
        "keyword": ["cloud migration", "cloud infrastructure", "infrastructure platform"],
    },
    "Solutions Architecture": {
        "title": ["solution architect", "solutions architect", "enterprise architect", "software architect"],
        "skill": ["solution architecture", "enterprise architecture", "system design", "architecture design"],
        "keyword": ["reference architecture", "technical architecture", "architecture patterns"],
    },
    "Project & Program Management": {
        "title": ["project manager", "program manager", "programme manager", "project coordinator", "program coordinator"],
        "skill": ["project management", "program management", "Agile", "Scrum", "project planning", "risk management"],
        "keyword": ["project delivery", "program delivery", "project planning", "stakeholder management"],
    },
    "UX/UI Design": {
        "title": ["UX designer", "UI designer", "product designer", "interaction designer", "user experience designer"],
        "skill": ["UX design", "UI design", "UI/UX", "Figma", "interaction design", "user research", "prototyping"],
        "keyword": ["user experience design", "interface design", "interaction design", "design systems"],
    },
    "Graphic & Visual Design": {
        "title": ["graphic designer", "visual designer", "brand designer", "motion designer"],
        "skill": ["graphic design", "visual design", "brand design", "motion graphics", "Adobe Illustrator", "Adobe Photoshop"],
        "keyword": ["visual communication", "brand identity", "graphic design"],
    },
    "Sales & Business Development": {
        "title": ["sales representative", "account executive", "business development manager", "presales consultant", "pre-sales engineer"],
        "skill": ["sales", "business development", "account management", "salesforce", "sales operations", "lead generation"],
        "keyword": ["pipeline development", "quota attainment", "customer acquisition", "sales strategy"],
    },
    "Marketing & Communications": {
        "title": ["marketing manager", "growth marketer", "content strategist", "SEO specialist", "communications manager"],
        "skill": ["digital marketing", "content marketing", "SEO", "communications", "brand marketing", "marketing analytics"],
        "keyword": ["public relations", "growth marketing", "content strategy", "marketing campaigns"],
    },
    "Customer Success": {
        "title": ["customer success manager", "client success manager", "implementation specialist", "customer onboarding specialist"],
        "skill": ["customer success", "client success", "customer onboarding", "implementation management", "customer retention"],
        "keyword": ["customer adoption", "customer retention", "client onboarding", "customer health"],
    },
    "Customer Support": {
        "title": ["customer support representative", "customer service representative", "customer care specialist", "support representative"],
        "skill": ["customer support", "customer service", "technical support", "help desk", "service desk"],
        "keyword": ["customer care", "call center", "technical assistance", "support operations"],
    },
    "Human Resources & Recruiting": {
        "title": ["recruiter", "talent acquisition specialist", "HR manager", "people operations manager", "HR business partner"],
        "skill": ["recruiting", "talent acquisition", "human resources", "HRIS", "employee relations", "people operations"],
        "keyword": ["candidate sourcing", "talent acquisition", "workforce planning", "employee engagement"],
    },
    "Research & Laboratory Science": {
        "title": ["research scientist", "research associate", "laboratory scientist", "lab technician", "laboratory researcher"],
        "skill": ["laboratory research", "research methods", "clinical research", "molecular biology", "data analysis"],
        "keyword": ["laboratory research", "scientific research", "experimental design", "research study"],
    },
    "Healthcare & Clinical": {
        "title": ["nurse", "physician", "clinical coordinator", "medical assistant", "pharmacist", "therapist"],
        "skill": ["patient care", "clinical research", "nursing", "pharmacy", "healthcare", "medical records"],
        "keyword": ["clinical care", "patient services", "healthcare delivery", "medical practice"],
    },
    "Education & Teaching": {
        "title": ["teacher", "educator", "instructor", "lecturer", "professor", "tutor"],
        "skill": ["teaching", "curriculum development", "lesson planning", "instructional design", "education"],
        "keyword": ["curriculum development", "classroom instruction", "student learning", "educational programs"],
    },
    "Legal": {
        "title": ["attorney", "lawyer", "legal counsel", "paralegal", "legal assistant", "solicitor"],
        "skill": ["legal research", "contract review", "corporate law", "litigation", "compliance"],
        "keyword": ["legal advice", "legal proceedings", "contract negotiation", "regulatory compliance"],
    },
    "Retail & Hospitality": {
        "title": ["retail associate", "store manager", "hotel manager", "restaurant manager", "chef", "guest services"],
        "skill": ["retail operations", "hospitality", "food service", "merchandising", "point of sale", "guest services"],
        "keyword": ["hotel operations", "restaurant operations", "front of house", "retail store"],
    },
    "Full Stack": {
        "title": ["full stack developer", "full-stack developer", "full stack engineer", "full-stack engineer", "full stack software engineer", "full stack web developer", "full stack application developer", "fullstack developer"],
        "skill": ["full-stack development", "end-to-end web development", "frontend and backend development", "client-server application development", "full-stack web applications", "REST API and UI integration", "database-backed application development", "web application architecture"],
        "keyword": ["own the frontend and backend", "end-to-end application development", "full stack product development", "full-stack web application", "frontend-to-backend integration", "complete web application lifecycle"],
    },
    "IT Support & Systems Administration": {
        "title": ["IT support specialist", "IT support analyst", "help desk technician", "helpdesk analyst", "service desk analyst", "desktop support technician", "systems administrator", "system administrator", "IT systems administrator", "endpoint administrator", "IT operations specialist"],
        "skill": ["IT service management", "ITIL", "ServiceNow", "Active Directory", "Microsoft 365 administration", "Microsoft Intune", "SCCM", "endpoint management", "desktop troubleshooting", "Windows Server administration", "user provisioning", "ticketing systems"],
        "keyword": ["service desk support", "incident and request management", "end-user computing support", "hardware and software troubleshooting", "endpoint deployment", "account provisioning and access support", "IT asset management"],
    },
    "Network Engineering": {
        "title": ["network engineer", "network administrator", "network operations engineer", "network security engineer", "wireless network engineer", "NOC engineer", "telecommunications engineer", "network infrastructure engineer", "network architect"],
        "skill": ["TCP/IP", "routing and switching", "BGP", "OSPF", "VLAN", "DNS and DHCP", "Cisco networking", "Juniper networking", "SD-WAN", "firewall administration", "wireless networking", "network monitoring"],
        "keyword": ["network infrastructure operations", "network capacity planning", "LAN and WAN design", "network outage troubleshooting", "data center networking", "network traffic analysis", "telecommunications network operations"],
    },
    "Database Administration": {
        "title": ["database administrator", "database engineer", "database operations engineer", "SQL Server DBA", "Oracle DBA", "PostgreSQL DBA", "MySQL DBA", "database reliability engineer", "database platform engineer", "database developer"],
        "skill": ["database administration", "SQL performance tuning", "query optimization", "database backup and recovery", "database replication", "database high availability", "PostgreSQL administration", "Oracle Database administration", "Microsoft SQL Server administration", "MySQL administration", "database migration", "database security"],
        "keyword": ["database performance monitoring", "database backup strategy", "disaster recovery for databases", "database replication and failover", "database schema management", "SQL query tuning", "production database operations"],
    },
    "Civil Engineering": {
        "title": ["civil engineer", "structural engineer", "geotechnical engineer", "transportation engineer", "highway engineer", "water resources engineer", "drainage engineer", "site civil engineer", "bridge engineer", "civil design engineer", "land development engineer"],
        "skill": ["structural analysis", "geotechnical engineering", "roadway design", "highway design", "stormwater management", "water resources engineering", "AutoCAD Civil 3D", "site grading", "building codes"],
        "keyword": ["civil infrastructure design", "land development projects", "structural design calculations", "transportation infrastructure", "stormwater drainage design", "construction document preparation", "public works engineering"],
    },
    "Mechanical Engineering": {
        "title": ["mechanical engineer", "HVAC engineer", "thermal engineer", "mechanical design engineer", "product design engineer", "manufacturing design engineer", "rotating equipment engineer", "piping engineer", "maintenance engineer", "tooling engineer"],
        "skill": ["mechanical design", "thermodynamics", "heat transfer", "fluid mechanics", "HVAC design", "finite element analysis", "SolidWorks", "CATIA", "Creo Parametric", "GD&T", "piping design"],
        "keyword": ["mechanical system design", "thermal systems analysis", "design for manufacturability", "mechanical component development", "equipment reliability engineering", "HVAC system design", "product validation testing"],
    },
    "Electrical & Electronics Engineering": {
        "title": ["electrical engineer", "electronics engineer", "electrical design engineer", "power systems engineer", "hardware engineer", "embedded hardware engineer", "electrical controls engineer", "power electronics engineer", "PCB design engineer", "instrumentation engineer"],
        "skill": ["circuit design", "PCB layout", "power electronics", "electrical power systems", "electrical schematics", "analog circuit design", "digital electronics", "signal processing", "Verilog", "VHDL", "PLC programming", "electrical testing"],
        "keyword": ["electrical system design", "printed circuit board design", "power distribution design", "embedded hardware development", "electrical protection systems", "control panel design", "hardware verification and validation"],
    },
    "Chemical & Process Engineering": {
        "title": ["chemical engineer", "process engineer", "chemical process engineer", "process safety engineer", "process design engineer", "refinery process engineer", "petrochemical engineer", "bioprocess engineer", "process development engineer"],
        "skill": ["chemical process design", "process simulation", "Aspen Plus", "Aspen HYSYS", "process engineering", "process safety management", "HAZOP", "chemical reaction engineering", "mass and energy balances", "process control", "P&ID"],
        "keyword": ["chemical plant operations", "process design calculations", "process hazard analysis", "process optimization", "chemical production scale-up", "refinery process operations", "process safety reviews"],
    },
    "Industrial & Manufacturing Engineering": {
        "title": ["industrial engineer", "manufacturing engineer", "production engineer", "process improvement engineer", "manufacturing process engineer", "lean manufacturing engineer", "quality engineer manufacturing", "manufacturing systems engineer", "production planning engineer"],
        "skill": ["lean manufacturing", "six sigma", "continuous improvement", "manufacturing process design", "production planning", "statistical process control", "root cause analysis", "value stream mapping", "operations research", "factory layout design", "Kaizen", "APQP"],
        "keyword": ["manufacturing process optimization", "production line efficiency", "factory operations improvement", "design for manufacturability", "capacity and throughput planning", "scrap reduction", "lean production systems"],
    },
    "Environmental Engineering": {
        "title": ["environmental engineer", "environmental compliance engineer", "water resources engineer", "wastewater engineer", "air quality engineer", "remediation engineer", "environmental consultant", "sustainability engineer", "environmental health and safety engineer"],
        "skill": ["environmental impact assessment", "environmental permitting", "wastewater treatment", "water quality analysis", "air emissions monitoring", "contaminated site remediation", "environmental compliance", "EPA regulations", "environmental sampling", "sustainability reporting"],
        "keyword": ["environmental remediation projects", "wastewater treatment design", "air quality compliance", "environmental site assessment", "environmental permitting and reporting", "water resource protection", "pollution prevention"],
    },
    "Biomedical Engineering": {
        "title": ["biomedical engineer", "medical device engineer", "clinical engineer", "biomedical equipment technician", "medical device design engineer", "biomechanical engineer", "biomedical systems engineer", "regulatory biomedical engineer", "rehabilitation engineer"],
        "skill": ["medical device design", "biomedical instrumentation", "biomechanics", "medical imaging systems", "FDA design controls", "ISO 13485", "IEC 60601", "design verification and validation", "biocompatibility", "clinical engineering", "risk management ISO 14971", "medical device quality systems"],
        "keyword": ["medical device development", "biomedical product design", "medical equipment management", "clinical technology support", "medical device regulatory compliance", "design history file", "medical device verification testing"],
    },
    "Aerospace Engineering": {
        "title": ["aerospace engineer", "aeronautical engineer", "aircraft design engineer", "propulsion engineer", "flight test engineer", "avionics engineer", "aerospace systems engineer", "spacecraft engineer", "aerodynamics engineer"],
        "skill": ["aerodynamics", "flight dynamics", "aircraft structures", "propulsion systems", "avionics systems", "flight control systems", "Computational Fluid Dynamics", "ANSYS Fluent", "aircraft performance analysis", "spacecraft systems engineering", "DO-178C", "AS9100"],
        "keyword": ["aircraft design and development", "aerospace systems integration", "flight test planning", "airworthiness compliance", "spacecraft mission design", "aircraft performance modeling", "aerospace propulsion development"],
    },
    "Automotive Engineering": {
        "title": ["automotive engineer", "vehicle systems engineer", "automotive design engineer", "automotive test engineer", "powertrain engineer", "EV powertrain engineer", "automotive software engineer", "vehicle dynamics engineer", "automotive manufacturing engineer"],
        "skill": ["vehicle dynamics", "automotive powertrain", "electric vehicle systems", "automotive embedded systems", "ADAS", "automotive functional safety", "AUTOSAR", "CAN bus", "automotive diagnostics", "battery management systems", "automotive validation testing", "ISO 26262"],
        "keyword": ["vehicle development programs", "electric vehicle powertrain", "automotive systems integration", "vehicle performance testing", "automotive functional safety compliance", "advanced driver assistance systems", "automotive product validation"],
    },
    "Robotics & Mechatronics": {
        "title": ["robotics engineer", "roboticist", "mechatronics engineer", "robotics software engineer", "robotics controls engineer", "automation robotics engineer", "robotics research engineer", "robotics systems engineer", "robotics technician"],
        "skill": ["robotics engineering", "robot operating system ROS", "robot motion planning", "robot control systems", "industrial robotics", "robotics perception", "computer vision for robotics", "PLC and robotics integration", "mechatronics design", "servo motion control", "robot simulation", "robotics sensor integration"],
        "keyword": ["robotic system integration", "autonomous mobile robots", "robot arm programming", "industrial automation systems", "robotics research and development", "robot motion control", "robotics commissioning"],
    },
    "Architecture & Building Design": {
        "title": ["architectural designer", "building architect", "registered architect", "architectural technologist", "architectural project designer", "interior architect", "landscape architect", "BIM architect", "architectural associate", "building design consultant"],
        "skill": ["architectural design", "building information modeling", "Revit", "AutoCAD Architecture", "construction documentation", "building codes and zoning", "architectural visualization", "building envelope design", "space planning", "SketchUp", "Rhino 3D"],
        "keyword": ["building design development", "architectural construction documents", "schematic design and design development", "building permit drawings", "architectural project delivery", "building code compliance", "BIM coordination"],
    },
    "Construction & Skilled Trades": {
        "title": ["electrician", "plumber", "carpenter", "welder", "HVAC technician", "pipefitter", "millwright", "mason", "heavy equipment operator", "construction superintendent", "construction estimator", "quantity surveyor", "site supervisor", "roofer", "machinist"],
        "skill": ["electrical wiring", "plumbing installation", "structural welding", "carpentry", "HVAC installation and repair", "pipefitting", "blueprint reading", "construction estimating", "quantity takeoff", "heavy equipment operation", "Revit construction", "AutoCAD construction", "construction site safety", "OSHA safety", "concrete formwork"],
        "keyword": ["commercial construction projects", "residential construction work", "construction site supervision", "building trades installation", "construction cost estimation", "jobsite safety compliance", "construction project scheduling"],
    },
    "Engineering (Unspecified)": {
        "title": ["engineer", "engineering technician", "engineering associate", "graduate engineer trainee", "field engineer", "project engineer", "engineering specialist"],
        "skill": ["engineering design", "engineering change management", "technical drawing interpretation", "engineering root cause analysis", "engineering testing", "design for manufacturability", "failure analysis", "engineering project delivery"],
        "keyword": ["engineering design and development", "engineering test and validation", "multidisciplinary engineering projects", "engineering change orders", "technical engineering support", "engineering requirements management"],
    },
}

# Add high-frequency non-engineering titles that are commonly named differently
# across job boards while keeping the existing category boundaries intact.
_DEFAULT_ROLE_CATEGORY_SIGNALS["Marketing & Communications"]["title"].extend([
    "content writer", "copywriter", "technical writer", "social media manager", "public relations specialist", "communications specialist", "content editor", "content marketing manager",
])
_DEFAULT_ROLE_CATEGORY_SIGNALS["Marketing & Communications"]["skill"].extend([
    "copywriting", "content writing", "technical writing", "social media marketing", "email marketing", "public relations", "editorial planning", "content management systems",
])
_DEFAULT_ROLE_CATEGORY_SIGNALS["Marketing & Communications"]["keyword"].extend([
    "content calendar management", "marketing copy development", "editorial content production", "media relations", "social media campaign management",
])
_DEFAULT_ROLE_CATEGORY_SIGNALS["Finance & Accounting"]["title"].extend([
    "accounts payable analyst", "accounts receivable analyst", "treasury analyst", "cost accountant", "tax preparer", "financial planning analyst", "credit analyst", "investment analyst", "risk analyst",
])
_DEFAULT_ROLE_CATEGORY_SIGNALS["Finance & Accounting"]["skill"].extend([
    "treasury management", "corporate finance", "credit analysis", "accounts reconciliation", "internal controls", "statutory audit", "cash flow forecasting", "financial variance analysis",
])
_DEFAULT_ROLE_CATEGORY_SIGNALS["Finance & Accounting"]["keyword"].extend([
    "quarterly financial close", "cash flow forecasting", "financial control testing", "tax return preparation", "treasury operations",
])
_DEFAULT_ROLE_CATEGORY_SIGNALS["Sales & Business Development"]["title"].extend([
    "sales development representative", "business development representative", "inside sales representative", "sales operations analyst", "territory sales manager", "channel sales manager", "key account manager",
])
_DEFAULT_ROLE_CATEGORY_SIGNALS["Sales & Business Development"]["skill"].extend([
    "sales pipeline management", "prospecting", "solution selling", "sales forecasting", "channel partner management", "customer relationship management CRM", "sales enablement",
])
_DEFAULT_ROLE_CATEGORY_SIGNALS["Sales & Business Development"]["keyword"].extend([
    "sales development pipeline", "business-to-business sales", "new business acquisition", "territory account growth",
])

# Additional occupation labels and domain-specific evidence broaden coverage
# without using generic transferable skills as category triggers.
_ROLE_CATEGORY_SIGNAL_EXPANSIONS = {
    "Finance & Accounting": {
        "title": ["treasury analyst", "credit analyst"],
        "skill": ["cash flow forecasting", "financial controls testing"],
        "keyword": ["working capital analysis", "treasury operations"],
    },
    "Business Analysis": {
        "title": ["business intelligence analyst", "process improvement analyst"],
        "skill": ["BPMN process modeling", "requirements traceability"],
        "keyword": ["business case development", "functional requirements documentation"],
    },
    "Software Development": {
        "title": ["application developer", "web application developer"],
        "skill": ["object-oriented programming", "code review"],
        "keyword": ["software feature development", "application release engineering"],
    },
    "Backend": {
        "title": ["API developer", "server-side developer"],
        "skill": ["RESTful API design", "API authentication"],
        "keyword": ["scalable backend services", "distributed service architecture"],
    },
    "Frontend": {
        "title": ["UI developer", "web interface developer"],
        "skill": ["responsive web design", "web accessibility"],
        "keyword": ["frontend performance optimization", "design system implementation"],
    },
    "Data Science & Analytics": {
        "title": ["business intelligence developer", "quantitative analyst"],
        "skill": ["A/B testing", "SQL data analysis"],
        "keyword": ["dashboard development and reporting", "decision support analytics"],
    },
    "Data Engineering": {
        "title": ["ETL engineer", "data warehouse engineer"],
        "skill": ["Snowflake data platform", "data modeling"],
        "keyword": ["batch and streaming data pipelines", "data ingestion and transformation"],
    },
    "AI & Machine Learning": {
        "title": ["computer vision engineer", "MLOps engineer"],
        "skill": ["feature engineering", "machine learning model evaluation"],
        "keyword": ["machine learning model deployment", "generative AI application development"],
    },
    "DevOps & SRE": {
        "title": ["infrastructure engineer", "cloud operations engineer"],
        "skill": ["CI/CD pipeline management", "Kubernetes operations"],
        "keyword": ["production infrastructure automation", "site reliability operations"],
    },
    "Cybersecurity": {
        "title": ["security operations analyst", "information security specialist"],
        "skill": ["security information and event management", "digital forensics"],
        "keyword": ["security incident investigation", "identity threat detection"],
    },
    "QA & Test Engineering": {
        "title": ["software development engineer in test", "quality assurance analyst"],
        "skill": ["test case design", "API test automation"],
        "keyword": ["software release quality validation", "automated regression testing"],
    },
    "Product Management": {
        "title": ["product owner", "product analyst"],
        "skill": ["product backlog management", "product analytics"],
        "keyword": ["product discovery and prioritization", "product launch planning"],
    },
    "Operations & Supply Chain": {
        "title": ["logistics analyst", "demand planner"],
        "skill": ["inventory planning", "warehouse management systems"],
        "keyword": ["distribution network operations", "supply and demand planning"],
    },
    "Mobile": {
        "title": ["Android developer", "iOS developer"],
        "skill": ["Swift app development", "Kotlin app development"],
        "keyword": ["mobile application release", "native mobile app development"],
    },
    "Cloud & Platform Engineering": {
        "title": ["cloud infrastructure engineer", "Kubernetes platform engineer"],
        "skill": ["cloud infrastructure as code", "container orchestration"],
        "keyword": ["cloud platform reliability", "multi-cloud infrastructure operations"],
    },
    "Solutions Architecture": {
        "title": ["integration architect", "enterprise solutions architect"],
        "skill": ["enterprise integration patterns", "solution design documentation"],
        "keyword": ["enterprise system integration", "technical solution design"],
    },
    "Project & Program Management": {
        "title": ["delivery manager", "project control manager"],
        "skill": ["project portfolio management", "program risk management"],
        "keyword": ["cross-functional program delivery", "project governance and controls"],
    },
    "UX/UI Design": {
        "title": ["user researcher", "interaction designer"],
        "skill": ["usability evaluation", "information architecture"],
        "keyword": ["user-centered product design", "accessibility-focused interface design"],
    },
    "Graphic & Visual Design": {
        "title": ["brand designer", "motion graphics designer"],
        "skill": ["brand identity design", "Adobe Illustrator"],
        "keyword": ["visual brand system development", "digital campaign creative production"],
    },
    "Sales & Business Development": {
        "title": ["channel sales manager", "sales operations analyst"],
        "skill": ["sales pipeline forecasting", "channel partner enablement"],
        "keyword": ["enterprise account growth", "new customer acquisition"],
    },
    "Marketing & Communications": {
        "title": ["digital marketing specialist", "communications specialist"],
        "skill": ["search engine marketing", "editorial content planning"],
        "keyword": ["integrated marketing campaign management", "brand communications strategy"],
    },
    "Customer Success": {
        "title": ["client success manager", "customer implementation manager"],
        "skill": ["customer adoption planning", "renewal forecasting"],
        "keyword": ["customer retention programs", "post-sale account management"],
    },
    "Customer Support": {
        "title": ["technical support representative", "service desk analyst"],
        "skill": ["support ticket triage", "ITIL incident management"],
        "keyword": ["technical issue resolution", "customer case management"],
    },
    "Human Resources & Recruiting": {
        "title": ["people operations specialist", "HR recruiter"],
        "skill": ["applicant tracking system administration", "employee relations casework"],
        "keyword": ["employee lifecycle administration", "recruitment pipeline management"],
    },
    "Research & Laboratory Science": {
        "title": ["laboratory technologist", "scientific research assistant"],
        "skill": ["laboratory quality control", "research data analysis"],
        "keyword": ["laboratory sample processing", "experimental data collection"],
    },
    "Healthcare & Clinical": {
        "title": ["physical therapist", "medical assistant"],
        "skill": ["clinical documentation", "patient assessment"],
        "keyword": ["direct patient care", "clinical treatment planning"],
    },
    "Education & Teaching": {
        "title": ["curriculum designer", "instructional facilitator"],
        "skill": ["learning experience design", "student learning assessment"],
        "keyword": ["instructional material development", "classroom curriculum delivery"],
    },
    "Legal": {
        "title": ["contracts manager", "compliance counsel"],
        "skill": ["contract review and negotiation", "legal case management"],
        "keyword": ["commercial contract administration", "regulatory legal advice"],
    },
    "Retail & Hospitality": {
        "title": ["hotel operations manager", "restaurant supervisor"],
        "skill": ["hotel property management systems", "food service operations"],
        "keyword": ["front desk and guest services", "retail store operations"],
    },
    "Full Stack": {
        "title": ["full-stack software engineer", "web application engineer"],
        "skill": ["end-to-end web development", "frontend and backend integration"],
        "keyword": ["full-stack application development", "end-to-end product implementation"],
    },
    "IT Support & Systems Administration": {
        "title": ["desktop support technician", "systems administrator"],
        "skill": ["Microsoft Active Directory", "endpoint device management"],
        "keyword": ["enterprise desktop support", "IT service desk operations"],
    },
    "Network Engineering": {
        "title": ["network administrator", "network operations engineer"],
        "skill": ["routing and switching", "network traffic analysis"],
        "keyword": ["enterprise network operations", "network infrastructure troubleshooting"],
    },
    "Database Administration": {
        "title": ["database reliability engineer", "database developer"],
        "skill": ["database performance tuning", "database backup and recovery"],
        "keyword": ["production database administration", "high availability database systems"],
    },
    "Civil Engineering": {
        "title": ["transportation engineer", "water resources engineer"],
        "skill": ["stormwater drainage design", "structural design calculations"],
        "keyword": ["transportation infrastructure design", "civil site development"],
    },
    "Mechanical Engineering": {
        "title": ["product design engineer", "thermal systems engineer"],
        "skill": ["finite element analysis", "mechanical tolerance analysis"],
        "keyword": ["mechanical product development", "thermal system validation"],
    },
    "Electrical & Electronics Engineering": {
        "title": ["controls engineer", "power systems engineer"],
        "skill": ["programmable logic controller programming", "power system protection"],
        "keyword": ["electrical control system design", "power distribution engineering"],
    },
    "Chemical & Process Engineering": {
        "title": ["process safety engineer", "bioprocess engineer"],
        "skill": ["process hazard analysis", "process simulation"],
        "keyword": ["chemical plant process design", "process safety engineering"],
    },
    "Industrial & Manufacturing Engineering": {
        "title": ["quality engineer", "production planner"],
        "skill": ["statistical process control", "value stream mapping"],
        "keyword": ["manufacturing process optimization", "production capacity planning"],
    },
    "Environmental Engineering": {
        "title": ["water treatment engineer", "environmental compliance specialist"],
        "skill": ["environmental permitting", "wastewater treatment design"],
        "keyword": ["environmental impact mitigation", "water quality compliance"],
    },
    "Biomedical Engineering": {
        "title": ["medical device engineer", "clinical engineer"],
        "skill": ["medical device design controls", "medical equipment validation"],
        "keyword": ["medical device product development", "clinical technology management"],
    },
    "Aerospace Engineering": {
        "title": ["aeronautical engineer", "flight test engineer"],
        "skill": ["flight dynamics analysis", "aircraft systems integration"],
        "keyword": ["aircraft flight test programs", "aerospace systems development"],
    },
    "Automotive Engineering": {
        "title": ["vehicle test engineer", "electric vehicle systems engineer"],
        "skill": ["automotive functional safety", "vehicle dynamics simulation"],
        "keyword": ["electric vehicle systems development", "automotive product validation"],
    },
    "Robotics & Mechatronics": {
        "title": ["automation engineer", "robotics technician"],
        "skill": ["robot motion planning", "robotic system integration"],
        "keyword": ["industrial robot commissioning", "autonomous robotic systems"],
    },
    "Architecture & Building Design": {
        "title": ["interior architect", "BIM designer"],
        "skill": ["building code compliance", "architectural construction documentation"],
        "keyword": ["building information modeling coordination", "architectural design development"],
    },
    "Construction & Skilled Trades": {
        "title": ["quantity surveyor", "HVAC installer"],
        "skill": ["construction quantity takeoff", "commercial HVAC installation"],
        "keyword": ["construction cost estimation", "building trades project delivery"],
    },
    "Engineering (Unspecified)": {
        "title": ["engineering project coordinator", "engineering field specialist"],
        "skill": ["engineering test planning", "engineering requirements traceability"],
        "keyword": ["multidisciplinary engineering delivery", "engineering verification and validation"],
    },
}
for _category, _signal_kinds in _ROLE_CATEGORY_SIGNAL_EXPANSIONS.items():
    for _kind, _values in _signal_kinds.items():
        existing = {_value.casefold() for _value in _DEFAULT_ROLE_CATEGORY_SIGNALS[_category][_kind]}
        _DEFAULT_ROLE_CATEGORY_SIGNALS[_category][_kind].extend(
            _value for _value in _values if _value.casefold() not in existing
        )


def _normalize(value: str) -> str:
    value = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return " ".join(re.sub(r"[^\w+#./-]+", " ", value, flags=re.UNICODE).split())


def _clean_label(value: object) -> str:
    label = " ".join(str(value or "").split()).strip()
    if not label or len(label) > 120 or any(unicodedata.category(char).startswith("C") for char in label):
        raise ValueError("Enter a label of 1–120 visible characters.")
    return label


def _canonical_label(kind: str, value: object) -> str:
    label = _clean_label(value)
    return _SKILL_CANONICAL.get(_normalize(label), label) if kind == "skill" else label


def _canonical_search_query(kind: str, query: str) -> str:
    if kind == "skill":
        return _SKILL_CANONICAL.get(_normalize(query), query)
    return query


def invalidate_location_catalog_cache(db_path: str | Path) -> None:
    """Drop the process snapshot after an admin changes the shared location catalog."""
    key = str(Path(db_path).resolve())
    with _LOCATION_CATALOG_CACHE_LOCK:
        _LOCATION_CATALOG_CACHE.pop(key, None)
        _LOCATION_CATALOG_JSON_CACHE.pop(key, None)


def _try_create_fts(conn) -> None:
    global _FTS_AVAILABLE
    try:
        conn.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS profile_taxonomy_fts
            USING fts5(id UNINDEXED, label, path, tokenize='unicode61 remove_diacritics 2', prefix='2 3 4')
        """)
        conn.executescript("""
            CREATE TRIGGER IF NOT EXISTS profile_taxonomy_fts_insert AFTER INSERT ON profile_taxonomy_items BEGIN
              INSERT INTO profile_taxonomy_fts(id, label, path) VALUES (new.id, new.label, new.path);
            END;
            CREATE TRIGGER IF NOT EXISTS profile_taxonomy_fts_delete AFTER DELETE ON profile_taxonomy_items BEGIN
              DELETE FROM profile_taxonomy_fts WHERE id = old.id;
            END;
            CREATE TRIGGER IF NOT EXISTS profile_taxonomy_fts_update AFTER UPDATE OF label, path ON profile_taxonomy_items BEGIN
              DELETE FROM profile_taxonomy_fts WHERE id = old.id;
              INSERT INTO profile_taxonomy_fts(id, label, path) VALUES (new.id, new.label, new.path);
            END;
        """)
    except Exception:
        _FTS_AVAILABLE = False


def _rebuild_fts_index(conn) -> None:
    """Repair an absent or partially populated FTS index after catalog seeding."""
    if not _FTS_AVAILABLE:
        return
    try:
        conn.execute("INSERT INTO profile_taxonomy_fts(profile_taxonomy_fts) VALUES('rebuild')")
    except sqlite3.Error:
        # The normalized-column search below remains available if FTS is damaged.
        pass


def _preferred_name(value: object) -> str:
    if isinstance(value, list):
        candidates = [str(item).strip() for item in value if str(item).strip()]
        return next((item for item in candidates if "\ufffd" not in item), candidates[-1] if candidates else "")
    return str(value or "").strip()


def _import_gazetteer(conn) -> None:
    source = conn.execute("SELECT value FROM profile_taxonomy_meta WHERE key='gazetteer_version'").fetchone()
    if source and source[0] == _CATALOG_VERSION:
        return
    if not _GEO_DATA_PATH.is_file():
        return

    with gzip.open(_GEO_DATA_PATH, "rt", encoding="utf-8") as stream:
        metadata = json.loads(next(stream))
        countries = metadata.get("countries", {})
        admin1 = metadata.get("admin1", {})
        country_names = {code: _preferred_name(info[0]) for code, info in countries.items() if info}
        states = {
            code: _preferred_name(info)
            for code, info in admin1.items()
            if "." in code and _preferred_name(info)
        }

        conn.execute("BEGIN IMMEDIATE")
        for country_code, country_name in country_names.items():
            conn.execute("""
                INSERT OR IGNORE INTO profile_taxonomy_items
                  (id, kind, label, parent_id, level, normalized_label, path, enabled, builtin, origin)
                VALUES (?, 'location', ?, NULL, 'country', ?, ?, 1, 1, 'gazetteer')
            """, (f"geo:country:{country_code}", country_name, _normalize(country_name), country_name))
        for admin_code, state_name in states.items():
            country_code = admin_code.split(".", 1)[0]
            country_name = country_names.get(country_code)
            if not country_name:
                continue
            conn.execute("""
                INSERT OR IGNORE INTO profile_taxonomy_items
                  (id, kind, label, parent_id, level, normalized_label, path, enabled, builtin, origin)
                VALUES (?, 'location', ?, ?, 'state', ?, ?, 1, 1, 'gazetteer')
            """, (f"geo:state:{admin_code}", state_name, f"geo:country:{country_code}", _normalize(state_name), f"{state_name}, {country_name}"))

        batch: list[tuple[Any, ...]] = []
        for line in stream:
            row = json.loads(line)
            if not isinstance(row, list) or len(row) < 6:
                continue
            geoname_id, name, ascii_name, country_code, admin_code, _population = row[:6]
            city_name = str(name or "").strip()
            if "\ufffd" in city_name and ascii_name:
                city_name = str(ascii_name).strip()
            country_name = country_names.get(str(country_code))
            if not city_name or not country_name:
                continue
            state_id = f"geo:state:{admin_code}" if admin_code and admin_code in states else ""
            parent_id = state_id or f"geo:country:{country_code}"
            parent_label = states.get(admin_code, country_name) if state_id else country_name
            path = f"{city_name}, {parent_label}, {country_name}" if state_id else f"{city_name}, {country_name}"
            batch.append((f"geo:city:{geoname_id}", city_name, parent_id, _normalize(city_name), path))
            if len(batch) >= 2000:
                conn.executemany("""
                    INSERT OR IGNORE INTO profile_taxonomy_items
                      (id, kind, label, parent_id, level, normalized_label, path, enabled, builtin, origin)
                    VALUES (?, 'location', ?, ?, 'city', ?, ?, 1, 1, 'gazetteer')
                """, batch)
                batch.clear()
        if batch:
            conn.executemany("""
                INSERT OR IGNORE INTO profile_taxonomy_items
                  (id, kind, label, parent_id, level, normalized_label, path, enabled, builtin, origin)
                VALUES (?, 'location', ?, ?, 'city', ?, ?, 1, 1, 'gazetteer')
            """, batch)
        conn.execute("INSERT OR REPLACE INTO profile_taxonomy_meta(key, value) VALUES ('gazetteer_version', ?)", (_CATALOG_VERSION,))


def init_schema(db_path: str | Path, role_categories: Iterable[str], resume_skills: Iterable[str]) -> None:
    """Create catalog/index tables and idempotently seed the shared defaults."""
    global _BUILTIN_LABELS
    roles = tuple(dict.fromkeys(_clean_label(value) for value in role_categories))
    skills = tuple(dict.fromkeys(_canonical_label("skill", value) for value in (*_CURATED_SKILLS, *resume_skills)))
    _BUILTIN_LABELS = {"role": roles, "skill": skills}
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    with _INIT_LOCK, DB_LOCK, connect_sqlite(db_path) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS profile_taxonomy_items (
              id TEXT PRIMARY KEY,
              kind TEXT NOT NULL CHECK(kind IN ('role','skill','location')),
              label TEXT NOT NULL,
              parent_id TEXT,
              level TEXT NOT NULL,
              normalized_label TEXT NOT NULL,
              path TEXT NOT NULL,
              enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
              builtin INTEGER NOT NULL DEFAULT 0 CHECK(builtin IN (0,1)),
              origin TEXT NOT NULL DEFAULT 'custom',
              created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
              updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_profile_taxonomy_lookup ON profile_taxonomy_items(kind, enabled, level, normalized_label)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_profile_taxonomy_parent ON profile_taxonomy_items(kind, parent_id, enabled, normalized_label)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_profile_taxonomy_path ON profile_taxonomy_items(kind, path)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS profile_role_title_mappings (
              id TEXT PRIMARY KEY,
              category_id TEXT NOT NULL REFERENCES profile_taxonomy_items(id),
              title TEXT NOT NULL,
              normalized_title TEXT NOT NULL UNIQUE,
              created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_profile_role_title_mappings_category ON profile_role_title_mappings(category_id, normalized_title)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS profile_role_category_overrides (
              category_id TEXT PRIMARY KEY REFERENCES profile_taxonomy_items(id) ON DELETE CASCADE,
              updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS profile_role_category_signals (
              id TEXT PRIMARY KEY,
              category_id TEXT NOT NULL REFERENCES profile_taxonomy_items(id) ON DELETE CASCADE,
              kind TEXT NOT NULL CHECK(kind IN ('title','skill','keyword')),
              value TEXT NOT NULL,
              normalized_value TEXT NOT NULL,
              created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
              UNIQUE(category_id, kind, normalized_value)
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_profile_role_category_signals_category ON profile_role_category_signals(category_id,kind,normalized_value)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS profile_role_title_suggestions (
              id TEXT PRIMARY KEY,
              user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              category_id TEXT NOT NULL REFERENCES profile_taxonomy_items(id) ON DELETE CASCADE,
              title TEXT NOT NULL,
              normalized_title TEXT NOT NULL,
              status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),
              submitted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
              reviewed_at TEXT,
              reviewed_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
              UNIQUE(user_id, category_id, normalized_title)
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_profile_role_title_suggestions_queue ON profile_role_title_suggestions(status, submitted_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_profile_role_title_suggestions_user ON profile_role_title_suggestions(user_id, category_id, normalized_title)")
        conn.execute("CREATE TABLE IF NOT EXISTS profile_taxonomy_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS profile_taxonomy_requests (
              id TEXT PRIMARY KEY,
              user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              kind TEXT NOT NULL CHECK(kind IN ('role','skill','location')),
              label TEXT NOT NULL,
              normalized_label TEXT NOT NULL,
              status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),
              catalog_item_id TEXT,
              submitted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
              reviewed_at TEXT,
              reviewed_by INTEGER REFERENCES users(id) ON DELETE SET NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_profile_taxonomy_requests_queue ON profile_taxonomy_requests(status, submitted_at)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_profile_taxonomy_requests_user_pending ON profile_taxonomy_requests(user_id, kind, normalized_label) WHERE status='pending'")
        _try_create_fts(conn)
        for kind, labels in (("role", roles), ("skill", skills)):
            conn.executemany("""
                INSERT OR IGNORE INTO profile_taxonomy_items
                  (id, kind, label, parent_id, level, normalized_label, path, enabled, builtin, origin)
                VALUES (?, ?, ?, NULL, ?, ?, ?, 1, 1, 'builtin')
            """, [(f"{kind}:{_normalize(label).replace(' ', '-')}", kind, label, kind, _normalize(label), label) for label in labels])
        for category, signal_kinds in _DEFAULT_ROLE_CATEGORY_SIGNALS.items():
            normalized_category = _normalize(category)
            category_row = conn.execute(
                "SELECT id FROM profile_taxonomy_items WHERE kind='role' AND normalized_label=? LIMIT 1",
                (normalized_category,),
            ).fetchone()
            seed_key = f"role_signals_seeded:v3:{normalized_category}"
            if category_row and not conn.execute(
                "SELECT 1 FROM profile_taxonomy_meta WHERE key=?", (seed_key,),
            ).fetchone():
                category_id = category_row[0]
                configured = conn.execute(
                    "SELECT 1 FROM profile_role_category_overrides WHERE category_id=?",
                    (category_id,),
                ).fetchone()
                if not configured:
                    for signal_kind, values in signal_kinds.items():
                        for value in values:
                            clean = _clean_label(value)
                            conn.execute(
                                "INSERT OR IGNORE INTO profile_role_category_signals(id,category_id,kind,value,normalized_value) VALUES(?,?,?,?,?)",
                                (f"role-signal:{uuid.uuid4().hex}", category_id, signal_kind, clean, _normalize(clean)),
                            )
                conn.execute(
                    "INSERT INTO profile_taxonomy_meta(key,value) VALUES(?, '1')",
                    (seed_key,),
                )
        conn.commit()
        try:
            _import_gazetteer(conn)
            _rebuild_fts_index(conn)
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError, sqlite3.Error):
            conn.rollback()
    invalidate_location_catalog_cache(db_path)


def _fts_query(query: str) -> str:
    tokens = _SEARCH_TOKEN.findall(query)
    return " AND ".join(f'"{token.replace(chr(34), "")}"*' for token in tokens[:8])


def _location_search_order(query: str) -> tuple[str, list[str]]:
    """Rank exact labels and path components before incidental text matches."""
    value = query.strip()
    path = "',' || replace(lower(t.path), ', ', ',') || ','"
    return (
        f"""
        CASE
          WHEN lower(t.label)=lower(?) THEN 0
          WHEN instr({path}, ',' || lower(trim(?)) || ',') > 0 THEN 1
          WHEN substr(lower(t.label),1,length(?))=lower(?)
            OR instr({path}, ',' || lower(trim(?))) > 0 THEN 2
          ELSE 3
        END,
        CASE t.level WHEN 'country' THEN 0 WHEN 'state' THEN 1 WHEN 'city' THEN 2 ELSE 0 END,
        t.normalized_label
        """,
        [value, value, value, value, value],
    )


def _location_search_key(row, query: str) -> tuple[int, int, str]:
    """Apply the same relevance order when merging FTS and fallback rows."""
    normalized_query = _normalize(query)
    label = _normalize(row[1])
    components = [_normalize(part) for part in str(row[4]).split(",")]
    if label == normalized_query:
        relevance = 0
    elif normalized_query in components:
        relevance = 1
    elif label.startswith(normalized_query) or any(part.startswith(normalized_query) for part in components):
        relevance = 2
    else:
        relevance = 3
    level = {"country": 0, "state": 1, "city": 2}.get(row[3], 0)
    return relevance, level, label


def _options_query(conn, kind: str, q: str, parent_id: str | None, limit: int, include_disabled: bool) -> list[dict[str, Any]]:
    enabled_filter = "" if include_disabled else " AND t.enabled=1"
    params: list[Any] = [kind]
    from_sql = "profile_taxonomy_items t"
    if parent_id:
        where = "t.kind=? AND t.parent_id=?" + enabled_filter
        params.append(parent_id)
    elif kind == "location" and not q.strip():
        where = "t.kind=? AND t.level='country'" + enabled_filter
    elif q.strip():
        fts = _fts_query(q)
        if fts and _FTS_AVAILABLE:
            from_sql = "profile_taxonomy_fts JOIN profile_taxonomy_items t ON t.id=profile_taxonomy_fts.id"
            where = "profile_taxonomy_fts MATCH ? AND t.kind=?" + enabled_filter
            params = [fts, kind]
        else:
            where = "t.kind=? AND (t.normalized_label LIKE ? OR lower(t.path) LIKE ?)" + enabled_filter
            pattern = f"%{_normalize(q)}%"
            params.extend((pattern, pattern))
    else:
        where = "t.kind=?" + enabled_filter
    child_enabled_filter = "" if include_disabled else " AND c.enabled=1"
    if kind == "location" and q.strip():
        order_by, order_params = _location_search_order(q)
    else:
        order_by = """
          CASE WHEN lower(t.label)=lower(?) THEN 0 ELSE 1 END,
          CASE t.level WHEN 'country' THEN 0 WHEN 'state' THEN 1 WHEN 'city' THEN 2 ELSE 0 END,
          t.normalized_label
        """
        order_params = [q.strip()]
    sql = f"""
        SELECT t.id, t.label, t.parent_id, t.level, t.path,
          EXISTS(SELECT 1 FROM profile_taxonomy_items c WHERE c.kind=t.kind AND c.parent_id=t.id{child_enabled_filter}) AS has_children
        FROM {from_sql} WHERE {where}
        ORDER BY {order_by} LIMIT ?
    """
    params.extend((*order_params, limit))
    rows = conn.execute(sql, params).fetchall()
    if len(rows) < limit and q.strip() and _FTS_AVAILABLE:
        # FTS may be stale or partially populated on older databases. Supplement
        # its results with the normalized catalog search so matching locations
        # do not disappear when the index is incomplete.
        pattern = f"%{_normalize(q)}%"
        fallback_where = "t.kind=? AND (t.normalized_label LIKE ? OR lower(t.path) LIKE ?)" + enabled_filter
        if parent_id:
            fallback_where = "t.kind=? AND t.parent_id=? AND (t.normalized_label LIKE ? OR lower(t.path) LIKE ?)" + enabled_filter
            fallback_params: list[Any] = [kind, parent_id, pattern, pattern]
        else:
            fallback_params = [kind, pattern, pattern]
        if kind == "location":
            fallback_order, fallback_order_params = _location_search_order(q)
        else:
            fallback_order = order_by
            fallback_order_params = [q.strip()]
        fallback_sql = f"""
            SELECT t.id,t.label,t.parent_id,t.level,t.path,
              EXISTS(SELECT 1 FROM profile_taxonomy_items c WHERE c.kind=t.kind AND c.parent_id=t.id{child_enabled_filter}) AS has_children
            FROM profile_taxonomy_items t WHERE {fallback_where}
            ORDER BY {fallback_order} LIMIT ?
        """
        fallback_params.extend((*fallback_order_params, limit))
        fallback_rows = conn.execute(fallback_sql, fallback_params).fetchall()
        found = {row[0] for row in rows}
        rows.extend(row for row in fallback_rows if row[0] not in found)
        if kind == "location":
            rows.sort(key=lambda row: _location_search_key(row, q))
        rows = rows[:limit]
    return [
        {"id": row[0], "label": row[1], "parent_id": row[2], "level": row[3], "path": row[4], "has_children": bool(row[5])}
        for row in rows
    ]


def list_options(
    db_path: str | Path, kind: str, q: str = "", parent_id: str | None = None,
    limit: int = 50, *, include_disabled: bool = False,
) -> list[dict[str, Any]]:
    if kind not in {"role", "skill", "location"}:
        raise ValueError("kind must be role, skill, or location")
    max_limit = 300 if kind == "location" else 100
    bounded_limit = max(1, min(int(limit), max_limit))
    query = _canonical_search_query(kind, str(q or "")[:160])
    with connect_sqlite(db_path) as conn:
        return _options_query(conn, kind, query, parent_id, bounded_limit, include_disabled)


def list_location_catalog(db_path: str | Path) -> tuple[list[str], list[str]]:
    """Return enabled location paths and country-level defaults from the shared catalog."""
    key = str(Path(db_path).resolve())
    with _LOCATION_CATALOG_CACHE_LOCK:
        cached = _LOCATION_CATALOG_CACHE.get(key)
        if cached:
            return list(cached[0]), list(cached[1])
        with connect_sqlite(db_path) as conn:
            rows = conn.execute("""
                SELECT path, level
                FROM profile_taxonomy_items
                WHERE kind='location' AND enabled=1 AND path<>''
            """).fetchall()
        locations = tuple(str(row[0]) for row in rows)
        countries = tuple(str(row[0]) for row in rows if row[1] == "country")
        _LOCATION_CATALOG_CACHE[key] = (locations, countries)
        return list(locations), list(countries)


def location_catalog_json(db_path: str | Path) -> bytes:
    """Return a cached JSON representation for the large feed location catalog."""
    key = str(Path(db_path).resolve())
    with _LOCATION_CATALOG_CACHE_LOCK:
        cached = _LOCATION_CATALOG_JSON_CACHE.get(key)
        if cached is not None:
            return cached
        locations, countries = list_location_catalog(db_path)
        payload = json.dumps(
            {"locations": locations, "countries": countries},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        _LOCATION_CATALOG_JSON_CACHE[key] = payload
        return payload


def list_enabled_labels(db_path: str | Path, kind: str, limit: int = 2000) -> list[str]:
    """Return a bounded enabled label list; fall back to startup built-ins on DB errors."""
    if kind not in {"role", "skill"}:
        return []
    bounded_limit = max(1, min(int(limit), 2000))
    try:
        with connect_sqlite(db_path) as conn:
            rows = conn.execute(
                "SELECT label FROM profile_taxonomy_items WHERE kind=? AND enabled=1 ORDER BY builtin DESC, normalized_label LIMIT ?",
                (kind, bounded_limit),
            ).fetchall()
        return [str(row[0]) for row in rows]
    except Exception:
        pass
    return list(_BUILTIN_LABELS.get(kind, ()))[:bounded_limit]


def list_role_title_mappings(db_path: str | Path) -> dict[str, list[dict[str, Any]]]:
    with connect_sqlite(db_path) as conn:
        categories = conn.execute(
            "SELECT id,label,enabled FROM profile_taxonomy_items WHERE kind='role' ORDER BY enabled DESC,builtin DESC,normalized_label"
        ).fetchall()
        mappings = conn.execute("""
            SELECT m.id,m.title,t.id,t.label,t.enabled
            FROM profile_role_title_mappings m
            JOIN profile_taxonomy_items t ON t.id=m.category_id AND t.kind='role'
            ORDER BY t.normalized_label,m.normalized_title
        """).fetchall()
    return {
        "categories": [{"id": row[0], "label": row[1], "enabled": bool(row[2])} for row in categories],
        "mappings": [{"id": row[0], "title": row[1], "category_id": row[2],
                      "category": row[3], "enabled": bool(row[4])} for row in mappings],
    }


def list_enabled_role_title_mappings(db_path: str | Path) -> list[dict[str, str]]:
    with connect_sqlite(db_path) as conn:
        rows = conn.execute("""
            SELECT m.title,t.label
            FROM profile_role_title_mappings m
            JOIN profile_taxonomy_items t ON t.id=m.category_id AND t.kind='role' AND t.enabled=1
            ORDER BY length(m.normalized_title) DESC,m.normalized_title
        """).fetchall()
    return [{"title": row[0], "category": row[1]} for row in rows]


def add_role_title_mapping(db_path: str | Path, category_id: str, title: object) -> dict[str, Any]:
    clean = _clean_label(title)
    normalized = _normalize(clean)
    if not normalized:
        raise ValueError("Enter a job title phrase to map.")
    with DB_LOCK, connect_sqlite(db_path) as conn:
        category = conn.execute(
            "SELECT label FROM profile_taxonomy_items WHERE id=? AND kind='role' AND enabled=1",
            (category_id,),
        ).fetchone()
        if not category:
            raise ValueError("Choose an enabled job category.")
        try:
            conn.execute(
                "INSERT INTO profile_role_title_mappings(id,category_id,title,normalized_title) VALUES(?,?,?,?)",
                (f"role-title:{uuid.uuid4().hex}", category_id, clean, normalized),
            )
        except sqlite3.IntegrityError as exc:
            existing = conn.execute(
                "SELECT t.label FROM profile_role_title_mappings m JOIN profile_taxonomy_items t ON t.id=m.category_id WHERE m.normalized_title=?",
                (normalized,),
            ).fetchone()
            if existing:
                raise ValueError(f"That title phrase is already mapped to {existing[0]}.") from exc
            raise ValueError("Title mapping could not be saved. Check the selected category.") from exc
        row = conn.execute(
            "SELECT id,title,category_id FROM profile_role_title_mappings WHERE normalized_title=?",
            (normalized,),
        ).fetchone()
    return {"id": row[0], "title": row[1], "category_id": row[2], "category": category[0], "enabled": True}


def delete_role_title_mapping(db_path: str | Path, mapping_id: str) -> bool:
    with DB_LOCK, connect_sqlite(db_path) as conn:
        cursor = conn.execute("DELETE FROM profile_role_title_mappings WHERE id=?", (mapping_id,))
        return cursor.rowcount > 0


def list_role_category_signals(db_path: str | Path) -> dict[str, Any]:
    with connect_sqlite(db_path) as conn:
        categories = conn.execute(
            "SELECT id,label,enabled FROM profile_taxonomy_items WHERE kind='role' ORDER BY enabled DESC,builtin DESC,normalized_label"
        ).fetchall()
        signals = conn.execute("""
            SELECT s.id,s.category_id,t.label,s.kind,s.value
            FROM profile_role_category_signals s
            JOIN profile_taxonomy_items t ON t.id=s.category_id AND t.kind='role'
            ORDER BY t.normalized_label,s.kind,s.normalized_value
        """).fetchall()
        overrides = {
            row[0] for row in conn.execute("SELECT category_id FROM profile_role_category_overrides")
        }
        legacy_titles = conn.execute("""
            SELECT m.id,m.category_id,t.label,m.title
            FROM profile_role_title_mappings m
            JOIN profile_taxonomy_items t ON t.id=m.category_id AND t.kind='role'
            ORDER BY t.normalized_label,m.normalized_title
        """).fetchall()
    category_ids = {_normalize(row[1]): row[0] for row in categories}
    active_signal_ids = {
        (row[1], row[3], _normalize(row[4])): row[0]
        for row in signals
    }
    builtin_signals = []
    for label, signal_kinds in _DEFAULT_ROLE_CATEGORY_SIGNALS.items():
        category_id = category_ids.get(_normalize(label))
        if not category_id:
            continue
        for kind, values in signal_kinds.items():
            for value in values:
                normalized_value = _normalize(value)
                signal_id = active_signal_ids.get((category_id, kind, normalized_value))
                builtin_signals.append({
                    "id": signal_id,
                    "category_id": category_id,
                    "category": label,
                    "kind": kind,
                    "value": value,
                    "active": signal_id is not None,
                })
    return {
        "categories": [
            {"id": row[0], "label": row[1], "enabled": bool(row[2]), "configured": row[0] in overrides}
            for row in categories
        ],
        "signals": [
            {"id": row[0], "category_id": row[1], "category": row[2], "kind": row[3], "value": row[4]}
            for row in signals
        ],
        "builtin_signals": builtin_signals,
        "legacy_title_mappings": [
            {"id": row[0], "category_id": row[1], "category": row[2], "value": row[3]}
            for row in legacy_titles
        ],
    }


def list_enabled_role_category_signal_context(db_path: str | Path) -> dict[str, Any]:
    with connect_sqlite(db_path) as conn:
        signal_rows = conn.execute("""
            SELECT s.kind,s.value,t.label
            FROM profile_role_category_signals s
            JOIN profile_taxonomy_items t ON t.id=s.category_id AND t.kind='role' AND t.enabled=1
            ORDER BY t.normalized_label,s.kind,s.normalized_value
        """).fetchall()
        title_rows = conn.execute("""
            SELECT m.title,t.label
            FROM profile_role_title_mappings m
            JOIN profile_taxonomy_items t ON t.id=m.category_id AND t.kind='role' AND t.enabled=1
            ORDER BY length(m.normalized_title) DESC,m.normalized_title
        """).fetchall()
        override_rows = conn.execute("""
            SELECT t.label FROM profile_role_category_overrides o
            JOIN profile_taxonomy_items t ON t.id=o.category_id AND t.kind='role' AND t.enabled=1
        """).fetchall()
    signals = [
        {"kind": row[0], "value": row[1], "category": row[2]} for row in signal_rows
    ]
    signals.extend(
        {"kind": "title", "value": row[0], "category": row[1]} for row in title_rows
    )
    return {"signals": signals, "overrides": [row[0] for row in override_rows]}


def add_role_category_signal(
    db_path: str | Path, category_id: str, kind: str, value: object,
) -> dict[str, Any]:
    signal_kind = str(kind or "").strip().casefold()
    if signal_kind not in {"title", "skill", "keyword"}:
        raise ValueError("Choose a title, skill, or keyword criterion.")
    clean = _clean_label(value)
    normalized = _normalize(clean)
    if not normalized:
        raise ValueError("Enter a title, skill, or keyword.")
    with DB_LOCK, connect_sqlite(db_path) as conn:
        category = conn.execute(
            "SELECT label FROM profile_taxonomy_items WHERE id=? AND kind='role' AND enabled=1",
            (category_id,),
        ).fetchone()
        if not category:
            raise ValueError("Choose an enabled job category.")
        try:
            conn.execute(
                "INSERT INTO profile_role_category_signals(id,category_id,kind,value,normalized_value) VALUES(?,?,?,?,?)",
                (f"role-signal:{uuid.uuid4().hex}", category_id, signal_kind, clean, normalized),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError("That criterion already exists for this category.") from exc
        conn.execute(
            "INSERT INTO profile_role_category_overrides(category_id) VALUES(?) ON CONFLICT(category_id) DO UPDATE SET updated_at=CURRENT_TIMESTAMP",
            (category_id,),
        )
        row = conn.execute(
            "SELECT id FROM profile_role_category_signals WHERE category_id=? AND kind=? AND normalized_value=?",
            (category_id, signal_kind, normalized),
        ).fetchone()
    return {"id": row[0], "category_id": category_id, "category": category[0], "kind": signal_kind, "value": clean}


def delete_role_category_signal(db_path: str | Path, signal_id: str) -> bool:
    with DB_LOCK, connect_sqlite(db_path) as conn:
        row = conn.execute(
            "SELECT category_id FROM profile_role_category_signals WHERE id=?", (signal_id,),
        ).fetchone()
        if not row:
            return False
        conn.execute(
            "INSERT INTO profile_role_category_overrides(category_id) VALUES(?) ON CONFLICT(category_id) DO UPDATE SET updated_at=CURRENT_TIMESTAMP",
            (row[0],),
        )
        conn.execute("DELETE FROM profile_role_category_signals WHERE id=?", (signal_id,))
        return True


def restore_role_category_defaults(db_path: str | Path, category_id: str) -> bool:
    with DB_LOCK, connect_sqlite(db_path) as conn:
        category = conn.execute(
            "SELECT label FROM profile_taxonomy_items WHERE id=? AND kind='role'",
            (category_id,),
        ).fetchone()
        if not category:
            return False
        conn.execute("DELETE FROM profile_role_category_signals WHERE category_id=?", (category_id,))
        conn.execute("DELETE FROM profile_role_category_overrides WHERE category_id=?", (category_id,))
        defaults = next((
            rules for label, rules in _DEFAULT_ROLE_CATEGORY_SIGNALS.items()
            if _normalize(label) == _normalize(category[0])
        ), {})
        for kind, values in defaults.items():
            for value in values:
                clean = _clean_label(value)
                conn.execute(
                    "INSERT OR IGNORE INTO profile_role_category_signals(id,category_id,kind,value,normalized_value) VALUES(?,?,?,?,?)",
                    (f"role-signal:{uuid.uuid4().hex}", category_id, kind, clean, _normalize(clean)),
                )
        return True


def suggest_role_categories_from_skills(
    db_path: str | Path, skills: Iterable[object], limit: int = 8,
) -> list[dict[str, Any]]:
    selected = {_normalize(str(skill or "")) for skill in skills}
    selected.discard("")
    if not selected:
        return []
    context = list_enabled_role_category_signal_context(db_path)
    matched: dict[str, set[str]] = {}
    for signal in context["signals"]:
        if signal["kind"] != "skill":
            continue
        normalized_signal = _normalize(signal["value"])
        hits = {skill for skill in selected if skill == normalized_signal}
        if not hits:
            hits = {
                skill for skill in selected
                if (
                    f" {normalized_signal} " in f" {skill} "
                    or f" {skill} " in f" {normalized_signal} "
                )
            }
        if hits:
            matched.setdefault(signal["category"], set()).update(hits)
    return [
        {"category": category, "matched_skills": sorted(values), "match_count": len(values)}
        for category, values in sorted(matched.items(), key=lambda item: (-len(item[1]), item[0].casefold()))[:max(1, min(int(limit), 20))]
    ]


def list_role_title_phrases(db_path: str | Path, category: str, user_id: int) -> dict[str, Any] | None:
    with connect_sqlite(db_path) as conn:
        category_row = conn.execute(
            "SELECT id,label FROM profile_taxonomy_items WHERE kind='role' AND enabled=1 AND (id=? OR normalized_label=?) LIMIT 1",
            (category, _normalize(category)),
        ).fetchone()
        if not category_row:
            return None
        category_id = category_row[0]
        mappings = conn.execute(
            "SELECT title FROM profile_role_title_mappings WHERE category_id=? ORDER BY normalized_title",
            (category_id,),
        ).fetchall()
        suggestions = conn.execute("""
            SELECT title,status,submitted_at
            FROM profile_role_title_suggestions
            WHERE user_id=? AND category_id=?
            ORDER BY normalized_title
        """, (int(user_id), category_id)).fetchall()
    return {
        "category": {"id": category_row[0], "label": category_row[1]},
        "titles": [row[0] for row in mappings],
        "your_suggestions": [
            {"title": row[0], "status": row[1], "submitted_at": row[2]}
            for row in suggestions
        ],
    }


def list_user_role_title_suggestions(db_path: str | Path, user_id: int) -> list[dict[str, str]]:
    """Return personal title aliases; review status never disables member matching."""
    with connect_sqlite(db_path) as conn:
        rows = conn.execute("""
            SELECT s.title,t.label,s.status
            FROM profile_role_title_suggestions s
            JOIN profile_taxonomy_items t ON t.id=s.category_id AND t.kind='role' AND t.enabled=1
            WHERE s.user_id=?
            ORDER BY length(s.normalized_title) DESC,s.normalized_title
        """, (int(user_id),)).fetchall()
    return [{"title": row[0], "category": row[1], "status": row[2]} for row in rows]


def submit_role_title_suggestion(
    db_path: str | Path, user_id: int, category_id: str, title: object,
) -> dict[str, Any]:
    clean = _clean_label(title)
    normalized = _normalize(clean)
    if not normalized:
        raise ValueError("Enter a job title phrase.")
    with DB_LOCK, connect_sqlite(db_path) as conn:
        category = conn.execute(
            "SELECT label FROM profile_taxonomy_items WHERE id=? AND kind='role' AND enabled=1",
            (category_id,),
        ).fetchone()
        if not category:
            raise ValueError("Choose an enabled job category.")
        global_mapping = conn.execute(
            "SELECT category_id FROM profile_role_title_mappings WHERE normalized_title=?",
            (normalized,),
        ).fetchone()
        if global_mapping and global_mapping[0] == category_id:
            return {"title": clean, "category": category[0], "status": "global", "already_global": True}

        pending_count = conn.execute(
            "SELECT COUNT(*) FROM profile_role_title_suggestions WHERE user_id=? AND status='pending'",
            (int(user_id),),
        ).fetchone()[0]
        existing = conn.execute("""
            SELECT id,status FROM profile_role_title_suggestions
            WHERE user_id=? AND category_id=? AND normalized_title=?
        """, (int(user_id), category_id, normalized)).fetchone()
        if existing and existing[1] == "pending":
            return {"id": existing[0], "title": clean, "category": category[0], "status": "pending", "duplicate": True}
        if pending_count >= 50 and (not existing or existing[1] != "pending"):
            raise ValueError("You have reached the limit of 50 pending title suggestions.")
        if existing:
            conn.execute("""
                UPDATE profile_role_title_suggestions
                SET title=?,status='pending',submitted_at=CURRENT_TIMESTAMP,reviewed_at=NULL,reviewed_by=NULL
                WHERE id=?
            """, (clean, existing[0]))
            suggestion_id = existing[0]
        else:
            suggestion_id = f"role-title-suggestion:{uuid.uuid4().hex}"
            conn.execute("""
                INSERT INTO profile_role_title_suggestions(id,user_id,category_id,title,normalized_title)
                VALUES(?,?,?,?,?)
            """, (suggestion_id, int(user_id), category_id, clean, normalized))
    return {"id": suggestion_id, "title": clean, "category": category[0], "status": "pending", "duplicate": False}


def list_role_title_suggestions(db_path: str | Path, limit: int = 100) -> list[dict[str, Any]]:
    bounded_limit = max(1, min(int(limit), 200))
    with connect_sqlite(db_path) as conn:
        rows = conn.execute("""
            SELECT s.id,s.title,t.id,t.label,u.email,s.submitted_at
            FROM profile_role_title_suggestions s
            JOIN profile_taxonomy_items t ON t.id=s.category_id AND t.kind='role'
            JOIN users u ON u.id=s.user_id
            WHERE s.status='pending'
            ORDER BY s.submitted_at,s.id LIMIT ?
        """, (bounded_limit,)).fetchall()
    return [{"id": row[0], "title": row[1], "category_id": row[2], "category": row[3],
             "email": row[4], "submitted_at": row[5]} for row in rows]


def review_role_title_suggestion(
    db_path: str | Path, suggestion_id: str, reviewer_id: int, *, approve: bool,
) -> dict[str, Any] | None:
    with DB_LOCK, connect_sqlite(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("""
            SELECT s.category_id,s.title,s.normalized_title,s.status,t.label,t.enabled
            FROM profile_role_title_suggestions s
            JOIN profile_taxonomy_items t ON t.id=s.category_id AND t.kind='role'
            WHERE s.id=?
        """, (suggestion_id,)).fetchone()
        if not row:
            return None
        if row[3] != "pending":
            raise ValueError("This title suggestion has already been reviewed.")
        if approve:
            if not row[5]:
                raise ValueError("Enable this category before approving its title phrase.")
            existing = conn.execute(
                "SELECT category_id FROM profile_role_title_mappings WHERE normalized_title=?",
                (row[2],),
            ).fetchone()
            if existing and existing[0] != row[0]:
                mapped = conn.execute(
                    "SELECT label FROM profile_taxonomy_items WHERE id=?", (existing[0],)
                ).fetchone()
                raise ValueError(f"That title phrase is already mapped to {mapped[0]}.")
            if not existing:
                conn.execute(
                    "INSERT INTO profile_role_title_mappings(id,category_id,title,normalized_title) VALUES(?,?,?,?)",
                    (f"role-title:{uuid.uuid4().hex}", row[0], row[1], row[2]),
                )
        status = "approved" if approve else "rejected"
        conn.execute("""
            UPDATE profile_role_title_suggestions
            SET status=?,reviewed_at=CURRENT_TIMESTAMP,reviewed_by=? WHERE id=?
        """, (status, int(reviewer_id), suggestion_id))
    return {"id": suggestion_id, "title": row[1], "category": row[4], "status": status}


def list_admin_items(db_path: str | Path, kind: str, q: str = "", parent_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    if kind not in {"role", "skill", "location"}:
        raise ValueError("kind must be role, skill, or location")
    query = _canonical_search_query(kind, str(q or "")[:160])
    with connect_sqlite(db_path) as conn:
        items = _options_query(conn, kind, query, parent_id, max(1, min(int(limit), 100)), True)
        if items:
            ids = [item["id"] for item in items]
            placeholders = ",".join("?" for _ in ids)
            rows = conn.execute(
                f"SELECT id, enabled, builtin FROM profile_taxonomy_items WHERE id IN ({placeholders})", ids
            ).fetchall()
            state = {row[0]: row for row in rows}
            for item in items:
                row = state[item["id"]]
                item["enabled"] = bool(row[1])
                item["builtin"] = bool(row[2])
        return items


def _check_parent(conn, kind: str, parent_id: str | None) -> tuple[str, str] | None:
    if parent_id is None:
        return None
    row = conn.execute("SELECT kind, level, path, enabled FROM profile_taxonomy_items WHERE id=?", (parent_id,)).fetchone()
    if not row or row[0] != "location" or not row[3]:
        raise ValueError("Choose an enabled location as the parent.")
    return str(row[1]), str(row[2])


def add_item(db_path: str | Path, kind: str, label: object, parent_id: str | None = None) -> dict[str, Any]:
    if kind not in {"role", "skill", "location"}:
        raise ValueError("kind must be role, skill, or location")
    clean = _canonical_label(kind, label)
    with DB_LOCK, connect_sqlite(db_path) as conn:
        item = _add_item(conn, kind, clean, parent_id)
    if kind == "location":
        invalidate_location_catalog_cache(db_path)
    return item


def _add_item(conn, kind: str, clean: str, parent_id: str | None) -> dict[str, Any]:
    level = kind
    path = clean
    if kind == "location":
        parent = _check_parent(conn, kind, parent_id)
        if parent is None:
            level = "country"
        elif parent[0] == "country":
            level = "state"
        elif parent[0] == "state":
            level = "city"
        else:
            raise ValueError("Locations must follow country → state → city.")
        if parent:
            path = f"{clean}, {parent[1]}"
    elif parent_id is not None:
        raise ValueError("Roles and skills are flat catalogs.")
    normalized = _normalize(clean)
    duplicate = conn.execute(
        "SELECT id FROM profile_taxonomy_items WHERE kind=? AND ifnull(parent_id,'')=ifnull(?,'') AND normalized_label=? LIMIT 1",
        (kind, parent_id, normalized),
    ).fetchone()
    if duplicate:
        raise ValueError("An item with that name already exists at this level.")
    item_id = f"custom:{uuid.uuid4().hex}"
    conn.execute("""
        INSERT INTO profile_taxonomy_items
          (id, kind, label, parent_id, level, normalized_label, path, enabled, builtin, origin)
        VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, 'custom')
    """, (item_id, kind, clean, parent_id, level, normalized, path))
    return {"id": item_id, "label": clean, "parent_id": parent_id, "level": level, "path": path, "enabled": True, "builtin": False}


def submit_request(db_path: str | Path, user_id: int, kind: str, label: object) -> dict[str, Any]:
    if kind not in {"role", "skill", "location"}:
        raise ValueError("kind must be role, skill, or location")
    clean = _canonical_label(kind, label)
    normalized = _normalize(clean)
    with DB_LOCK, connect_sqlite(db_path) as conn:
        available = conn.execute(
            "SELECT id FROM profile_taxonomy_items WHERE kind=? AND enabled=1 AND (normalized_label=? OR (kind='location' AND lower(path)=lower(?))) LIMIT 1",
            (kind, normalized, clean),
        ).fetchone()
        if available:
            raise ValueError("That value is already available. Select it from the suggestions.")
        pending = conn.execute(
            "SELECT id FROM profile_taxonomy_requests WHERE user_id=? AND kind=? AND normalized_label=? AND status='pending'",
            (int(user_id), kind, normalized),
        ).fetchone()
        if pending:
            return {"id": pending[0], "kind": kind, "label": clean, "status": "pending", "duplicate": True}
        count = conn.execute(
            "SELECT COUNT(*) FROM profile_taxonomy_requests WHERE user_id=? AND status='pending'",
            (int(user_id),),
        ).fetchone()[0]
        if count >= 20:
            raise ValueError("You have reached the limit of 20 pending catalog suggestions.")
        request_id = f"request:{uuid.uuid4().hex}"
        conn.execute(
            "INSERT INTO profile_taxonomy_requests(id,user_id,kind,label,normalized_label) VALUES(?,?,?,?,?)",
            (request_id, int(user_id), kind, clean, normalized),
        )
        return {"id": request_id, "kind": kind, "label": clean, "status": "pending", "duplicate": False}


def list_requests(db_path: str | Path, status: str = "pending", limit: int = 100) -> list[dict[str, Any]]:
    if status not in {"pending", "approved", "rejected", "all"}:
        raise ValueError("status must be pending, approved, rejected, or all")
    bounded_limit = max(1, min(int(limit), 200))
    where = "" if status == "all" else "WHERE r.status=?"
    params: tuple[Any, ...] = (bounded_limit,) if status == "all" else (status, bounded_limit)
    with connect_sqlite(db_path) as conn:
        rows = conn.execute(f"""
            SELECT r.id,r.user_id,u.email,r.kind,r.label,r.status,r.submitted_at,r.reviewed_at,r.catalog_item_id
            FROM profile_taxonomy_requests r JOIN users u ON u.id=r.user_id
            {where} ORDER BY r.submitted_at DESC,r.id LIMIT ?
        """, params).fetchall()
    return [{"id": row[0], "user_id": row[1], "email": row[2], "kind": row[3], "label": row[4],
             "status": row[5], "submitted_at": row[6], "reviewed_at": row[7], "catalog_item_id": row[8]}
            for row in rows]


def review_request(
    db_path: str | Path, request_id: str, reviewer_id: int, *, approve: bool, parent_id: str | None = None,
) -> dict[str, Any] | None:
    with DB_LOCK, connect_sqlite(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT kind,label,status FROM profile_taxonomy_requests WHERE id=?", (request_id,)
        ).fetchone()
        if not row:
            return None
        if row[2] != "pending":
            raise ValueError("This suggestion has already been reviewed.")
        item = None
        if approve:
            kind = str(row[0])
            label = _canonical_label(kind, row[1])
            duplicate = conn.execute(
                "SELECT id,enabled FROM profile_taxonomy_items WHERE kind=? AND ifnull(parent_id,'')=ifnull(?,'') AND normalized_label=? LIMIT 1",
                (kind, parent_id, _normalize(label)),
            ).fetchone()
            if duplicate:
                if not duplicate[1]:
                    if kind == "location":
                        _check_parent(conn, kind, parent_id)
                    conn.execute(
                        "UPDATE profile_taxonomy_items SET enabled=1,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                        (duplicate[0],),
                    )
                    if kind == "location":
                        _refresh_subtree_paths(conn, str(duplicate[0]))
                item_rows = conn.execute(
                    "SELECT id,label,parent_id,level,path,enabled,builtin FROM profile_taxonomy_items WHERE id=?",
                    (duplicate[0],),
                ).fetchone()
                item = {"id": item_rows[0], "label": item_rows[1], "parent_id": item_rows[2],
                        "level": item_rows[3], "path": item_rows[4], "enabled": bool(item_rows[5]),
                        "builtin": bool(item_rows[6])}
            else:
                item = _add_item(conn, kind, label, parent_id)
        status = "approved" if approve else "rejected"
        conn.execute("""
            UPDATE profile_taxonomy_requests SET status=?,catalog_item_id=?,reviewed_at=CURRENT_TIMESTAMP,reviewed_by=?
            WHERE id=?
        """, (status, item["id"] if item else None, int(reviewer_id), request_id))
        result = {"id": request_id, "status": status, "item": item}
    if approve and row[0] == "location":
        invalidate_location_catalog_cache(db_path)
    return result


def _refresh_subtree_paths(conn, item_id: str) -> None:
    rows = conn.execute("""
        WITH RECURSIVE subtree(id,parent_id,label,level,depth) AS (
          SELECT id,parent_id,label,level,0 FROM profile_taxonomy_items WHERE id=? AND kind='location'
          UNION ALL
          SELECT child.id,child.parent_id,child.label,child.level,subtree.depth+1
          FROM profile_taxonomy_items child JOIN subtree ON child.parent_id=subtree.id WHERE child.kind='location'
        ) SELECT id,parent_id,label,level,depth FROM subtree ORDER BY depth,id
    """, (item_id,)).fetchall()
    paths: dict[str, str] = {}
    updates: list[tuple[str, str]] = []
    for row in rows:
        node_id, parent, label, level, _depth = row
        if level == "country" or not parent:
            path = label
        else:
            parent_path = paths.get(parent)
            if parent_path is None:
                parent_row = conn.execute("SELECT path FROM profile_taxonomy_items WHERE id=?", (parent,)).fetchone()
                parent_path = str(parent_row[0]) if parent_row else ""
            path = f"{label}, {parent_path}" if parent_path else label
        paths[node_id] = path
        updates.append((path, node_id))
    conn.executemany("UPDATE profile_taxonomy_items SET path=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", updates)


def update_item(db_path: str | Path, item_id: str, *, label: object | None = None, enabled: bool | None = None) -> dict[str, Any] | None:
    with DB_LOCK, connect_sqlite(db_path) as conn:
        row = conn.execute("SELECT id,kind,label,parent_id,level,path,enabled,builtin FROM profile_taxonomy_items WHERE id=?", (item_id,)).fetchone()
        if not row:
            return None
        kind = str(row[1])
        next_label = _canonical_label(str(row[1]), label) if label is not None else str(row[2])
        if enabled is not None and not isinstance(enabled, bool):
            raise ValueError("enabled must be true or false")
        if enabled is True and row[1] == "location" and row[3]:
            parent = conn.execute("SELECT enabled FROM profile_taxonomy_items WHERE id=?", (row[3],)).fetchone()
            if not parent or not parent[0]:
                raise ValueError("Enable the parent location before enabling this item.")
        duplicate = conn.execute(
            "SELECT id FROM profile_taxonomy_items WHERE kind=? AND ifnull(parent_id,'')=ifnull(?,'') AND normalized_label=? AND id<>? LIMIT 1",
            (row[1], row[3], _normalize(next_label), item_id),
        ).fetchone()
        if duplicate:
            raise ValueError("An item with that name already exists at this level.")
        conn.execute(
            "UPDATE profile_taxonomy_items SET label=?,normalized_label=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (next_label, _normalize(next_label), item_id),
        )
        if row[1] == "location" and next_label != row[2]:
            _refresh_subtree_paths(conn, item_id)
        if enabled is not None:
            if not enabled:
                conn.execute("""
                    WITH RECURSIVE subtree(id) AS (
                      SELECT id FROM profile_taxonomy_items WHERE id=?
                      UNION ALL SELECT child.id FROM profile_taxonomy_items child JOIN subtree ON child.parent_id=subtree.id
                    ) UPDATE profile_taxonomy_items SET enabled=0,updated_at=CURRENT_TIMESTAMP WHERE id IN (SELECT id FROM subtree)
                """, (item_id,))
            else:
                conn.execute("UPDATE profile_taxonomy_items SET enabled=1,updated_at=CURRENT_TIMESTAMP WHERE id=?", (item_id,))
        current = conn.execute("SELECT id,label,parent_id,level,path,enabled,builtin FROM profile_taxonomy_items WHERE id=?", (item_id,)).fetchone()
        item = {"id": current[0], "label": current[1], "parent_id": current[2], "level": current[3], "path": current[4], "enabled": bool(current[5]), "builtin": bool(current[6])}
    if kind == "location":
        invalidate_location_catalog_cache(db_path)
    return item
