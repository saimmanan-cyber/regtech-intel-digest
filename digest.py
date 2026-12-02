#!/usr/bin/env python3
"""Daily RegTech competitor intel -> 7 Slack channels
(#sales, #product, #marketing, #hr, #dev, #compliance, #finance).

Runs on GitHub Actions (Python 3.13). Required env vars:
    GEMINI_API_KEY, SLACK_BOT_TOKEN
Optional env vars:
    GEMINI_MODEL           primary model   (default: gemini-3.8-flash)
    GEMINI_FALLBACK_MODEL  fallback model  (default: gemini-3.5-flash-lite)
    SLACK_CHANNEL_<NAME>   channel name or ID override, e.g. SLACK_CHANNEL_SALES
    ARXIV_CONTACT          e-mail added to the arXiv User-Agent (recommended)
"""

from __future__ import annotations

import calendar
import html
import json
import os
import re
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import feedparser
import requests
from dateutil import parser as dateparser
from google import genai
from google.genai import types

# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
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

# The 18 original queries + 15 new ones aimed at hr / dev / compliance / finance / marketing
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
    '("synthetic identity" OR "injection attack" OR "account takeover" OR "authorised push payment" OR "scam" ) (bank OR fintech) (AI OR deepfake) when:1d',
    '(launches OR unveils OR introduces OR "rolls out" OR debuts) (AML OR KYC OR KYB OR "transaction monitoring" OR "fraud detection" OR "identity verification" OR "deepfake detection" OR "sanctions screening") when:1d',
    '("AI agent" OR "agentic AI" OR copilot) (compliance OR AML OR KYC OR "financial crime" OR fraud OR investigations) when:1d',
    '(founder OR CEO OR CTO OR "chief product officer" OR "head of financial crime" OR researcher) (AML OR RegTech OR "financial crime" OR KYC OR deepfake) (builds OR launches OR "new feature" OR interview OR patent) when:1d',
    '(patent OR "patent granted" OR "new technique") (fraud OR AML OR biometric OR liveness OR KYC OR "identity verification") when:1d',
    '(partners OR partnership OR integrates OR integration OR marketplace) (KYC OR AML OR KYB OR "fraud prevention" OR "identity verification") when:1d',
    '(startup OR stealth OR accelerator OR "Y Combinator" OR "demo day") (RegTech OR "financial crime" OR KYC OR fraud OR identity) when:1d',
    # ---- new: hr ----
    '(hires OR appoints OR appointed OR "joins as" OR "names new" OR "chief") (RegTech OR "financial crime" OR "identity verification" OR "fraud prevention" OR AML OR KYC) when:1d',
    '(layoffs OR "job cuts" OR hiring OR "talent war" OR "skills shortage" OR salaries) (compliance OR RegTech OR fintech OR "financial crime" OR "fraud analyst") when:1d',
    # ---- new: dev ----
    '("open source" OR open-source OR SDK OR API OR GitHub) (KYC OR AML OR "fraud detection" OR liveness OR deepfake OR "identity verification") when:1d',
    '(vulnerability OR CVE OR breach OR "data breach" OR exploit) (KYC OR "identity verification" OR biometrics OR payments OR fintech) when:1d',
    '("ISO 30107" OR FIDO OR NIST OR C2PA OR "verifiable credentials" OR "digital identity" OR "mobile driving licence") (standard OR guidance OR update OR certification) when:1d',
    # ---- new: compliance ----
    '(OFAC OR "sanctions designations" OR "sanctions package" OR "export controls" OR "SDN list") (new OR adds OR announces OR imposes) when:1d',
    '(GDPR OR "data protection" OR "SOC 2" OR "ISO 27001" OR "data residency" OR "biometric data" OR BIPA) (fine OR ruling OR guidance OR enforcement OR law) when:1d',
    '("enforcement action" OR "consent order" OR "civil penalty" OR fined OR settlement) (bank OR fintech OR exchange OR "payment firm") (AML OR "money laundering" OR sanctions OR KYC) when:1d',
    # ---- new: finance ----
    '(raises OR raised OR "funding round" OR valuation OR unicorn) (fraud OR "identity verification" OR RegTech OR "financial crime" OR KYC OR AML) when:1d',
    '(acquires OR acquisition OR merger OR "to acquire" OR "takes stake") ("identity verification" OR "fraud prevention" OR "compliance software" OR RegTech OR "AML software") when:1d',
    '(earnings OR revenue OR "quarterly results" OR ARR OR IPO) (Jumio OR Onfido OR Sumsub OR Experian OR LexisNexis OR Mastercard OR Visa OR "Nice Actimize" OR Fiserv OR "Thomson Reuters" OR "Moody\'s") (fraud OR identity OR compliance OR "financial crime") when:1d',
    '("market size" OR "market report" OR forecast OR CAGR) (RegTech OR "identity verification" OR "fraud detection" OR AML) when:1d',
    # ---- new: regional + marketing stats ----
    '(Pakistan OR India OR Nigeria OR Saudi OR UAE OR Singapore OR Indonesia) (fintech OR "digital bank" OR e-KYC OR "central bank") (AML OR KYC OR fraud OR regulation) when:1d',
    '(whitepaper OR report OR survey OR "research finds") (fraud OR AML OR "identity verification" OR deepfake) (percent OR billion OR million) when:1d',
]

