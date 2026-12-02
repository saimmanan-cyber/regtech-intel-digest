#!/usr/bin/env python3
"""Daily RegTech competitor intel -> 7 Slack channels (#sales, #product, #marketing, #hr, #dev, #compliance, #finance).
Runs on GitHub Actions (Python 3.13).

Required env vars:
  GEMINI_API_KEY
  SLACK_BOT_TOKEN

Optional env vars:
  GEMINI_MODEL           primary model   (default: gemini-3.8-flash)
  GEMINI_FALLBACK_MODEL  fallback model  (default: gemini-3.5-flash-lite)
  SLACK_CHANNEL_<NAME>   channel name or ID override, e.g. SLACK_CHANNEL_SALES
  ARXIV_CONTACT          e-mail added to the arXiv User-Agent (recommended)
"""

from __future__ import annotations

import calendar
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import feedparser
import requests
from dateutil import parser as dateparser
from google import genai
from google.genai import types

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

STATE_FILE = Path(__file__).with_name("state.json")
TZ = ZoneInfo("Asia/Karachi")

GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")
GEMINI_FALLBACK_MODEL = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-3.5-flash-lite")
GEMINI_MAX_OUTPUT = 32768

MAX_ITEMS = 600
MAX_SEEN = 2000
NEWS_WINDOW_H = 24
ARXIV_WINDOW_H = 72
MAX_PER_CHANNEL = 10
MAX_BLOCKS = 45
MAX_SECTION_CHARS = 2900
GN_SNIPPET_CHARS = 300
DIRECT_SNIPPET_CHARS = 700

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36"
)
BROWSER_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5",
    "Accept-Language": "en-US,en;q=0.9",
}
ARXIV_HEADERS = {
    "User-Agent": "regtech-intel-digest/1.0 (GitHub Actions; mailto:"
    + os.environ.get("ARXIV_CONTACT", "noreply@example.com")
    + ")"
}

GN_BASE = "https://news.google.com/rss/search?hl=en-US&gl=US&ceid=US:en&q="

GN_QUERIES = [
    '("anti-money laundering" OR AML OR "sanctions screening" OR "adverse media" OR PEP screening) when:1d',
    '("transaction monitoring" OR "payment fraud" OR "APP fraud" OR "money mule" OR "fraud detection") when:1d',
    '(KYB OR "beneficial ownership" OR UBO OR "business verification" OR "company registry") when:1d',
    '(deepfake OR "liveness detection" OR biometrics OR eKYC OR "identity verification") when:1d',
    '(FATF OR FinCEN OR FCA OR MAS OR AUSTRAC OR FINTRAC OR "central bank") (AML OR KYC OR fine OR penalty) when:1d',
    '(Sumsub OR Shufti OR Onfido OR Jumio OR ComplyAdvantage OR "Napier AI" OR Veriff OR Persona OR AiPrise OR Alloy OR Sardine OR Hawk AI) when:1d',
    '(Feedzai OR Featurespace OR "Unit21" OR "Flagright" OR "SEON" OR "Moody\'s KYC" OR "LexisNexis Risk" OR "Dow Jones Risk" OR "Refinitiv World-Check" OR iProov OR "Incode" OR "Au10tix") when:1d',
    '(RegTech OR "compliance startup" OR "fraud prevention startup" OR "identity startup") (raises OR funding OR "Series A" OR "Series B" OR seed OR acquires OR acquisition) when:1d',
    '("crypto AML" OR "travel rule" OR VASP OR stablecoin) (compliance OR AML OR sanctions) when:1d',
    '("State Bank of Pakistan" OR SBP OR SECP OR CBUAE OR SAMA OR "Central Bank of Bahrain" OR VARA OR DFSA OR ADGM) (AML OR KYC OR fraud OR fintech) when:1d',
    '("EU AMLA" OR AMLR OR "AI Act" OR eIDAS OR "EUDI wallet" OR "Payment Services Regulation" OR "Online Safety Act") when:1d',
    '("synthetic identity" OR "injection attack" OR "account takeover" OR "authorised push payment" OR "scam") (bank OR fintech) (AI OR deepfake) when:1d',
    '(launches OR unveils OR introduces OR "rolls out" OR debuts) (AML OR KYC OR KYB OR "transaction monitoring" OR "fraud detection" OR "identity verification" OR "deepfake detection" OR "sanctions screening") when:1d',
    '("AI agent" OR "agentic AI" OR copilot) (compliance OR AML OR KYC OR "financial crime" OR fraud OR investigations) when:1d',
    '(founder OR CEO OR CTO OR "chief product officer" OR "head of financial crime" OR researcher) (AML OR RegTech OR "financial crime" OR KYC OR deepfake) (builds OR launches OR "new feature" OR interview OR patent) when:1d',
    '(patent OR "patent granted" OR "new technique") (fraud OR AML OR biometric OR liveness OR KYC OR "identity verification") when:1d',
    '(partners OR partnership OR integrates OR integration OR marketplace) (KYC OR AML OR KYB OR "fraud prevention" OR "identity verification") when:1d',
    '(startup OR stealth OR accelerator OR "Y Combinator" OR "demo day") (RegTech OR "financial crime" OR KYC OR fraud OR identity) when:1d',
    # ---- hr ----
    '(hires OR appoints OR appointed OR "joins as" OR "names new" OR "chief") (RegTech OR "financial crime" OR "identity verification" OR "fraud prevention" OR AML OR KYC) when:1d',
    '(layoffs OR "job cuts" OR hiring OR "talent war" OR "skills shortage" OR salaries) (compliance OR RegTech OR fintech OR "financial crime" OR "fraud analyst") when:1d',
    # ---- dev ----
    '("open source" OR open-source OR SDK OR API OR GitHub) (KYC OR AML OR "fraud detection" OR liveness OR deepfake OR "identity verification") when:1d',
    '(vulnerability OR CVE OR breach OR "data breach" OR exploit) (KYC OR "identity verification" OR biometrics OR payments OR fintech) when:1d',
    '("ISO 30107" OR FIDO OR NIST OR C2PA OR "verifiable credentials" OR "digital identity" OR "mobile driving licence") (standard OR guidance OR update OR certification) when:1d',
    # ---- compliance ----
    '(OFAC OR "sanctions designations" OR "sanctions package" OR "export controls" OR "SDN list") (new OR adds OR announces OR imposes) when:1d',
    '(GDPR OR "data protection" OR "SOC 2" OR "ISO 27001" OR "data residency" OR "biometric data" OR BIPA) (fine OR ruling OR guidance OR enforcement OR law) when:1d',
    '("enforcement action" OR "consent order" OR "civil penalty" OR fined OR settlement) (bank OR fintech OR exchange OR "payment firm") (AML OR "money laundering" OR sanctions OR KYC) when:1d',
    # ---- finance ----
    '(raises OR raised OR "funding round" OR valuation OR unicorn) (fraud OR "identity verification" OR RegTech OR "financial crime" OR KYC OR AML) when:1d',
    '(acquires OR acquisition OR merger OR "to acquire" OR "takes stake") ("identity verification" OR "fraud prevention" OR "compliance software" OR RegTech OR "AML software") when:1d',
    '(earnings OR revenue OR "quarterly results" OR ARR OR IPO) (Jumio OR Onfido OR Sumsub OR Experian OR LexisNexis OR Mastercard OR Visa OR "Nice Actimize" OR Fiserv OR "Thomson Reuters" OR "Moody\'s") (fraud OR identity OR compliance OR "financial crime") when:1d',
    '("market size" OR "market report" OR forecast OR CAGR) (RegTech OR "identity verification" OR "fraud detection" OR AML) when:1d',
    # ---- regional + marketing stats ----
    '(Pakistan OR India OR Nigeria OR Saudi OR UAE OR Singapore OR Indonesia) (fintech OR "digital bank" OR e-KYC OR "central bank") (AML OR KYC OR fraud OR regulation) when:1d',
    '(whitepaper OR report OR survey OR "research finds") (fraud OR AML OR "identity verification" OR deepfake) (percent OR billion OR million) when:1d',
]

