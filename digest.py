#!/usr/bin/env python3
"""Daily RegTech competitor intel v2.3 -> 7 Slack channels (#sales, #product, #marketing, #hr, #dev, #compliance, #finance).
Runs on GitHub Actions (Python 3.13).

Required env vars:
  GEMINI_API_KEY
  SLACK_BOT_TOKEN

Optional env vars:
  GEMINI_MODEL           primary model   (default: gemini-3.8-flash)
  GEMINI_FALLBACK_MODEL  fallback model  (default: gemini-3.5-flash-lite)
  SLACK_CHANNEL_<NAME>   channel name or ID override, e.g. SLACK_CHANNEL_SALES
  IGNORE_STATE           "true" to bypass state.json filtering (for manual testing)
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

# Ensure GitHub Actions logs appear in exact chronological order
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(line_buffering=True)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

STATE_FILE = Path(__file__).with_name("state.json")
TZ = ZoneInfo("Asia/Karachi")

GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")
GEMINI_FALLBACK_MODEL = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-3.5-flash-lite")
GEMINI_MAX_OUTPUT = 32768
IGNORE_STATE = os.environ.get("IGNORE_STATE", "false").strip().lower() in ("1", "true", "yes")

MAX_ITEMS = 600
MAX_SEEN = 6000
NEWS_WINDOW_H = 48
FALLBACK_WINDOW_H = 72
MIN_POOL_FOR_STRICT_WINDOW = 120
ARXIV_WINDOW_H = 96

MAX_DEEP_PER_CHANNEL = 10
TARGET_RADAR_PER_CHANNEL = 8
RADAR_CHUNK_SIZE = 4
MAX_BLOCKS = 45
MAX_SECTION_CHARS = 2900
GN_SNIPPET_CHARS = 300
DIRECT_SNIPPET_CHARS = 650

SLACK_API_HOST = "slack.com"
HN_API_HOST = "hn.algolia.com"
ARXIV_RSS_HOST = "rss.arxiv.org"
GN_HOST = "news.google.com"

_PRIMARY_EXHAUSTED = False
_MD_LINK_RE = re.compile(r"\[[^\]]*\]\((https?://[^)]+)\)")

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36"
)
BROWSER_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5",
    "Accept-Language": "en-US,en;q=0.9",
}

GN_QUERIES = [
    '("anti-money laundering" OR AML OR "sanctions screening" OR "adverse media" OR PEP screening) when:2d',
    '("transaction monitoring" OR "payment fraud" OR "APP fraud" OR "money mule" OR "fraud detection") when:2d',
    '(KYB OR "beneficial ownership" OR UBO OR "business verification" OR "company registry") when:2d',
    '(deepfake OR "liveness detection" OR biometrics OR eKYC OR "identity verification") when:2d',
    '(FATF OR FinCEN OR FCA OR MAS OR AUSTRAC OR FINTRAC OR "central bank") (AML OR KYC OR fine OR penalty) when:2d',
    '(Sumsub OR Shufti OR Onfido OR Jumio OR ComplyAdvantage OR "Napier AI" OR Veriff OR Persona OR AiPrise OR Alloy OR Sardine OR Hawk AI) when:2d',
    '(Feedzai OR Featurespace OR "Unit21" OR "Flagright" OR "SEON" OR "Moody\'s KYC" OR "LexisNexis Risk" OR "Dow Jones Risk" OR "Refinitiv World-Check" OR iProov OR "Incode" OR "Au10tix") when:2d',
    '(RegTech OR "compliance startup" OR "fraud prevention startup" OR "identity startup") (raises OR funding OR "Series A" OR "Series B" OR seed OR acquires OR acquisition) when:2d',
    '("crypto AML" OR "travel rule" OR VASP OR stablecoin) (compliance OR AML OR sanctions) when:2d',
    '("State Bank of Pakistan" OR SBP OR SECP OR CBUAE OR SAMA OR "Central Bank of Bahrain" OR VARA OR DFSA OR ADGM) (AML OR KYC OR fraud OR fintech) when:2d',
    '("EU AMLA" OR AMLR OR "AI Act" OR eIDAS OR "EUDI wallet" OR "Payment Services Regulation" OR "Online Safety Act") when:2d',
    '("synthetic identity" OR "injection attack" OR "account takeover" OR "authorised push payment" OR "scam") (bank OR fintech) (AI OR deepfake) when:2d',
    '(launches OR unveils OR introduces OR "rolls out" OR debuts) (AML OR KYC OR KYB OR "transaction monitoring" OR "fraud detection" OR "identity verification" OR "deepfake detection" OR "sanctions screening") when:2d',
    '("AI agent" OR "agentic AI" OR copilot) (compliance OR AML OR KYC OR "financial crime" OR fraud OR investigations) when:2d',
    '(founder OR CEO OR CTO OR "chief product officer" OR "head of financial crime" OR researcher) (AML OR RegTech OR "financial crime" OR KYC OR deepfake) (builds OR launches OR "new feature" OR interview OR patent) when:2d',
    '(patent OR "patent granted" OR "new technique") (fraud OR AML OR biometric OR liveness OR KYC OR "identity verification") when:2d',
    '(partners OR partnership OR integrates OR integration OR marketplace) (KYC OR AML OR KYB OR "fraud prevention" OR "identity verification") when:2d',
    '(startup OR stealth OR accelerator OR "Y Combinator" OR "demo day") (RegTech OR "financial crime" OR KYC OR fraud OR identity) when:2d',
    '(hires OR appoints OR appointed OR "joins as" OR "names new" OR "chief") (RegTech OR "financial crime" OR "identity verification" OR "fraud prevention" OR AML OR KYC) when:2d',
    '(layoffs OR "job cuts" OR hiring OR "talent war" OR "skills shortage" OR salaries) (compliance OR RegTech OR fintech OR "financial crime" OR "fraud analyst") when:2d',
    '("open source" OR open-source OR SDK OR API OR GitHub) (KYC OR AML OR "fraud detection" OR liveness OR deepfake OR "identity verification") when:2d',
    '(vulnerability OR CVE OR breach OR "data breach" OR exploit) (KYC OR "identity verification" OR biometrics OR payments OR fintech) when:2d',
    '("ISO 30107" OR FIDO OR NIST OR C2PA OR "verifiable credentials" OR "digital identity" OR "mobile driving licence") (standard OR guidance OR update OR certification) when:2d',
    '(OFAC OR "sanctions designations" OR "sanctions package" OR "export controls" OR "SDN list") (new OR adds OR announces OR imposes) when:2d',
    '(GDPR OR "data protection" OR "SOC 2" OR "ISO 27001" OR "data residency" OR "biometric data" OR BIPA) (fine OR ruling OR guidance OR enforcement OR law) when:2d',
    '("enforcement action" OR "consent order" OR "civil penalty" OR fined OR settlement) (bank OR fintech OR exchange OR "payment firm") (AML OR "money laundering" OR sanctions OR KYC) when:2d',
    '(raises OR raised OR "funding round" OR valuation OR unicorn) (fraud OR "identity verification" OR RegTech OR "financial crime" OR KYC OR AML) when:2d',
    '(acquires OR acquisition OR merger OR "to acquire" OR "takes stake") ("identity verification" OR "fraud prevention" OR "compliance software" OR RegTech OR "AML software") when:2d',
    '(earnings OR revenue OR "quarterly results" OR ARR OR IPO) (Jumio OR Onfido OR Sumsub OR Experian OR LexisNexis OR Mastercard OR Visa OR "Nice Actimize" OR Fiserv OR "Thomson Reuters" OR "Moody\'s") (fraud OR identity OR compliance OR "financial crime") when:2d',
    '("market size" OR "market report" OR forecast OR CAGR) (RegTech OR "identity verification" OR "fraud detection" OR AML) when:2d',
    '(Pakistan OR India OR Nigeria OR Saudi OR UAE OR Singapore OR Indonesia) (fintech OR "digital bank" OR e-KYC OR "central bank") (AML OR KYC OR fraud OR regulation) when:2d',
    '(whitepaper OR report OR survey OR "research finds") (fraud OR AML OR "identity verification" OR deepfake) (percent OR billion OR million) when:2d',
    'site:justice.gov ("money laundering" OR sanctions OR fraud OR crypto OR AML) when:3d',
]

DIRECT_FEEDS = [
    ("Finextra", "https://www.finextra.com/rss/headlines.aspx", False),
    ("Biometric Update", "https://www.biometricupdate.com/feed", False),
    ("FinTech Futures", "https://www.fintechfutures.com/feed/", False),
    ("RegTech Analyst", "https://www.regtechanalyst.com/feed/", False),
    ("FinTech Global", "https://fintech.global/feed/", False),
    ("TechCrunch Fintech", "https://techcrunch.com/category/fintech/feed/", False),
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

ARXIV_KEYWORDS = re.compile(
    r"\b(money laundering|aml|fraud\w*|deepfake\w*|liveness|anti-spoofing|presentation attack\w*|"
    r"know your customer|kyc|synthetic identit\w*|transaction monitoring|financial crime|sanction\w*|"
    r"identity verification|face forgery|biometric\w*)\b",
    re.I,
)

CHANNELS: dict[str, dict[str, Any]] = {
    "sales": {
        "title": "💼 Sales Intel",
        "fallback_kw": re.compile(r"\b(raises?|funding|fined|penalty|launches|expands|license|bank|fintech|breach|sumsub|jumio|veriff|onfido|complyadvantage|sardine|feedzai)\b", re.I),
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
        "fallback_kw": re.compile(r"\b(launches|unveils|feature|agent|ai|copilot|kyc|kyb|aml|liveness|deepfake|biometric|monitoring|platform|integration)\b", re.I),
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
        "fallback_kw": re.compile(r"\b(report|survey|study|billion|million|percent|scam|fraud|deepfake|trend|amla|fine|whitepaper)\b", re.I),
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
        "fallback_kw": re.compile(r"\b(hires?|appoint\w*|joins|chief|ceo|cto|cpo|head of|layoffs?|job|talent|skills?|workforce|team|office|hub)\b", re.I),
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
        "fallback_kw": re.compile(r"\b(arxiv|open[- ]source|github|api|sdk|cve|vulnerabilit\w*|exploit|breach|fido|nist|iso|c2pa|neural|model|liveness|spoof\w*)\b", re.I),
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
        "fallback_kw": re.compile(r"\b(fatf|fincen|ofac|fca|sec|doj|mas|austrac|fintrac|sbp|secp|cbuae|sama|amla|gdpr|sanction\w*|enforcement|fine|penalty|regulation|rule)\b", re.I),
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
        "fallback_kw": re.compile(r"\b(raises?|raised|series [a-e]|seed|funding|valuation|acquir\w*|merger|earnings|revenue|ipo|cagr|market size|million|billion)\b", re.I),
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

CHANNEL_BATCHES = [
    ["sales", "product", "marketing", "finance"],
    ["hr", "dev", "compliance"],
]

for _key, _cfg in CHANNELS.items():
    _cfg["env"] = f"SLACK_CHANNEL_{_key.upper()}"
    _cfg["default"] = _key


# ---------------------------------------------------------------------------
# State, URL & Text Helpers
# ---------------------------------------------------------------------------


def unwrap_url(url: str) -> str:
    """Strip accidental Markdown [label](url) formatting from any URL string."""
    cleaned = _MD_LINK_RE.sub(r"\1", (url or "").strip())
    return cleaned.strip()


def gh_warning(title: str, msg: str) -> None:
    print(f"::warning title={title}::{msg}", file=sys.stderr)


def load_state() -> list[str]:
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
    url = unwrap_url(url)
    if not url:
        return ""
    try:
        parsed = urllib.parse.urlsplit(url)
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
        return cleaned or url
    except Exception:
        return url


def title_fingerprint(title: str) -> str:
    norm = re.sub(r"\s+-\s+[^-]+$", "", title.strip())
    norm = re.sub(r"[^a-z0-9]+", " ", norm.lower()).strip()
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]


def is_seen_for_channel(ch_key: str, item: dict[str, Any], active_seen: set[str]) -> bool:
    c_url = item["c_url"]
    t_fp = item["t_fp"]
    return f"{ch_key}:{c_url}" in active_seen or f"{ch_key}:{t_fp}" in active_seen


def parse_entry_dt(entry: Any) -> datetime | None:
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
        link = unwrap_url(getattr(entry, "link", "") or "")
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
                "c_url": canonical_url(link),
                "t_fp": f"title:{title_fingerprint(title)}",
                "source": actual_source,
                "summary": summary,
                "published": dt.isoformat() if dt else "",
                "dt": dt,
                "kind": origin_kind,
                "watchlist_hit": bool(WATCHLIST.search(haystack)),
            }
        )
    return results


def fetch_direct_feed(
    name: str, raw_url: str, needs_kw: bool, window_h: int
) -> tuple[list[dict[str, Any]], tuple[str, str] | None]:
    url = unwrap_url(raw_url)
    host = urllib.parse.urlsplit(url).netloc.lower()
    bare_host = host[4:] if host.startswith("www.") else host
    try:
        resp = requests.get(url, headers=BROWSER_HEADERS, timeout=18)
        if resp.status_code in (401, 403, 404, 406, 429) or resp.status_code >= 500:
            print(f"[feed-blocked] {name} ({host}) -> HTTP {resp.status_code}")
            if bare_host not in NO_SITE_FALLBACK_HOSTS:
                return [], (name, bare_host)
            return [], None
        resp.raise_for_status()
        items = parse_feed_entries(
            resp.content,
            source_name=name,
            origin_kind="direct",
            window_hours=window_h,
            snippet_chars=DIRECT_SNIPPET_CHARS,
            needs_kw_filter=needs_kw,
        )
        return items, None
    except Exception as exc:
        print(f"[feed-err] {name} ({host}) -> {type(exc).__name__}: {exc}")
        if bare_host not in NO_SITE_FALLBACK_HOSTS:
            return [], (name, bare_host)
        return [], None


def fetch_gn_query(query: str, window_h: int, label: str = "Google News") -> list[dict[str, Any]]:
    gn_url = unwrap_url(
        f"https://{GN_HOST}/rss/search?hl=en-US&gl=US&ceid=US:en&q=" + urllib.parse.quote(query)
    )
    try:
        resp = requests.get(gn_url, headers=BROWSER_HEADERS, timeout=18)
        resp.raise_for_status()
        return parse_feed_entries(
            resp.content,
            source_name=label,
            origin_kind="gn",
            window_hours=window_h,
            snippet_chars=GN_SNIPPET_CHARS,
            needs_kw_filter=False,
        )
    except Exception as exc:
        print(f"[gn-err] {query[:60]} -> {type(exc).__name__}: {exc}")
        return []


def fetch_hn_algolia(window_h: int) -> list[dict[str, Any]]:
    """Fetch Hacker News stories via official Algolia JSON API (replaces unreliable hnrss.org)."""
    cutoff_ts = int((datetime.now(timezone.utc) - timedelta(hours=window_h)).timestamp())
    api_url = unwrap_url(f"https://{HN_API_HOST}/api/v1/search_by_date")
    results: list[dict[str, Any]] = []

    for q in ("KYC", "fraud detection", "deepfake", "anti-money laundering"):
        try:
            resp = requests.get(
                api_url,
                params={
                    "query": q,
                    "tags": "story",
                    "numericFilters": f"created_at_i>{cutoff_ts}",
                    "hitsPerPage": 15,
                },
                headers={"User-Agent": BROWSER_UA},
                timeout=12,
            )
            resp.raise_for_status()
            for hit in resp.json().get("hits", []):
                title = clean_text(hit.get("title") or "", 260)
                oid = str(hit.get("objectID") or "")
                raw_link = hit.get("url") or f"https://news.ycombinator.com/item?id={oid}"
                link = unwrap_url(raw_link)
                if not title or not link:
                    continue
                dt = None
                if hit.get("created_at_i"):
                    dt = datetime.fromtimestamp(int(hit["created_at_i"]), tz=timezone.utc)
                summary = clean_text(hit.get("story_text") or "", DIRECT_SNIPPET_CHARS)
                results.append(
                    {
                        "title": title,
                        "url": link,
                        "c_url": canonical_url(link),
                        "t_fp": f"title:{title_fingerprint(title)}",
                        "source": "Hacker News",
                        "summary": summary,
                        "published": dt.isoformat() if dt else "",
                        "dt": dt,
                        "kind": "direct",
                        "watchlist_hit": bool(WATCHLIST.search(f"{title} {summary}")),
                    }
                )
        except Exception as exc:
            print(f"[hn-err] {q} -> {type(exc).__name__}: {exc}")
    print(f"[hn-algolia] Retrieved {len(results)} Hacker News stories")
    return results


def fetch_arxiv() -> list[dict[str, Any]]:
    """Fetch arXiv research papers directly from rss.arxiv.org (avoids export.arxiv.org 403)."""
    rss_url = unwrap_url(
        f"https://{ARXIV_RSS_HOST}/rss/cs.CR+cs.LG+cs.CV+cs.CL+q-fin.RM+q-fin.GN"
    )
    try:
        resp = requests.get(rss_url, headers=BROWSER_HEADERS, timeout=25)
        resp.raise_for_status()
        rss_items = parse_feed_entries(
            resp.content,
            source_name="arXiv",
            origin_kind="arxiv",
            window_hours=ARXIV_WINDOW_H,
            snippet_chars=DIRECT_SNIPPET_CHARS,
            needs_kw_filter=True,
            kw_regex=ARXIV_KEYWORDS,
        )
        print(f"[arxiv-rss] Retrieved {len(rss_items)} matching papers via rss.arxiv.org")
        return rss_items
    except Exception as exc:
        print(f"[arxiv-err] {type(exc).__name__}: {exc}")
        return []


def gather_all_items(active_seen: set[str]) -> list[dict[str, Any]]:
    raw_items: list[dict[str, Any]] = []
    blocked_hosts: dict[str, str] = {}

    with ThreadPoolExecutor(max_workers=12) as pool:
        direct_futs = [
            pool.submit(fetch_direct_feed, n, u, kw, FALLBACK_WINDOW_H)
            for n, u, kw in DIRECT_FEEDS
        ]
        gn_futs = [pool.submit(fetch_gn_query, q, FALLBACK_WINDOW_H) for q in GN_QUERIES]
        hn_fut = pool.submit(fetch_hn_algolia, FALLBACK_WINDOW_H)
        arxiv_fut = pool.submit(fetch_arxiv)

        for fut in as_completed(direct_futs):
            items, blocked = fut.result()
            raw_items.extend(items)
            if blocked:
                b_name, b_host = blocked
                blocked_hosts[b_host] = b_name

        for fut in as_completed(gn_futs):
            raw_items.extend(fut.result())

        raw_items.extend(hn_fut.result())
        raw_items.extend(arxiv_fut.result())

    if blocked_hosts:
        print(f"[recovery] Running GN site: recovery for {len(blocked_hosts)} blocked hosts")
        with ThreadPoolExecutor(max_workers=8) as pool:
            rec_futs = [
                pool.submit(fetch_gn_query, f"site:{host} when:3d", FALLBACK_WINDOW_H, name)
                for host, name in blocked_hosts.items()
            ]
            for fut in as_completed(rec_futs):
                for item in fut.result():
                    if KEYWORDS.search(f"{item['title']} {item['summary']}"):
                        raw_items.append(item)

    def dedupe_pass(window_h: int) -> list[dict[str, Any]]:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=window_h)
        run_seen: set[str] = set()
        deduped: list[dict[str, Any]] = []
        for item in raw_items:
            if item["kind"] != "arxiv" and item["dt"] is not None and item["dt"] < cutoff:
                continue
            c_url = item["c_url"]
            t_fp = item["t_fp"]
            if c_url in run_seen or t_fp in run_seen:
                continue
            posted_ch_count = sum(
                1 for ck in CHANNELS if is_seen_for_channel(ck, item, active_seen)
            )
            if posted_ch_count >= 4:
                continue
            run_seen.add(c_url)
            run_seen.add(t_fp)
            deduped.append(item)
        return deduped

    unique_items = dedupe_pass(NEWS_WINDOW_H)
    if len(unique_items) < MIN_POOL_FOR_STRICT_WINDOW:
        print(
            f"[collect] Only {len(unique_items)} items in {NEWS_WINDOW_H}h window; "
            f"auto-widening to {FALLBACK_WINDOW_H}h window."
        )
        unique_items = dedupe_pass(FALLBACK_WINDOW_H)

    def priority_key(it: dict[str, Any]) -> tuple[int, int, str]:
        wl = 0 if it["watchlist_hit"] else 1
        kind_rank = {"direct": 0, "arxiv": 1, "gn": 2}.get(it["kind"], 3)
        return (wl, kind_rank, it["published"])

    unique_items.sort(key=priority_key)
    selected = unique_items[:MAX_ITEMS]
    for idx, it in enumerate(selected):
        it["id"] = idx

    print(
        f"[collect] raw={len(raw_items)} unique_candidates={len(unique_items)} "
        f"selected={len(selected)} (watchlist={sum(1 for x in selected if x['watchlist_hit'])}, "
        f"ignore_state={IGNORE_STATE})"
    )
    return selected


# ---------------------------------------------------------------------------
# Multi-Batch Gemini Synthesis & JSON Repair
# ---------------------------------------------------------------------------


def build_batch_prompt(items: list[dict[str, Any]], batch_channels: list[str]) -> str:
    today_str = datetime.now(TZ).strftime("%A, %B %d, %Y")
    channel_specs: list[str] = []

    for ch_key in batch_channels:
        cfg = CHANNELS[ch_key]
        type_list = ", ".join(f'"{k}"' for k in cfg["types"])
        field_lines = ",\n".join(
            f'      "{fkey}": "<{fdesc}>"' for fkey, _, _, fdesc in cfg["fields"]
        )
        channel_specs.append(
            f'  "{ch_key}": [\n'
            f"    // Channel focus: {cfg['guide']}\n"
            f"    // Include 8 to {MAX_DEEP_PER_CHANNEL} deep items (kind='deep') PLUS {TARGET_RADAR_PER_CHANNEL} radar items (kind='radar') = 16-18 total links!\n"
            f"    // Deep item format (allowed type values: {type_list}):\n"
            f"    {{\n"
            f'      "kind": "deep",\n'
            f'      "id": 0,\n'
            f'      "type": "<one of allowed types>",\n'
            f'      "title": "<crisp factual headline, max 14 words>",\n'
            f"{field_lines}\n"
            f"    }},\n"
            f"    // Radar item format (additional quick-scan links for this channel):\n"
            f"    {{\n"
            f'      "kind": "radar",\n'
            f'      "id": 1,\n'
            f'      "title": "<crisp headline, max 14 words>",\n'
            f'      "note": "<1-line takeaway naming why this link matters, max 18 words>"\n'
            f"    }}\n"
            f"  ]"
        )

    compact_feed = [
        {
            "id": it["id"],
            "src": it["source"],
            "t": it["title"],
            "s": clean_text(it["summary"], 300),
        }
        for it in items
    ]

    return f"""You are a senior RegTech & Financial Crime Market Intelligence Analyst preparing the daily briefing for {today_str} (Asia/Karachi).