# (name, url, needs_keyword_filter)
# The first 9 are the original direct feeds; the rest are new. Broad feeds are keyword-filtered.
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
NO_SITE_FALLBACK_HOSTS = {"hnrss.org", "export.arxiv.org", "rss.arxiv.org"}

KEYWORDS = re.compile(
    r"\b(aml|anti-money|money laundering|laundering|sanction\w*|kyc|kyb|know your|fraud\w*|scam\w*|"
    r"identity|biometric\w*|deepfake\w*|liveness|compliance|regtech|financial crime|beneficial owner\w*|"
    r"terror\w* financ\w*|ofac|fincen|fatf|bribery|corruption|breach\w*|vulnerabilit\w*|ransomware|"
    r"phishing|authenticat\w*|fintech|crypto\w*|stablecoin\w*|hiring|layoffs?|talent|raises?|funding|"
    r"acquir\w*|acquisition|open[- ]source|payments?|bank\w*)\b",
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
# Fallback when the arXiv API blocks the runner: category RSS + keyword filter
ARXIV_RSS_FALLBACK = "https://rss.arxiv.org/atom/cs.CR+cs.LG+cs.CV+cs.CL+q-fin.RM+q-fin.GN"
ARXIV_KEYWORDS = re.compile(
    r"\b(money laundering|aml|fraud\w*|deepfake\w*|liveness|anti-spoofing|presentation attack\w*|"
    r"know your customer|kyc|synthetic identit\w*|transaction monitoring|financial crime|sanction\w*|"
    r"identity verification|face forgery|biometric\w*)\b",
    re.I,
)

PRODUCTS = ["AML Watcher", "Transaction Watcher", "The KYB", "Facia"]

# Each channel: Slack name, title, item types, and 3 content fields (key, emoji, label, schema hint)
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


def _schema_example() -> str:
    out: dict[str, Any] = {"market_pulse": "1 punchy sentence on today's biggest theme (max 25 words)"}
    for key, cfg in CHANNELS.items():
        item: dict[str, Any] = {
            "type": "|".join(cfg["types"]),
            "entity": "company, regulator, lab or theme",
            "product": "AML Watcher|Transaction Watcher|The KYB|Facia|All",
            "priority": "high|medium",
            "is_update": False,
            "headline": "max 12 words",
        }
        for fkey, _e, _l, desc in cfg["fields"]:
            item[fkey] = desc
        item["region"] = "Global|US|Europe|UK|GCC|Pakistan|South Asia|Asia-Pacific|Africa|LatAm"
        item["id"] = 12
        out[key] = [item]
    return json.dumps(out, indent=2, ensure_ascii=False)


# --------------------------------------------------------------------------- #
# Gemini prompt
# --------------------------------------------------------------------------- #
def build_system_prompt() -> str:
    guides = "\n".join(f"- {k}: {c['guide']}" for k, c in CHANNELS.items())
    empty = {"market_pulse": "", **{k: [] for k in CHANNELS}}
    return f"""You are the Chief Product & Competitive Intelligence Analyst for our 4 internal RegTech products:
- AML Watcher (sanctions, PEP, adverse media screening)
- Transaction Watcher (real-time transaction monitoring and fraud)
- The KYB (business verification & UBO discovery)
- Facia (biometric liveness & deepfake detection)

Mission: from the last 24 hours of source items, extract everything useful and split it across 7 internal Slack channels: {", ".join(CHANNELS)}. Each team must be able to act on the digest without opening a single link.

Rules:
- Never report news about our own 4 products.
- Ignore SEO blogs, listicles, old news and duplicates. Never invent facts, numbers, people or names. Name a person only when the source item names them. Use only details that appear in the source line (title, snippet, date, domain).
- Surface BOTH known rivals and newly discovered or unlisted companies, startups, labs and open-source projects.
- When several items cover the same story, merge them into one item and use the best source id (prefer official, regulator and primary sources).
- ZERO-CLICK RULE: make every item self-contained and information-rich. Pack in every concrete detail the source gives: exact numbers, funding/fine amounts, valuations, investors, deadlines, jurisdictions, names, product names, technical mechanics. Use the full word allowance of each field; do not write vague one-liners. Where the source is thin, state only what it supports and still make the action field concrete.
- Coverage: the input has hundreds of items. Aim for 6-{MAX_PER_CHANNEL} items per channel whenever the input supports it, best first. Return fewer only when the input truly has nothing relevant for that channel.
- The same story may appear in several channels only if each channel gets a genuinely different angle.
- is_update is true only for a new development on a tracked or ongoing story (items marked [UPDATE]).
- id is the number from the [#id] of the source item. Never write URLs.
- Write everything in English only. Respect the max word hints.

Channel guide:
{guides}

Output ONLY valid JSON (no markdown fences) with exactly this schema:
{_schema_example()}
If nothing is relevant, return {json.dumps(empty)}"""


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def log(msg: str) -> None:
    print(msg, flush=True)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def load_state() -> dict[str, Any]:
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError) as exc:
        log(f"WARN: could not read state.json ({exc}); starting empty")
        state = {}
    state.setdefault("seen_urls", [])
    state.setdefault("watchlist", [])
    return state