# (name, url, needs_keyword_filter)
DIRECT_FEEDS = [
    ("Finextra", "https://www.finextra.com/rss/headlines.aspx", False),
    ("Biometric Update", "https://www.biometricupdate.com/feed", False),
    ("FinTech Futures", "https://www.fintechfutures.com/feed/", False),
    ("RegTech Analyst", "https://www.regtechanalyst.com/feed/", False),
    ("FinTech Global", "https://fintech.global/feed/", False),
    ("TechCrunch Fintech", "https://techcrunch.com/category/fintech/feed/", False),
    ("Hacker News", "https://hnrss.org/newest?q=KYC", False),
    ("Hacker News", "https://hnrss.org/newest?q=fraud+detection", False),
    ("Hacker News", "https://hnrss.org/newest?q=deepfake", False),
    ("The Fintech Times", "https://thefintechtimes.com/feed/", True),
    ("PYMNTS", "https://www.pymnts.com/feed/", True),
    ("Crunchbase News", "https://news.crunchbase.com/feed/", True),
    ("FinSMEs", "https://www.finsmes.com/feed", True),
    ("Sifted", "https://sifted.eu/feed", True),
    ("Banking Dive", "https://www.bankingdive.com/feeds/news/", True),
    ("Payments Dive", "https://www.paymentsdive.com/feeds/news/", True),
    ("HR Dive", "https://www.hrdive.com/feeds/news/", True),
    ("SEC", "https://www.sec.gov/news/pressreleases.rss", True),
    ("FCA", "https://www.fca.org.uk/news/rss.xml", True),
    ("Federal Reserve", "https://www.federalreserve.gov/feeds/press_all.xml", True),
    ("US DOJ", "https://www.justice.gov/feeds/opa/justice-news.xml", True),
    ("CISA", "https://www.cisa.gov/news.xml", True),
    ("The Hacker News", "https://feeds.feedburner.com/TheHackersNews", True),
    ("Help Net Security", "https://www.helpnetsecurity.com/feed/", True),
    ("BleepingComputer", "https://www.bleepingcomputer.com/feed/", True),
    ("GitHub Blog", "https://github.blog/feed/", True),
    ("Dawn Business", "https://www.dawn.com/feeds/business", True),
]

NO_SITE_FALLBACK_HOSTS = {"hnrss.org", "export.arxiv.org", "rss.arxiv.org", "feeds.feedburner.com"}

KEYWORDS = re.compile(
    r"\b(aml|anti-money|money laundering|laundering|sanction\w*|kyc|kyb|know your|fraud\w*|scam\w*|"
    r"identity|biometric\w*|deepfake\w*|liveness|compliance|regtech|financial crime|beneficial owner\w*|"
    r"terror\w* financ\w*|ofac|fincen|fatf|bribery|corruption|breach\w*|vulnerabilit\w*|ransomware|"
    r"phishing|authenticat\w*|fintech|crypto\w*|stablecoin\w*|hiring|layoffs?|talent|raises?|funding|"
    r"acquir\w*|acquisition|open[- ]source|payments?|bank\w*)\b",
    re.I,
)