Our company builds 4 B2B RegTech products:
- **AML Watcher**: Sanctions, PEP, and adverse media screening.
- **Transaction Watcher**: Real-time transaction monitoring and payment/APP fraud detection.
- **The KYB**: Global business verification and UBO discovery.
- **Facia**: Biometric liveness detection and deepfake / presentation-attack prevention.

TASK:
From the {len(compact_feed)} input items below, curate intelligence for these Slack channels: {", ".join(batch_channels)}.
For EVERY channel in this batch, return:
- **8 to {MAX_DEEP_PER_CHANNEL} `"kind": "deep"` items** (rich 3-field zero-click cards).
- **6 to {TARGET_RADAR_PER_CHANNEL} `"kind": "radar"` items** (extra relevant links with a 1-line `"note"` so the team gets broad link coverage).

STRICT RULES:
1. **Valid Integer IDs Only:** Every object MUST include `"id"` matching an exact integer `"id"` from the input array (`0` to `{len(compact_feed) - 1}`). Never invent IDs, companies, numbers, fines, or facts.
2. **High Link Volume:** Do NOT stop at 3 or 4 items! Deliver 8-{MAX_DEEP_PER_CHANNEL} deep items AND 6-{TARGET_RADAR_PER_CHANNEL} radar links per channel whenever relevant stories exist in the pool. Qualitative product, talent, engineering, and regulatory stories without dollar figures are welcome.
3. **Product Mapping:** Reference `AML Watcher`, `Transaction Watcher`, `The KYB`, or `Facia` where relevant.
4. **Output Format:** Return ONLY valid JSON matching the schema below—no markdown fences or extra text.