def save_state(state: dict[str, Any]) -> None:
    state["seen_urls"] = state["seen_urls"][-MAX_SEEN:]
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def strip_html(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def entry_datetime(entry: Any) -> datetime | None:
    for key in ("published_parsed", "updated_parsed"):
        parsed = entry.get(key)
        if parsed:
            try:
                return datetime.fromtimestamp(calendar.timegm(parsed), tz=timezone.utc)
            except (OverflowError, ValueError):
                pass
    for key in ("published", "updated"):
        raw = entry.get(key)
        if raw:
            try:
                dt = dateparser.parse(raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.astimezone(timezone.utc)
            except (ValueError, OverflowError):
                pass
    return None


def entry_text(entry: Any) -> str:
    """Longest useful body text: full content:encoded if present, else summary."""
    best = ""
    for c in entry.get("content") or []:
        best = max(best, c.get("value") or "", key=len)
    best = max(best, entry.get("summary") or entry.get("description") or "", key=len)
    return strip_html(best)


def fetch_feed(
    url: str,
    retries: int = 2,
    snippet_chars: int = GN_SNIPPET_CHARS,
    headers: dict[str, str] | None = None,
    timeout: int = 30,
) -> list[dict[str, Any]] | None:
    """Download one RSS/Atom feed. Returns entries, [] if empty, or None if the download failed."""
    for attempt in range(retries + 1):
        try:
            resp = requests.get(url, headers=headers or BROWSER_HEADERS, timeout=timeout)
            resp.raise_for_status()
            parsed = feedparser.parse(resp.content)
            out = []
            for e in parsed.entries:
                link = (e.get("link") or "").strip()
                title = strip_html(e.get("title") or "")
                if not link or not title:
                    continue
                snippet = entry_text(e)
                if snippet.lower().startswith(title.lower()[:30]):
                    snippet = ""  # Google News repeats the title as its summary
                out.append({"title": title, "link": link, "dt": entry_datetime(e), "snippet": snippet[:snippet_chars]})
            return out
        except Exception as exc:  # noqa: BLE001 - one bad feed must not kill the run
            if attempt == retries:
                log(f"WARN: feed failed ({type(exc).__name__}: {str(exc)[:120]}) {url[:100]}")
            else:
                time.sleep(2 * (attempt + 1))
    return None


def make_item(raw: dict[str, Any], origin: str, **extra: Any) -> dict[str, Any]:
    item = {
        "title": raw["title"],
        "link": raw["link"],
        "dt": raw["dt"],
        "snippet": raw["snippet"],
        "origin": origin,
        "is_update": False,
        "source": "Google News",
    }
    item.update(extra)
    return item


# --------------------------------------------------------------------------- #
# Collection
# --------------------------------------------------------------------------- #
def fetch_direct(feed: tuple[str, str, bool]) -> tuple[str, list[dict[str, Any]]]:
    name, url, filtered = feed
    host = (urllib.parse.urlparse(url).hostname or "").removeprefix("www.")
    entries = fetch_feed(url, snippet_chars=DIRECT_SNIPPET_CHARS, timeout=40)
    source = name
    if entries is None and host not in NO_SITE_FALLBACK_HOSTS:
        # Blocked or down: recover the same site through Google News instead
        entries = fetch_feed(GN_BASE + urllib.parse.quote(f"site:{host} when:1d"))
        source = f"{name} (via Google News)"
        filtered = False
        if entries:
            log(f"Recovered {name} through Google News ({len(entries)} entries)")
    entries = entries or []
    if filtered:
        entries = [e for e in entries if KEYWORDS.search(f"{e['title']} {e['snippet']}")]
    return source, entries


def collect_arxiv() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    api_ok = True
    for q in ARXIV_QUERIES:
        entries = fetch_feed(ARXIV_BASE + urllib.parse.quote(q), retries=1,
                             snippet_chars=DIRECT_SNIPPET_CHARS, headers=ARXIV_HEADERS)
        if entries is None:
            api_ok = False
            break  # API is blocking us; skip the remaining queries and use the RSS fallback
        items += [make_item(e, "landscape", source="arXiv") for e in entries]
        time.sleep(3)  # arXiv asks for polite access
    if not api_ok:
        log("arXiv API unavailable, falling back to arXiv category RSS with keyword filter")
        entries = fetch_feed(ARXIV_RSS_FALLBACK, retries=1, snippet_chars=DIRECT_SNIPPET_CHARS,
                             headers=ARXIV_HEADERS) or []
        items += [make_item(e, "landscape", source="arXiv RSS") for e in entries
                  if ARXIV_KEYWORDS.search(f"{e['title']} {e['snippet']}")]
    log(f"arXiv: {len(items)} raw entries")
    return items


def collect_landscape() -> list[dict[str, Any]]:
    """Google News queries + direct/official feeds + arXiv."""
    gn_urls = [GN_BASE + urllib.parse.quote(q) for q in GN_QUERIES]
    items: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=10) as pool:
        gn_results = list(pool.map(fetch_feed, gn_urls))
        direct_results = list(pool.map(fetch_direct, DIRECT_FEEDS))
    for entries in gn_results:
        items += [make_item(e, "landscape", source="Google News") for e in (entries or [])]
    for source, entries in direct_results:
        items += [make_item(e, "landscape", source=source) for e in entries]
    log(f"Landscape: {len(GN_QUERIES)} Google News queries + {len(DIRECT_FEEDS)} direct feeds, {len(items)} raw entries")
    return items + collect_arxiv()


_STOP = {"the", "and", "for", "with", "of", "in", "on", "to", "a", "an"}


def topic_relevant(topic: str, title: str) -> bool:
    """Title must really mention the watched topic (ported from n8n)."""
    words = [w for w in re.split(r"[^a-z0-9]+", topic.lower()) if len(w) >= 2 and w not in _STOP]
    if not words:
        return False
    t = title.lower()
    hits = sum(1 for w in words if w[:5] in t)
    need = len(words) if len(words) <= 2 else -(-len(words) * 6 // 10)  # ceil(0.6 * n)
    return hits >= need


def collect_watchlist(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Flag new URLs on tracked stories as [UPDATE] and update the watchlist rows."""
    rows = [r for r in state["watchlist"] if r.get("topic")]
    if not rows:
        return []
    urls = [GN_BASE + urllib.parse.quote(f"{r['topic']} when:1d") for r in rows]
    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(fetch_feed, urls))

    updates: list[dict[str, Any]] = []
    for row, entries in zip(rows, results):
        topic = row["topic"]
        entries = [e for e in (entries or []) if e["dt"] and topic_relevant(topic, e["title"])]
        if not entries:
            continue
        entries.sort(key=lambda e: e["dt"], reverse=True)
        newest = entries[0]
        seen = row.get("last_seen_url", "")
        if newest["link"] == seen:
            continue
        for e in [x for x in entries if x["link"] != seen][:3]:
            raw = dict(e)
            raw["title"] = f"[UPDATE] {topic}: {e['title']}"
            updates.append(make_item(raw, "watchlist", topic=topic, is_update=True, source="Watchlist"))
        row["last_seen_url"] = newest["link"]
        row["last_updated"] = now_utc().isoformat(timespec="seconds")
    log(f"Watchlist: {len(rows)} topics checked, {len(updates)} [UPDATE] items")
    return updates


def build_items(state: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Collect, filter by age, dedupe, rank, cap and number the items."""
    watch = collect_watchlist(state)
    landscape = collect_landscape()
    now = now_utc()
    seen = set(state["seen_urls"])

    fresh: list[dict[str, Any]] = []
    dupes: set[str] = set()
    # watchlist first so that [UPDATE] flags win when a URL shows up twice
    for it in watch + landscape:
        link, dt = it["link"], it["dt"]
        if not dt:
            continue
        window = ARXIV_WINDOW_H if "arxiv.org" in link else NEWS_WINDOW_H
        age_h = (now - dt).total_seconds() / 3600
        if age_h > window or age_h < -2:
            continue
        if link in dupes or link in seen:
            continue
        dupes.add(link)
        fresh.append(it)

    def rank(it: dict[str, Any]) -> tuple[int, float]:
        # updates first, then feeds with real article text, then Google News; newest first
        tier = 0 if it["is_update"] else (2 if it["source"] == "Google News" else 1)
        return tier, -it["dt"].timestamp()

    fresh.sort(key=rank)
    fresh = fresh[:MAX_ITEMS]

    id_map: dict[str, str] = {}
    for idx, it in enumerate(fresh, start=1):
        it["id"] = idx
        id_map[str(idx)] = it["link"]
    log(f"Fresh items after age filter/dedupe/cap: {len(fresh)}")
    return fresh, id_map


def items_to_prompt(items: list[dict[str, Any]], today: str) -> str:
    lines = []
    for it in items:
        host = (urllib.parse.urlparse(it["link"]).hostname or "").removeprefix("www.")
        line = f"[#{it['id']}] {it['title']} | {it['dt'].isoformat(timespec='minutes')} | {host}"
        if it["snippet"]:
            line += f" | {it['snippet']}"
        lines.append(line)
    updates = sum(1 for i in items if i["is_update"])
    return (
        f"Today is {today} (Asia/Karachi). Below are {len(items)} fresh source items "
        f"({updates} are [UPDATE] items on tracked watchlist stories).\n"
        "Each line: [#id] title | published date | source domain | snippet.\n\n"
        + "\n".join(lines)
        + "\n\nReturn ONLY the JSON object. No markdown, no code fences, no text before or after it."
    )


# --------------------------------------------------------------------------- #
# Gemini
# --------------------------------------------------------------------------- #
def repair_truncated_json(text: str) -> str:
    """Cut a truncated JSON document back to its last complete value and close open brackets."""
    stack: list[str] = []
    in_str = esc = False
    last_idx, last_stack = -1, []
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append(ch)
        elif ch in "}]":
            if stack:
                stack.pop()
            last_idx, last_stack = i, list(stack)
    if last_idx < 0:
        raise ValueError("no complete JSON value to salvage")
    closers = "".join("}" if c == "{" else "]" for c in reversed(last_stack))
    return text[: last_idx + 1] + closers


def parse_json_loose(raw: str) -> dict[str, Any]:
    cleaned = re.sub(r"```(?:json)?", "", raw or "", flags=re.I).strip()
    start = cleaned.find("{")
    if start < 0:
        raise ValueError("no JSON object in model output")
    cleaned = cleaned[start:]
    end = cleaned.rfind("}")
    try:
        data = json.loads(cleaned[: end + 1])
    except json.JSONDecodeError:
        log("WARN: model JSON was malformed or truncated; salvaging complete items")
        data = json.loads(repair_truncated_json(cleaned))
    if not isinstance(data, dict):
        raise ValueError("model output is not a JSON object")
    return data


def analyze(prompt: str) -> dict[str, Any]:
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    config = types.GenerateContentConfig(
        system_instruction=build_system_prompt(),
        temperature=0.2,
        max_output_tokens=GEMINI_MAX_OUTPUT,
        response_mime_type="application/json",
    )
    # (model, seconds to wait after a failure) - give the primary model several chances before the lite fallback
    plan = [
        (GEMINI_MODEL, 10), (GEMINI_MODEL, 20), (GEMINI_MODEL, 40), (GEMINI_MODEL, 60),
        (GEMINI_FALLBACK_MODEL, 10), (GEMINI_FALLBACK_MODEL, 20),
    ]
    last_err: Exception | None = None
    for attempt, (model, wait) in enumerate(plan, start=1):
        try:
            log(f"Gemini call {attempt}/{len(plan)} with {model}")
            resp = client.models.generate_content(model=model, contents=prompt, config=config)
            data = parse_json_loose(resp.text or "")
            log(f"Gemini OK with {model}")
            return data
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            log(f"WARN: Gemini attempt {attempt} failed: {type(exc).__name__}: {str(exc)[:200]}")
            if attempt < len(plan):
                time.sleep(wait)
    raise RuntimeError(f"Gemini failed after {len(plan)} attempts: {last_err}")


# --------------------------------------------------------------------------- #
# Slack Block Kit
# --------------------------------------------------------------------------- #
PRIO = {"high": "🔴", "medium": "🟡"}
PRODUCT_EMOJI = {
    "AML Watcher": "🛡️",
    "Transaction Watcher": "💸",
    "The KYB": "🏢",
    "Facia": "🧬",
    "All": "🌐",
}


def esc(text: Any) -> str:
    return str(text if text is not None else "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def clip(text: Any, limit: int) -> str:
    text = str(text if text is not None else "")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def link_for(item_id: Any, id_map: dict[str, str]) -> str:
    url = id_map.get(str(item_id))
    if not url:
        return ""
    safe = url.replace("|", "%7C").replace("<", "%3C").replace(">", "%3E")
    return f"<{safe}|Source →>"


def section(text: str) -> dict[str, Any]:
    return {"type": "section", "text": {"type": "mrkdwn", "text": clip(text, MAX_SECTION_CHARS)}}


def context(text: str) -> dict[str, Any]:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": clip(text, MAX_SECTION_CHARS)}]}


def header(text: str) -> dict[str, Any]:
    return {"type": "header", "text": {"type": "plain_text", "text": clip(text, 149), "emoji": True}}


def prod_label(product: Any) -> str:
    product = product if product in PRODUCT_EMOJI else "All"
    return f"{PRODUCT_EMOJI[product]} {product}"


def item_blocks(channel: str, it: dict[str, Any], id_map: dict[str, str]) -> list[dict[str, Any]]:
    """Two blocks per item: a self-contained section + a context line."""
    cfg = CHANNELS[channel]
    lines = [
        f"{PRIO.get(it.get('priority'), '🟡')} *{esc(it.get('entity'))}*  —  *{esc(it.get('headline'))}*"
        + ("  `UPDATE`" if it.get("is_update") else "")
    ]
    fields = cfg["fields"]
    for idx, (fkey, emoji, label, _desc) in enumerate(fields):
        val = it.get(fkey)
        if not val:
            continue
        prefix = ">" if idx == len(fields) - 1 else ""
        lines.append(f"{prefix}{emoji} *{label}:* {esc(val)}")

    meta = [cfg["types"].get(it.get("type"), "📌 Intel"), prod_label(it.get("product")),
            f"🌍 {esc(it.get('region') or 'Global')}"]
    link = link_for(it.get("id"), id_map)
    if link:
        meta.append(link)
    return [section("\n".join(lines)), context("  ·  ".join(meta))]


def build_messages(
    channel: str, items: list[dict[str, Any]], pulse: str, today: str, scanned: int, id_map: dict[str, str]
) -> list[dict[str, Any]]:
    """Return one or more Slack payloads (blocks + fallback text) for a channel."""
    title = CHANNELS[channel]["title"]
    footer = context(
        f"🤖 RegTech Intel · {scanned} stories scanned · 🔴 high 🟡 medium · AI-generated, verify before acting"
    )
    opening = [header(f"{title} · {today}")]
    if pulse:
        opening.append(section(f">🌡️ *Market pulse:* {esc(pulse)}"))

    # pack whole items (never split inside an item); reserve room for part marker + footer
    budget = MAX_BLOCKS - 2
    packs: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = list(opening)
    for it in items:
        blocks = item_blocks(channel, it, id_map)
        if cur and len(cur) + len(blocks) > budget:
            packs.append(cur)
            cur = [header(f"{title} · {today} · contd.")]
        cur += blocks
    packs.append(cur)

    n = len(packs)
    messages = []
    for i, blocks in enumerate(packs, start=1):
        blocks = list(blocks)
        if n > 1:
            blocks.insert(0, context(f"(part {i}/{n})"))
        if i == n:
            blocks.append(footer)
        suffix = f" (part {i}/{n})" if n > 1 else ""
        messages.append({"text": f"{title} · {today}{suffix}", "blocks": blocks})
    return messages


def clean_items(raw: Any, channel: str) -> list[dict[str, Any]]:
    first_field = CHANNELS[channel]["fields"][0][0]
    items = [
        x for x in (raw if isinstance(raw, list) else [])
        if isinstance(x, dict) and x.get("headline") and x.get(first_field)
    ]
    items.sort(key=lambda x: x.get("priority") != "high")  # stable: high first
    return items[:MAX_PER_CHANNEL]


# --------------------------------------------------------------------------- #
# Slack delivery
# --------------------------------------------------------------------------- #
def slack_call(method: str, token: str, *, payload: dict[str, Any] | None = None,
               params: dict[str, Any] | None = None) -> dict[str, Any]:
    url = f"https://slack.com/api/{method}"
    headers = {"Authorization": f"Bearer {token}"}
    for _ in range(4):
        if payload is not None:
            resp = requests.post(url, headers={**headers, "Content-Type": "application/json; charset=utf-8"},
                                 json=payload, timeout=30)
        else:
            resp = requests.get(url, headers=headers, params=params, timeout=30)
        if resp.status_code == 429:
            wait = int(resp.headers.get("Retry-After", "5"))
            log(f"Slack rate limited, sleeping {wait}s")
            time.sleep(wait + 1)
            continue
        resp.raise_for_status()
        return resp.json()
    return {"ok": False, "error": "rate_limited"}


def resolve_channels(token: str) -> dict[str, str]:
    """Map channel names (or env overrides) to IDs. Channels that cannot be found are skipped with a warning."""
    wanted = {key: os.environ.get(cfg["env"], cfg["default"]).lstrip("#") for key, cfg in CHANNELS.items()}
    resolved: dict[str, str] = {}
    for key, val in wanted.items():  # anything that already looks like an ID is used as-is
        if re.fullmatch(r"[CG][A-Z0-9]{8,}", val):
            resolved[key] = val
    if len(resolved) == len(wanted):
        return resolved

    by_name: dict[str, str] = {}
    cursor = ""
    while True:
        params = {"types": "public_channel,private_channel", "exclude_archived": "true", "limit": 1000}
        if cursor:
            params["cursor"] = cursor
        data = slack_call("conversations.list", token, params=params)
        if not data.get("ok"):
            raise RuntimeError(f"Slack conversations.list failed: {data.get('error')}")
        for ch in data.get("channels", []):
            by_name[ch["name"]] = ch["id"]
        cursor = (data.get("response_metadata") or {}).get("next_cursor", "")
        if not cursor:
            break
    for key, val in wanted.items():
        if key in resolved:
            continue
        if val in by_name:
            resolved[key] = by_name[val]
        else:
            log(f"ERROR: Slack channel '#{val}' not found. Create it and run /invite @YourBotName there.")
    return resolved


def post_message(token: str, channel_id: str, message: dict[str, Any]) -> bool:
    payload = {
        "channel": channel_id,
        "text": message["text"],
        "blocks": message["blocks"],
        "unfurl_links": False,
        "unfurl_media": False,
    }  # no thread_ts: every message is a top-level post
    data = slack_call("chat.postMessage", token, payload=payload)
    if not data.get("ok"):
        err = data.get("error")
        hint = " (run /invite @YourBotName in that channel)" if err in {"not_in_channel", "channel_not_found"} else ""
        log(f"ERROR: chat.postMessage failed for {channel_id}: {err}{hint} {data.get('response_metadata', '')}")
        return False
    return True


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main() -> int:
    for var in ("GEMINI_API_KEY", "SLACK_BOT_TOKEN"):
        if not os.environ.get(var):
            log(f"ERROR: missing environment variable {var}")
            return 1
    token = os.environ["SLACK_BOT_TOKEN"]

    state = load_state()
    items, id_map = build_items(state)
    if not items:
        log("No fresh items today. Nothing to analyze or post. Exiting cleanly.")
        return 0

    today = datetime.now(TZ).strftime("%d %b %Y").lstrip("0")
    data = analyze(items_to_prompt(items, today))

    pulse = str(data.get("market_pulse") or "").strip()
    per_channel = {key: clean_items(data.get(key), key) for key in CHANNELS}
    log("Gemini items: " + ", ".join(f"{k}={len(v)}" for k, v in per_channel.items()))

    new_urls = [it["link"] for it in items]

    if not any(per_channel.values()):
        log("Gemini found nothing relevant for any channel. Marking items as seen and exiting.")
        state["seen_urls"] += new_urls
        save_state(state)
        return 0

    channel_ids = resolve_channels(token)

    sent, failed = 0, 0
    for key, chan_items in per_channel.items():
        if not chan_items:
            log(f"#{key}: nothing to post, skipping")
            continue
        if key not in channel_ids:
            log(f"#{key}: channel not found, skipping {len(chan_items)} items")
            failed += 1
            continue
        for message in build_messages(key, chan_items, pulse, today, len(items), id_map):
            if post_message(token, channel_ids[key], message):
                sent += 1
                log(f"Posted to #{key} ({len(message['blocks'])} blocks)")
            else:
                failed += 1
            time.sleep(1)

    if sent:
        state["seen_urls"] += new_urls
        save_state(state)
        log(f"State saved ({len(state['seen_urls'])} seen URLs).")
    else:
        log("No Slack message was delivered; state.json left unchanged so tomorrow can retry.")

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