WATCHLIST = re.compile(
    r"\b(sumsub|shufti|onfido|jumio|complyadvantage|napier ai|veriff|persona|aiprise|alloy|sardine|"
    r"hawk ai|feedzai|featurespace|unit21|flagright|seon|moody'?s|lexisnexis|dow jones|refinitiv|"
    r"world-check|iproov|incode|au10tix|nice actimize|experian|fatf|fincen|ofac|fca|mas|austrac|"
    r"fintrac|state bank of pakistan|secp|cbuae|sama|vara|dfsa|adgm|amla)\b",
    re.I,
)

ARXIV_BASE = (
    "https://export.arxiv.org/api/query?sortBy=submittedDate&sortOrder=descending"
    "&max_results=15&search_query="
)
ARXIV_QUERIES = [
    'all:"money laundering" OR all:"anti-money laundering" OR all:"transaction monitoring"',
    'all:"deepfake detection" OR all:"face anti-spoofing" OR all:"liveness detection" OR all:"presentation attack"',
    'all:"fraud detection" AND (cat:cs.LG OR cat:cs.CR OR cat:q-fin.RM)',
    'all:"identity verification" OR all:"know your customer" OR all:"synthetic identity"',
    'all:"large language model" AND (all:compliance OR all:"financial crime" OR all:"anti-money laundering")',
    'all:"graph neural network" AND (all:fraud OR all:"money laundering")',
]
ARXIV_RSS_FALLBACK = "https://rss.arxiv.org/atom/cs.CR+cs.LG+cs.CV+cs.CL+q-fin.RM+q-fin.GN"
ARXIV_KEYWORDS = re.compile(
    r"\b(money laundering|aml|fraud\w*|deepfake\w*|liveness|anti-spoofing|presentation attack\w*|"
    r"know your customer|kyc|synthetic identit\w*|transaction monitoring|financial crime|sanction\w*|"
    r"identity verification|face forgery|biometric\w*)\b",
    re.I,
)

PRODUCTS = ["AML Watcher", "Transaction Watcher", "The KYB", "Facia"]