OUTPUT JSON SCHEMA:
{{
{",\n".join(channel_specs)}
}}

INPUT FEED ITEMS:
{json.dumps(compact_feed, ensure_ascii=False)}
"""


def repair_truncated_json(raw: str, target_channels: list[str]) -> dict[str, list[dict[str, Any]]]:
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

    salvaged: dict[str, list[dict[str, Any]]] = {k: [] for k in target_channels}
    for ch_key in target_channels:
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
                            if isinstance(obj, dict) and obj.get("id") is not None and obj.get("title"):
                                salvaged[ch_key].append(obj)
                        except json.JSONDecodeError:
                            pass
                        obj_start = None
                elif ch == "]" and depth == 0:
                    break
            pos += 1

    total_salvaged = sum(len(v) for v in salvaged.values())
    if total_salvaged > 0:
        print(f"[json-repair] Salvaged {total_salvaged} items from truncated response")
        return salvaged

    raise ValueError("Unable to parse or salvage JSON from Gemini response")


def call_gemini_batch(
    client: genai.Client, items: list[dict[str, Any]], batch_channels: list[str]
) -> dict[str, list[dict[str, Any]]]:
    global _PRIMARY_EXHAUSTED
    prompt = build_batch_prompt(items, batch_channels)
    config = types.GenerateContentConfig(
        temperature=0.2,
        max_output_tokens=GEMINI_MAX_OUTPUT,
        response_mime_type="application/json",
    )

    attempts: list[tuple[str, int]] = []
    if not _PRIMARY_EXHAUSTED:
        attempts.extend([(GEMINI_MODEL, 8), (GEMINI_MODEL, 16)])
    attempts.extend(
        [
            (GEMINI_FALLBACK_MODEL, 6),
            (GEMINI_FALLBACK_MODEL, 15),
            (GEMINI_FALLBACK_MODEL, 30),
        ]
    )

    last_err: Exception | None = None
    label = "+".join(batch_channels)

    idx = 0
    while idx < len(attempts):
        model_name, backoff_s = attempts[idx]
        idx += 1
        if model_name == GEMINI_MODEL and _PRIMARY_EXHAUSTED:
            continue
        try:
            print(f"[gemini:{label}] Attempt {idx}/{len(attempts)} using {model_name}...")
            resp = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=config,
            )
            raw_text = resp.text or ""
            if not raw_text.strip():
                raise RuntimeError("Empty response text from Gemini")
            data = repair_truncated_json(raw_text, batch_channels)
            counts = {k: len(data.get(k, [])) for k in batch_channels}
            print(f"[gemini:{label}] Success ({model_name}) -> raw item counts: {counts}")
            return data
        except Exception as exc:
            last_err = exc
            err_str = str(exc)
            print(f"[gemini-warn:{label}] ({model_name}) failed: {type(exc).__name__}: {err_str[:220]}")
            # Immediately switch to fallback model without sleeping when primary quota is exhausted
            if model_name == GEMINI_MODEL and ("429" in err_str or "RESOURCE_EXHAUSTED" in err_str):
                print(f"[gemini:{label}] Primary quota exhausted; switching directly to {GEMINI_FALLBACK_MODEL}")
                _PRIMARY_EXHAUSTED = True
                continue
            if idx < len(attempts):
                time.sleep(backoff_s)

    raise RuntimeError(f"Gemini batch {label} failed after all retries: {last_err}")


def hydrate_and_topup_channel(
    ch_key: str,
    raw_entries: list[dict[str, Any]],
    items: list[dict[str, Any]],
    active_seen: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    cfg = CHANNELS[ch_key]
    deep_items: list[dict[str, Any]] = []
    radar_items: list[dict[str, Any]] = []
    used_ids: set[int] = set()
    used_items_ref: list[dict[str, Any]] = []

    for entry in raw_entries:
        if not isinstance(entry, dict):
            continue
        try:
            item_id = int(entry.get("id"))
        except (TypeError, ValueError):
            continue
        if item_id < 0 or item_id >= len(items) or item_id in used_ids:
            continue

        src_item = items[item_id]
        if is_seen_for_channel(ch_key, src_item, active_seen):
            continue

        enriched = dict(entry)
        enriched["url"] = src_item["url"]
        enriched["source"] = src_item["source"]
        if not enriched.get("title"):
            enriched["title"] = src_item["title"]

        has_rich_fields = any(str(enriched.get(fk, "")).strip() for fk, *_ in cfg["fields"])
        is_radar = str(enriched.get("kind", "")).lower() == "radar" or not has_rich_fields

        if not is_radar and len(deep_items) < MAX_DEEP_PER_CHANNEL:
            deep_items.append(enriched)
            used_ids.add(item_id)
            used_items_ref.append(src_item)
        elif len(radar_items) < TARGET_RADAR_PER_CHANNEL:
            if not enriched.get("note"):
                enriched["note"] = clean_text(src_item["summary"] or src_item["title"], 120)
            radar_items.append(enriched)
            used_ids.add(item_id)
            used_items_ref.append(src_item)

    if len(radar_items) < TARGET_RADAR_PER_CHANNEL:
        fb_re: re.Pattern[str] = cfg["fallback_kw"]
        for src_item in items:
            if len(radar_items) >= TARGET_RADAR_PER_CHANNEL:
                break
            iid = src_item["id"]
            if iid in used_ids or is_seen_for_channel(ch_key, src_item, active_seen):
                continue
            if fb_re.search(f"{src_item['title']} {src_item['summary']}"):
                note = clean_text(src_item["summary"], 110)
                radar_items.append(
                    {
                        "kind": "radar",
                        "id": iid,
                        "title": src_item["title"],
                        "url": src_item["url"],
                        "source": src_item["source"],
                        "note": note,
                    }
                )
                used_ids.add(iid)
                used_items_ref.append(src_item)

    return deep_items, radar_items, used_items_ref


# ---------------------------------------------------------------------------
# Slack Delivery (Block Kit + Auto-Join)
# ---------------------------------------------------------------------------


def slack_api(
    token: str,
    method: str,
    payload: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    url = unwrap_url(f"https://{SLACK_API_HOST}/api/{method}")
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
    cleaned = re.sub(r"\s+", " ", text or "").replace("|", "–")
    return cleaned.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").strip()


def safe_slack_url(url: str) -> str:
    return unwrap_url(url).replace("<", "%3C").replace(">", "%3E").replace("|", "%7C")


def format_deep_block(ch_key: str, idx: int, item: dict[str, Any]) -> dict[str, Any]:
    cfg = CHANNELS[ch_key]
    raw_type = str(item.get("type", "")).strip()
    type_badge = cfg["types"].get(raw_type) or next(iter(cfg["types"].values()))

    title = sanitize_slack_text(str(item.get("title", "Untitled")))
    url = safe_slack_url(str(item.get("url", "")))
    source = sanitize_slack_text(str(item.get("source", "News")))

    lines: list[str] = [f"*{idx}. {type_badge}*  •  <{url}|{title}>  _({source})_"]
    for fkey, emoji, label, _ in cfg["fields"]:
        val = sanitize_slack_text(str(item.get(fkey, "")))
        if val:
            lines.append(f"{emoji} *{label}:* {val}")

    body = "\n".join(lines)
    if len(body) > MAX_SECTION_CHARS:
        body = body[: MAX_SECTION_CHARS - 3].rstrip() + "..."

    return {"type": "section", "text": {"type": "mrkdwn", "text": body}}


def format_radar_blocks(radar_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not radar_items:
        return []
    blocks: list[dict[str, Any]] = [{"type": "divider"}]
    for chunk_idx in range(0, len(radar_items), RADAR_CHUNK_SIZE):
        chunk = radar_items[chunk_idx : chunk_idx + RADAR_CHUNK_SIZE]
        lines: list[str] = []
        if chunk_idx == 0:
            lines.append("*🔗 Quick-Scan Radar — Additional Curated Links*")
        for r_it in chunk:
            title = sanitize_slack_text(str(r_it.get("title", "Link")))
            url = safe_slack_url(str(r_it.get("url", "")))
            source = sanitize_slack_text(str(r_it.get("source", "Source")))
            note = sanitize_slack_text(str(r_it.get("note", "")))
            if note and note.lower() != title.lower():
                lines.append(f"• <{url}|{title}> _({source})_ — {note}")
            else:
                lines.append(f"• <{url}|{title}> _({source})_")
        body = "\n".join(lines)
        if len(body) > MAX_SECTION_CHARS:
            body = body[: MAX_SECTION_CHARS - 3].rstrip() + "..."
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": body}})
    return blocks


def post_with_autojoin(token: str, channel_id: str, ch_key: str, payload: dict[str, Any]) -> None:
    try:
        slack_api(token, "chat.postMessage", payload=payload)
    except RuntimeError as exc:
        if "not_in_channel" in str(exc):
            print(f"[slack] Bot not in #{ch_key}; attempting conversations.join...")
            try:
                slack_api(token, "conversations.join", payload={"channel": channel_id})
                slack_api(token, "chat.postMessage", payload=payload)
                return
            except Exception as join_exc:
                raise RuntimeError(
                    f"Bot is not invited to #{ch_key} ({join_exc}). "
                    f"Open #{ch_key} in Slack and run: /invite @YourBotName"
                ) from exc
        raise


def post_channel_digest(
    token: str,
    channel_id: str,
    ch_key: str,
    deep_items: list[dict[str, Any]],
    radar_items: list[dict[str, Any]],
    date_label: str,
) -> int:
    cfg = CHANNELS[ch_key]
    total_links = len(deep_items) + len(radar_items)
    if total_links == 0:
        print(f"[slack] Skipping #{ch_key}: 0 items available.")
        return 0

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
                    "text": (
                        f"*{len(deep_items)} deep-dive briefs + {len(radar_items)} radar links "
                        f"({total_links} total)* • AML Watcher • Transaction Watcher • The KYB • Facia"
                    ),
                }
            ],
        },
        {"type": "divider"},
    ]

    for idx, item in enumerate(deep_items, start=1):
        blocks.append(format_deep_block(ch_key, idx, item))
        if idx < len(deep_items):
            blocks.append({"type": "divider"})

    blocks.extend(format_radar_blocks(radar_items))

    for start in range(0, len(blocks), MAX_BLOCKS):
        chunk = blocks[start : start + MAX_BLOCKS]
        fallback_text = f"{cfg['title']} ({date_label}) — {total_links} links"
        post_with_autojoin(
            token,
            channel_id,
            ch_key,
            payload={
                "channel": channel_id,
                "text": fallback_text,
                "blocks": chunk,
                "unfurl_links": False,
                "unfurl_media": False,
            },
        )
        time.sleep(0.6)

    print(
        f"[slack] Posted to #{ch_key} ({channel_id}): "
        f"{len(deep_items)} deep + {len(radar_items)} radar = {total_links} links"
    )
    return total_links


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


def main() -> None:
    print("=== RegTech Competitor Intel v2.3 (7 Channels | High-Link Mode) ===")
    print(f"[config] Target channels: {', '.join('#' + k for k in CHANNELS)} | IGNORE_STATE={IGNORE_STATE}")

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    slack_token = os.environ.get("SLACK_BOT_TOKEN", "").strip()
    if not api_key:
        raise RuntimeError("Missing GEMINI_API_KEY environment variable")
    if not slack_token:
        raise RuntimeError("Missing SLACK_BOT_TOKEN environment variable")

    persisted_seen = load_state()
    active_seen: set[str] = set() if IGNORE_STATE else set(persisted_seen)
    print(f"[init] Loaded {len(persisted_seen)} persisted keys (active filter count={len(active_seen)})")

    items = gather_all_items(active_seen)
    if not items:
        print("[done] No candidate items found; exiting cleanly.")
        return

    client = genai.Client(api_key=api_key)
    digest_by_channel: dict[str, list[dict[str, Any]]] = {}
    for b_idx, batch_channels in enumerate(CHANNEL_BATCHES):
        if b_idx > 0:
            time.sleep(3)
        batch_out = call_gemini_batch(client, items, batch_channels)
        digest_by_channel.update(batch_out)

    channel_map = resolve_channel_map(slack_token)
    print(f"[slack] Workspace visible channels resolved: {len(channel_map)}")
    date_label = datetime.now(TZ).strftime("%b %d, %Y")

    newly_posted_keys: list[str] = []
    posted_channels: list[str] = []
    skipped_channels: list[str] = []

    for ch_key, cfg in CHANNELS.items():
        override = os.environ.get(cfg["env"], "").strip()
        target = override or cfg["default"]
        target_clean = target.lstrip("#").lower()

        if target.startswith(("C", "G")) and target.isupper():
            channel_id = target
        else:
            channel_id = channel_map.get(target_clean, "")

        if not channel_id:
            msg = (
                f"Slack channel '#{target_clean}' was not found. "
                f"Create #{target_clean} in Slack and run /invite @YourBotName."
            )
            gh_warning(f"Missing Slack Channel #{target_clean}", msg)
            skipped_channels.append(ch_key)
            continue

        deep_items, radar_items, used_refs = hydrate_and_topup_channel(
            ch_key,
            digest_by_channel.get(ch_key, []),
            items,
            active_seen,
        )

        try:
            count = post_channel_digest(
                slack_token,
                channel_id,
                ch_key,
                deep_items,
                radar_items,
                date_label,
            )
            if count > 0:
                posted_channels.append(f"#{ch_key}({count})")
                for ref in used_refs:
                    newly_posted_keys.append(f"{ch_key}:{ref['c_url']}")
                    newly_posted_keys.append(f"{ch_key}:{ref['t_fp']}")
        except Exception as exc:
            gh_warning(f"Slack Post Failed #{ch_key}", str(exc))
            skipped_channels.append(ch_key)

    print(
        f"[summary] Posted to {len(posted_channels)}/{len(CHANNELS)} channels: "
        f"{', '.join(posted_channels) or 'none'} | Skipped/Failed: {', '.join(skipped_channels) or 'none'}"
    )

    if newly_posted_keys:
        save_state(persisted_seen + newly_posted_keys)
        print(f"[state] Recorded {len(newly_posted_keys)} channel-scoped keys in {STATE_FILE.name}")


if __name__ == "__main__":
    main()