CHANNELS: dict[str, dict[str, Any]] = {
    "sales": {
        "title": "💼 Sales Intel",
        "types": {
            "prospect": "🎯 Prospect",
            "battlecard": "⚔️ Battlecard",
            "regulatory_urgency": "⏰ Regulatory urgency",
        },
        "guide": "prospect = a company that just raised money, expanded, was fined, breached or launched something and needs our products; battlecard = a competitor move we must counter in deals; regulatory_urgency = a rule, deadline or enforcement action that creates buying urgency.",
        "fields": [
            ("key_fact", "📌", "Key fact", "who did what, with exact numbers, funding/fine amounts, deadlines, jurisdictions (max 40 words)"),
            ("why_now", "⚡", "Why now", "why this is a buying trigger and which of our products it maps to (max 25 words)"),
            ("talk_track", "🎯", "Talk track", "exact pitch angle or battlecard counter for a sales rep (max 30 words)"),
        ],
    },
    "product": {
        "title": "🛠️ Product & Tech Intel",
        "types": {
            "competitor_feature": "🆚 Competitor feature",
            "new_tech": "🧪 New tech",
            "regulatory_spec": "⚖️ Regulatory spec",
            "research": "🔬 Research",
        },
        "guide": "competitor_feature = a rival or new entrant shipped something; new_tech = new technique, model or capability; regulatory_spec = a rule that forces a product requirement; research = papers (arXiv) and technical studies.",
        "fields": [
            ("whats_new", "✨", "What's new", "exact capability, API, rule or paper finding, with numbers/benchmarks (max 40 words)"),
            ("why_it_matters", "🧭", "Why it matters", "impact on our 4 products or on customers (max 25 words)"),
            ("build_spec", "🛠️", "Build", "concrete feature, rule or integration to build, naming the product (max 30 words)"),
        ],
    },
    "marketing": {
        "title": "📣 Marketing & Positioning Intel",
        "types": {
            "positioning": "🧭 Positioning",
            "campaign_hook": "🪝 Campaign hook",
            "trend": "📈 Trend",
            "competitor_messaging": "🗣️ Competitor messaging",
        },
        "guide": "positioning = a gap or claim we can own; campaign_hook = a news event or stat to ride; trend = a rising theme buyers talk about; competitor_messaging = how a rival is pitching.",
        "fields": [
            ("the_angle", "📣", "Angle", "why buyers care right now, with the concrete event or stat (max 40 words)"),
            ("proof_point", "📊", "Proof point", "a stat, date, fine or quote-able fact usable in copy (max 25 words)"),
            ("content_idea", "✍️", "Content idea", "specific LinkedIn post, blog, comparison page or webinar hook (max 30 words)"),
        ],
    },
    "hr": {
        "title": "🧑‍💼 HR & Talent Intel",
        "types": {
            "talent_move": "🔀 Talent move",
            "hiring_signal": "📈 Hiring signal",
            "skills_trend": "🧠 Skills trend",
            "workforce_policy": "📜 Workforce policy",
        },
        "guide": "talent_move = named executive/leader hires, departures, layoffs at rivals or the sector; hiring_signal = rivals or sector hiring/expanding teams or locations; skills_trend = in-demand skills, certifications, pay trends in compliance/fraud/identity; workforce_policy = labour or remote-work rules relevant to us. Name people only when the source names them.",
        "fields": [
            ("key_fact", "📌", "Key fact", "who, role, company, numbers (headcount, salary, location, date) (max 40 words)"),
            ("talent_implication", "🧩", "Implication", "what it means for our hiring, retention or competition for talent (max 25 words)"),
            ("hr_action", "✅", "HR action", "concrete recruiting, retention, upskilling or employer-brand step (max 30 words)"),
        ],
    },
    "dev": {
        "title": "💻 Dev & Engineering Intel",
        "types": {
            "open_source": "📦 Open source",
            "api_sdk": "🔌 API / SDK",
            "security_threat": "🛡️ Security threat",
            "research_paper": "🔬 Research",
            "standard": "📐 Standard",
        },
        "guide": "open_source = repos, libraries, models; api_sdk = new or changed APIs/SDKs/platform capabilities; security_threat = vulnerabilities, attack techniques (deepfake injection, bypass of liveness/KYC), breaches; research_paper = ML/engineering papers; standard = ISO/NIST/FIDO/W3C/C2PA and similar.",
        "fields": [
            ("whats_new", "✨", "What's new", "the technical change, with versions, benchmarks, CVE ids or numbers (max 40 words)"),
            ("tech_detail", "⚙️", "Tech detail", "stack, algorithm, endpoint, attack vector or architecture detail (max 25 words)"),
            ("dev_action", "🧑‍💻", "Dev action", "concrete engineering task: evaluate, patch, integrate, benchmark or prototype (max 30 words)"),
        ],
    },
    "compliance": {
        "title": "⚖️ Compliance & Regulatory Intel",
        "types": {
            "new_rule": "📜 New rule",
            "enforcement": "🔨 Enforcement",
            "deadline": "⏳ Deadline",
            "guidance": "🧾 Guidance",
        },
        "guide": "new_rule = laws/regulations adopted or proposed; enforcement = fines, consent orders, sanctions designations, prosecutions; deadline = dated obligations; guidance = regulator statements, FAQs, typologies. Cover both what our customers must do and what binds us as a vendor (data protection, AI, security certifications).",
        "fields": [
            ("key_fact", "📌", "Key fact", "regulator, rule or fine, exact amounts, dates and jurisdiction (max 40 words)"),
            ("who_is_affected", "🎯", "Who is affected", "which firms or sectors, and which of our products they relate to (max 25 words)"),
            ("required_action", "✅", "Required action", "what customers or we must do, and by when (max 30 words)"),
        ],
    },
    "finance": {
        "title": "💰 Finance & Market Intel",
        "types": {
            "funding": "💵 Funding",
            "m_and_a": "🤝 M&A",
            "valuation_pricing": "🏷️ Valuation / pricing",
            "market_size": "📊 Market size",
            "earnings": "📈 Earnings",
        },
        "guide": "funding = rounds; m_and_a = acquisitions, mergers, stakes; valuation_pricing = valuations, pricing moves, contract values; market_size = market reports and forecasts; earnings = public company results and guidance.",
        "fields": [
            ("key_fact", "📌", "Key fact", "amount, valuation, investors, acquirer/target, revenue or growth figures, date (max 40 words)"),
            ("why_it_matters", "🧭", "Why it matters", "competitive, pricing or market implication for us (max 25 words)"),
            ("finance_action", "✅", "Finance action", "concrete step: pricing review, partner/target shortlist, investor intel, budget note (max 30 words)"),
        ],
    },
}

for _key, _cfg in CHANNELS.items():
    _cfg["env"] = f"SLACK_CHANNEL_{_key.upper()}"
    _cfg["default"] = _key


# ---------------------------------------------------------------------------
# State & Text Helpers
# ---------------------------------------------------------------------------


def load_state() -> list[str]:
    """Load previously seen item keys from state.json, tolerating legacy shapes."""
    if not STATE_FILE.exists():
        return []
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [str(x) for x in data]
        if isinstance(data, dict):
            for k in ("seen", "seen_ids", "seen_urls", "urls"):
                if isinstance(data.get(k), list):
                    return [str(x) for x in data[k]]
    except Exception as exc:
        print(f"[warn] Failed to parse {STATE_FILE}: {exc}", file=sys.stderr)
    return []


def save_state(seen: list[str]) -> None:
    """Persist deduplicated seen list capped at MAX_SEEN."""
    deduped: list[str] = []
    seen_set: set[str] = set()
    for item in seen:
        if item not in seen_set:
            seen_set.add(item)
            deduped.append(item)
    trimmed = deduped[-MAX_SEEN:]
    payload = {
        "updated_at": datetime.now(TZ).isoformat(),
        "count": len(trimmed),
        "seen": trimmed,
    }
    STATE_FILE.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def clean_text(raw: str, max_chars: int) -> str:
    """Strip HTML tags, unescape entities, collapse whitespace, and truncate cleanly."""
    if not raw:
        return ""
    text = html.unescape(raw)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars].rsplit(" ", 1)[0]
    return (cut or text[:max_chars]).rstrip(".,;:") + "..."


def canonical_url(url: str) -> str:
    """Normalize URL for deduplication (strip tracking params & fragments)."""
    if not url:
        return ""
    try:
        parsed = urllib.parse.urlsplit(url.strip())
        query_pairs = [
            (k, v)
            for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
            if not k.lower().startswith(("utm_", "fbclid", "gclid", "mc_", "ref", "oc"))
        ]
        cleaned = urllib.parse.urlunsplit(
            (
                parsed.scheme.lower(),
                parsed.netloc.lower(),
                parsed.path.rstrip("/"),
                urllib.parse.urlencode(query_pairs),
                "",
            )
        )
        return cleaned or url.strip()
    except Exception:
        return url.strip()


def title_fingerprint(title: str) -> str:
    """Create normalized title hash to suppress cross-syndicated duplicates."""
    norm = re.sub(r"\s+-\s+[^-]+$", "", title.strip())  # strip trailing " - Publisher"
    norm = re.sub(r"[^a-z0-9]+", " ", norm.lower()).strip()
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]


def parse_entry_dt(entry: Any) -> datetime | None:
    """Extract timezone-aware UTC datetime from a feedparser entry."""
    for attr in ("published_parsed", "updated_parsed"):
        st = getattr(entry, attr, None)
        if st:
            try:
                ts = calendar.timegm(st)
                return datetime.fromtimestamp(ts, tz=timezone.utc)
            except Exception:
                pass
    for attr in ("published", "updated"):
        val = getattr(entry, attr, None)
        if val:
            try:
                dt = dateparser.parse(val)
                if dt:
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    return dt.astimezone(timezone.utc)
            except Exception:
                pass
    return None


# ---------------------------------------------------------------------------
# Feed Fetching & Recovery
# ---------------------------------------------------------------------------


def parse_feed_entries(
    feed_bytes: bytes,
    source_name: str,
    origin_kind: str,
    window_hours: int,
    snippet_chars: int,
    needs_kw_filter: bool = False,
    kw_regex: re.Pattern[str] = KEYWORDS,
) -> list[dict[str, Any]]:
    parsed = feedparser.parse(feed_bytes)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=window_hours)
    results: list[dict[str, Any]] = []

    for entry in getattr(parsed, "entries", []):
        title = clean_text(getattr(entry, "title", ""), 260)
        link = (getattr(entry, "link", "") or "").strip()
        if not title or not link:
            continue

        dt = parse_entry_dt(entry)
        if dt is not None and dt < cutoff:
            continue

        raw_summary = ""
        if getattr(entry, "summary", None):
            raw_summary = entry.summary
        elif getattr(entry, "content", None):
            raw_summary = entry.content[0].get("value", "")

        summary = clean_text(raw_summary, snippet_chars)
        # Drop Google News snippets that merely repeat the title verbatim
        if origin_kind == "gn" and summary.lower().startswith(title.lower()[:50]):
            summary = ""

        haystack = f"{title} {summary}"
        if needs_kw_filter and not kw_regex.search(haystack):
            continue

        actual_source = source_name
        src_obj = getattr(entry, "source", None)
        if origin_kind == "gn" and isinstance(src_obj, dict) and src_obj.get("title"):
            actual_source = clean_text(src_obj["title"], 60)

        results.append(
            {
                "title": title,
                "url": link,
                "source": actual_source,
                "summary": summary,
                "published": dt.isoformat() if dt else "",
                "kind": origin_kind,
                "watchlist_hit": bool(WATCHLIST.search(haystack)),
            }
        )
    return results


def fetch_direct_feed(
    name: str, url: str, needs_kw: bool
) -> tuple[list[dict[str, Any]], tuple[str, str] | None]:
    """Fetch one direct RSS/Atom feed; return (items, blocked_host_info_for_gn_recovery)."""
    host = urllib.parse.urlsplit(url).netloc.lower()
    bare_host = host[4:] if host.startswith("www.") else host
    try:
        resp = requests.get(url, headers=BROWSER_HEADERS, timeout=18)
        if resp.status_code in (401, 403, 406, 429) or resp.status_code >= 500:
            print(f"[feed-blocked] {name} ({host}) -> HTTP {resp.status_code}", file=sys.stderr)
            if bare_host not in NO_SITE_FALLBACK_HOSTS:
                return [], (name, bare_host)
            return [], None
        resp.raise_for_status()
        items = parse_feed_entries(
            resp.content,
            source_name=name,
            origin_kind="direct",
            window_hours=NEWS_WINDOW_H,
            snippet_chars=DIRECT_SNIPPET_CHARS,
            needs_kw_filter=needs_kw,
        )
        return items, None
    except Exception as exc:
        print(f"[feed-err] {name} ({host}) -> {type(exc).__name__}: {exc}", file=sys.stderr)
        if bare_host not in NO_SITE_FALLBACK_HOSTS:
            return [], (name, bare_host)
        return [], None


def fetch_gn_query(query: str, label: str = "Google News") -> list[dict[str, Any]]:
    url = GN_BASE + urllib.parse.quote(query)
    try:
        resp = requests.get(url, headers=BROWSER_HEADERS, timeout=18)
        resp.raise_for_status()
        return parse_feed_entries(
            resp.content,
            source_name=label,
            origin_kind="gn",
            window_hours=NEWS_WINDOW_H,
            snippet_chars=GN_SNIPPET_CHARS,
            needs_kw_filter=False,
        )
    except Exception as exc:
        print(f"[gn-err] {query[:60]} -> {type(exc).__name__}: {exc}", file=sys.stderr)
        return []


def fetch_arxiv() -> list[dict[str, Any]]:
    """Query arXiv API across 6 domain queries, falling back to category Atom RSS if blocked."""
    items: list[dict[str, Any]] = []
    api_ok = False

    for q in ARXIV_QUERIES:
        url = ARXIV_BASE + urllib.parse.quote(q)
        try:
            resp = requests.get(url, headers=ARXIV_HEADERS, timeout=22)
            if resp.status_code == 200 and b"<entry>" in resp.content:
                api_ok = True
                items.extend(
                    parse_feed_entries(
                        resp.content,
                        source_name="arXiv",
                        origin_kind="arxiv",
                        window_hours=ARXIV_WINDOW_H,
                        snippet_chars=DIRECT_SNIPPET_CHARS,
                        needs_kw_filter=False,
                    )
                )
            else:
                print(f"[arxiv-api] status={resp.status_code} for query={q[:45]}", file=sys.stderr)
        except Exception as exc:
            print(f"[arxiv-err] {type(exc).__name__}: {exc}", file=sys.stderr)
        time.sleep(0.4)  # polite pacing for arXiv API

    if not api_ok or not items:
        print("[arxiv-fallback] Switching to rss.arxiv.org category Atom feed", file=sys.stderr)
        try:
            resp = requests.get(ARXIV_RSS_FALLBACK, headers=BROWSER_HEADERS, timeout=25)
            resp.raise_for_status()
            items.extend(
                parse_feed_entries(
                    resp.content,
                    source_name="arXiv",
                    origin_kind="arxiv",
                    window_hours=ARXIV_WINDOW_H,
                    snippet_chars=DIRECT_SNIPPET_CHARS,
                    needs_kw_filter=True,
                    kw_regex=ARXIV_KEYWORDS,
                )
            )
        except Exception as exc:
            print(f"[arxiv-fallback-err] {type(exc).__name__}: {exc}", file=sys.stderr)

    return items


def gather_all_items(seen_set: set[str]) -> tuple[list[dict[str, Any]], list[str]]:
    """Collect, recover blocked feeds, deduplicate, and prioritize up to MAX_ITEMS."""
    raw_items: list[dict[str, Any]] = []
    blocked_hosts: dict[str, str] = {}  # bare_host -> feed_name

    with ThreadPoolExecutor(max_workers=12) as pool:
        direct_futs = [pool.submit(fetch_direct_feed, n, u, kw) for n, u, kw in DIRECT_FEEDS]
        gn_futs = [pool.submit(fetch_gn_query, q) for q in GN_QUERIES]
        arxiv_fut = pool.submit(fetch_arxiv)

        for fut in as_completed(direct_futs):
            items, blocked = fut.result()
            raw_items.extend(items)
            if blocked:
                b_name, b_host = blocked
                blocked_hosts[b_host] = b_name

        for fut in as_completed(gn_futs):
            raw_items.extend(fut.result())

        raw_items.extend(arxiv_fut.result())

    # Recover blocked direct feeds via Google News site:<host> when:1d
    if blocked_hosts:
        print(f"[recovery] Running GN site: recovery for {len(blocked_hosts)} blocked hosts")
        with ThreadPoolExecutor(max_workers=8) as pool:
            rec_futs = [
                pool.submit(fetch_gn_query, f"site:{host} when:1d", name)
                for host, name in blocked_hosts.items()
            ]
            for fut in as_completed(rec_futs):
                for item in fut.result():
                    if KEYWORDS.search(f"{item['title']} {item['summary']}"):
                        raw_items.append(item)

    # Deduplicate against state.json and within current run
    unique_items: list[dict[str, Any]] = []
    newly_seen_keys: list[str] = []
    run_seen: set[str] = set()

    for item in raw_items:
        c_url = canonical_url(item["url"])
        t_fp = f"title:{title_fingerprint(item['title'])}"
        if c_url in seen_set or t_fp in seen_set or c_url in run_seen or t_fp in run_seen:
            continue
        run_seen.add(c_url)
        run_seen.add(t_fp)
        newly_seen_keys.extend([c_url, t_fp])
        unique_items.append(item)

    # Prioritize: 1) Watchlist hits, 2) Direct feeds & arXiv (fuller snippets), 3) Google News
    def priority_key(it: dict[str, Any]) -> tuple[int, int, str]:
        wl = 0 if it["watchlist_hit"] else 1
        kind_rank = {"direct": 0, "arxiv": 1, "gn": 2}.get(it["kind"], 3)
        return (wl, kind_rank, it["published"])

    unique_items.sort(key=priority_key)
    selected = unique_items[:MAX_ITEMS]
    print(
        f"[collect] raw={len(raw_items)} unique_new={len(unique_items)} "
        f"selected={len(selected)} (watchlist={sum(1 for x in selected if x['watchlist_hit'])})"
    )
    return selected, newly_seen_keys


# ---------------------------------------------------------------------------
# Gemini Synthesis & Truncated JSON Repair
# ---------------------------------------------------------------------------


def build_prompt(items: list[dict[str, Any]]) -> str:
    today_str = datetime.now(TZ).strftime("%A, %B %d, %Y")
    channel_specs: list[str] = []

    for ch_key, cfg in CHANNELS.items():
        type_list = ", ".join(f'"{k}"' for k in cfg["types"])
        field_lines = "\n".join(
            f'      "{fkey}": "<{fdesc}>"' for fkey, _, _, fdesc in cfg["fields"]
        )
        channel_specs.append(
            f'  "{ch_key}": [\n'
            f"    // Role: {cfg['guide']}\n"
            f"    // Allowed type values: {type_list}\n"
            f"    {{\n"
            f'      "type": "<one of allowed types>",\n'
            f'      "title": "<crisp, factual headline, max 14 words>",\n'
            f'      "url": "<exact URL from input items>",\n'
            f'      "source": "<source name>",\n'
            f"{field_lines}\n"
            f"    }}\n"
            f"  ]"
        )

    compact_feed = [
        {
            "i": idx,
            "src": it["source"],
            "title": it["title"],
            "url": it["url"],
            "summary": it["summary"],
        }
        for idx, it in enumerate(items)
    ]

    return f"""You are a senior RegTech & Financial Crime Market Intelligence Analyst preparing the daily morning briefing for {today_str} (Asia/Karachi).

Our company builds 4 B2B RegTech products:
- **AML Watcher**: Sanctions, PEP, and adverse media screening.
- **Transaction Watcher**: Real-time transaction monitoring and payment/APP fraud detection.
- **The KYB**: Global business verification and UBO (Ultimate Beneficial Owner) discovery.
- **Facia**: Biometric liveness detection and deepfake / presentation-attack prevention.

TASK:
Analyze the {len(compact_feed)} news/research items below and populate up to {MAX_PER_CHANNEL} high-signal items per Slack channel (aim for 6 to 10 items per channel when supported by the feed; do NOT pad with irrelevant consumer/unrelated news).

STRICT RULES:
1. **Zero Hallucination:** Every company name, person name, number, fine, funding amount, CVE, regulation, and URL MUST come directly from the provided input items. Never invent statistics, dates, or URLs.
2. **Qualitative News Allowed:** Do NOT drop strong strategic, product, regulatory, or competitor stories solely because they lack dollar figures—state the concrete facts present in the source.
3. **Zero-Click Density:** Write punchy, information-dense bullets respecting each field's max word budget. Name which of our 4 products (`AML Watcher`, `Transaction Watcher`, `The KYB`, `Facia`) applies whenever relevant.
4. **Deduplicate Across Channels:** Avoid repeating the exact same article across more than 2 channels unless the angle is genuinely distinct (e.g., an enforcement fine in `#compliance` vs. a prospect trigger in `#sales`).
5. **Output Format:** Return ONLY valid JSON matching the exact schema below—no markdown fences, no commentary.

OUTPUT JSON SCHEMA:
{{
{",\n".join(channel_specs)}
}}

INPUT FEED ITEMS (JSON):
{json.dumps(compact_feed, ensure_ascii=False)}
"""


def repair_truncated_json(raw: str) -> dict[str, list[dict[str, Any]]]:
    """Parse Gemini JSON output, salvaging complete channel items if truncated mid-stream."""
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)

    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    # Salvage channel-by-channel using regex + balanced brace extraction
    salvaged: dict[str, list[dict[str, Any]]] = {k: [] for k in CHANNELS}
    for ch_key in CHANNELS:
        m = re.search(rf'"{re.escape(ch_key)}"\s*:\s*\[', text)
        if not m:
            continue
        pos = m.end()
        depth = 0
        obj_start: int | None = None
        in_str = False
        escape = False

        while pos < len(text):
            ch = text[pos]
            if in_str:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    if depth == 0:
                        obj_start = pos
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0 and obj_start is not None:
                        snippet = text[obj_start : pos + 1]
                        try:
                            obj = json.loads(snippet)
                            if isinstance(obj, dict) and obj.get("title") and obj.get("url"):
                                salvaged[ch_key].append(obj)
                        except json.JSONDecodeError:
                            pass
                        obj_start = None
                elif ch == "]" and depth == 0:
                    break
            pos += 1

    total_salvaged = sum(len(v) for v in salvaged.values())
    if total_salvaged > 0:
        print(f"[json-repair] Salvaged {total_salvaged} complete items from truncated JSON", file=sys.stderr)
        return salvaged

    raise ValueError("Unable to parse or salvage JSON from Gemini response")


def call_gemini(prompt: str) -> dict[str, list[dict[str, Any]]]:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Missing GEMINI_API_KEY environment variable")

    client = genai.Client(api_key=api_key)
    config = types.GenerateContentConfig(
        temperature=0.2,
        max_output_tokens=GEMINI_MAX_OUTPUT,
        response_mime_type="application/json",
    )

    attempts: list[tuple[str, int]] = [
        (GEMINI_MODEL, 10),
        (GEMINI_MODEL, 20),
        (GEMINI_MODEL, 40),
        (GEMINI_MODEL, 60),
        (GEMINI_FALLBACK_MODEL, 10),
        (GEMINI_FALLBACK_MODEL, 20),
    ]

    last_err: Exception | None = None
    for idx, (model_name, backoff_s) in enumerate(attempts, start=1):
        try:
            print(f"[gemini] Attempt {idx}/{len(attempts)} using {model_name}...")
            resp = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=config,
            )
            raw_text = resp.text or ""
            if not raw_text.strip():
                raise RuntimeError("Empty response text from Gemini")
            data = repair_truncated_json(raw_text)
            counts = {k: len(data.get(k, [])) for k in CHANNELS}
            print(f"[gemini] Success ({model_name}) -> counts: {counts}")
            return data
        except Exception as exc:
            last_err = exc
            print(
                f"[gemini-warn] Attempt {idx} ({model_name}) failed: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            if idx < len(attempts):
                print(f"[gemini-warn] Sleeping {backoff_s}s before next attempt...", file=sys.stderr)
                time.sleep(backoff_s)

    raise RuntimeError(f"All Gemini attempts exhausted. Last error: {last_err}")


# ---------------------------------------------------------------------------
# Slack Delivery (Block Kit)
# ---------------------------------------------------------------------------


def slack_api(token: str, method: str, payload: dict[str, Any] | None = None, params: dict[str, Any] | None = None) -> dict[str, Any]:
    url = f"[https://slack.com/api/](https://slack.com/api/){method}"
    headers = {"Authorization": f"Bearer {token}"}
    if payload is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
        resp = requests.post(url, headers=headers, json=payload, timeout=20)
    else:
        resp = requests.get(url, headers=headers, params=params or {}, timeout=20)
    resp.raise_for_status()
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Slack API {method} failed: {data.get('error', data)}")
    return data


def resolve_channel_map(token: str) -> dict[str, str]:
    """Map channel names (without #) -> channel IDs across public and private channels."""
    mapping: dict[str, str] = {}
    cursor: str | None = None
    while True:
        params: dict[str, Any] = {
            "types": "public_channel,private_channel",
            "exclude_archived": "true",
            "limit": 200,
        }
        if cursor:
            params["cursor"] = cursor
        data = slack_api(token, "conversations.list", params=params)
        for ch in data.get("channels", []):
            name = (ch.get("name") or "").lower()
            cid = ch.get("id")
            if name and cid:
                mapping[name] = cid
        cursor = (data.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            break
    return mapping


def sanitize_slack_text(text: str) -> str:
    """Escape &, <, > for Slack mrkdwn safety."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").strip()


def format_item_block(ch_key: str, idx: int, item: dict[str, Any]) -> dict[str, Any]:
    cfg = CHANNELS[ch_key]
    raw_type = str(item.get("type", "")).strip()
    type_badge = cfg["types"].get(raw_type) or next(iter(cfg["types"].values()))

    title = sanitize_slack_text(str(item.get("title", "Untitled")))
    url = str(item.get("url", "")).strip()
    source = sanitize_slack_text(str(item.get("source", "News")))

    header_line = f"*{idx}. {type_badge}*  |  <{url}|{title}>  _({source})_"
    field_lines: list[str] = [header_line]

    for fkey, emoji, label, _ in cfg["fields"]:
        val = sanitize_slack_text(str(item.get(fkey, "")))
        if val:
            field_lines.append(f"{emoji} *{label}:* {val}")

    body = "\n".join(field_lines)
    if len(body) > MAX_SECTION_CHARS:
        body = body[: MAX_SECTION_CHARS - 3].rstrip() + "..."

    return {
        "type": "section",
        "text": {"type": "mrkdwn", "text": body},
    }


def post_channel_digest(
    token: str,
    channel_id: str,
    ch_key: str,
    items: list[dict[str, Any]],
    date_label: str,
) -> None:
    cfg = CHANNELS[ch_key]
    clean_items = [it for it in items if isinstance(it, dict) and it.get("title") and it.get("url")][:MAX_PER_CHANNEL]

    if not clean_items:
        print(f"[slack] Skipping #{ch_key}: 0 items today.")
        return

    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": f"{cfg['title']} — {date_label}",
                "emoji": True,
            },
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": f"*{len(clean_items)} curated signals* across AML Watcher • Transaction Watcher • The KYB • Facia",
                }
            ],
        },
        {"type": "divider"},
    ]

    for idx, item in enumerate(clean_items, start=1):
        blocks.append(format_item_block(ch_key, idx, item))
        if idx < len(clean_items):
            blocks.append({"type": "divider"})

    # Chunk safely under Slack's 50-block hard cap (MAX_BLOCKS = 45)
    for start in range(0, len(blocks), MAX_BLOCKS):
        chunk = blocks[start : start + MAX_BLOCKS]
        fallback_text = f"{cfg['title']} ({date_label}) — {len(clean_items)} items"
        slack_api(
            token,
            "chat.postMessage",
            payload={
                "channel": channel_id,
                "text": fallback_text,
                "blocks": chunk,
                "unfurl_links": False,
                "unfurl_media": False,
            },
        )
        time.sleep(0.5)

    print(f"[slack] Posted {len(clean_items)} items to #{ch_key} ({channel_id})")


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


def main() -> None:
    slack_token = os.environ.get("SLACK_BOT_TOKEN", "").strip()
    if not slack_token:
        raise RuntimeError("Missing SLACK_BOT_TOKEN environment variable")

    seen_list = load_state()
    seen_set = set(seen_list)
    print(f"[init] Loaded {len(seen_set)} seen keys from {STATE_FILE.name}")

    items, newly_seen = gather_all_items(seen_set)
    if not items:
        print("[done] No new items found in window; exiting cleanly.")
        return

    prompt = build_prompt(items)
    digest_by_channel = call_gemini(prompt)

    channel_map = resolve_channel_map(slack_token)
    date_label = datetime.now(TZ).strftime("%b %d, %Y")

    posted_any = False
    for ch_key, cfg in CHANNELS.items():
        override = os.environ.get(cfg["env"], "").strip()
        target = override or cfg["default"]
        target_clean = target.lstrip("#").lower()

        if target.startswith(("C", "G")) and target.isupper():
            channel_id = target
        else:
            channel_id = channel_map.get(target_clean, "")

        if not channel_id:
            print(
                f"[slack-warn] Channel '{target}' not found or bot not invited; skipping #{ch_key}.",
                file=sys.stderr,
            )
            continue

        try:
            post_channel_digest(
                slack_token,
                channel_id,
                ch_key,
                digest_by_channel.get(ch_key, []),
                date_label,
            )
            posted_any = True
        except Exception as exc:
            print(f"[slack-err] Failed posting to #{ch_key}: {exc}", file=sys.stderr)

    if posted_any:
        save_state(seen_list + newly_seen)
        print(f"[state] Saved updated {STATE_FILE.name}")
    else:
        print("[state] No channels posted; leaving state.json unchanged so items retry next run.", file=sys.stderr)


if __name__ == "__main__":
    main()
