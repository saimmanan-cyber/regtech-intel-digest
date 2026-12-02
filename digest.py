#!/usr/bin/env python3
"""Daily RegTech competitor intel -> 3 Slack channels (#sales, #product, #marketing).

Ported from the n8n workflow "Daily RegTech Competitor Intel to Slack".
Runs on GitHub Actions (Python 3.13). Required env vars:
    GEMINI_API_KEY, SLACK_BOT_TOKEN
Optional env vars:
    GEMINI_MODEL           primary model   (default: gemini-3.8-flash)
    GEMINI_FALLBACK_MODEL  fallback model  (default: gemini-3.5-flash-lite)
    SLACK_CHANNEL_SALES / SLACK_CHANNEL_PRODUCT / SLACK_CHANNEL_MARKETING
                           channel names or IDs (defaults: sales, product, marketing)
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

MAX_ITEMS = 400
MAX_SEEN = 1000
NEWS_WINDOW_H = 24
ARXIV_WINDOW_H = 72
MAX_PER_CHANNEL = 8
MAX_BLOCKS = 45
MAX_SECTION_CHARS = 2900
SNIPPET_CHARS = 300

UA = "Mozilla/5.0 (compatible; RegTechIntelBot/1.0; +https://github.com)"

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
    '("synthetic identity" OR "injection attack" OR "account takeover" OR "authorised push payment" OR "scam" ) (bank OR fintech) (AI OR deepfake) when:1d',
    '(launches OR unveils OR introduces OR "rolls out" OR debuts) (AML OR KYC OR KYB OR "transaction monitoring" OR "fraud detection" OR "identity verification" OR "deepfake detection" OR "sanctions screening") when:1d',
    '("AI agent" OR "agentic AI" OR copilot) (compliance OR AML OR KYC OR "financial crime" OR fraud OR investigations) when:1d',
    '(founder OR CEO OR CTO OR "chief product officer" OR "head of financial crime" OR researcher) (AML OR RegTech OR "financial crime" OR KYC OR deepfake) (builds OR launches OR "new feature" OR interview OR patent) when:1d',
    '(patent OR "patent granted" OR "new technique") (fraud OR AML OR biometric OR liveness OR KYC OR "identity verification") when:1d',
    '(partners OR partnership OR integrates OR integration OR marketplace) (KYC OR AML OR KYB OR "fraud prevention" OR "identity verification") when:1d',
    '(startup OR stealth OR accelerator OR "Y Combinator" OR "demo day") (RegTech OR "financial crime" OR KYC OR fraud OR identity) when:1d',
]

DIRECT_FEEDS = [
    ("Finextra", "https://www.finextra.com/rss/headlines.aspx"),
    ("Biometric Update", "https://www.biometricupdate.com/feed"),
    ("FinTech Futures", "https://www.fintechfutures.com/feed/"),
    ("RegTech Analyst", "https://www.regtechanalyst.com/feed/"),
    ("FinTech Global", "https://fintech.global/feed/"),
    ("TechCrunch Fintech", "https://techcrunch.com/category/fintech/feed/"),
    ("Hacker News", "https://hnrss.org/newest?q=KYC"),
    ("Hacker News", "https://hnrss.org/newest?q=fraud+detection"),
    ("Hacker News", "https://hnrss.org/newest?q=deepfake"),
]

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

PRODUCTS = ["AML Watcher", "Transaction Watcher", "The KYB", "Facia"]

CHANNELS = {
    "sales": {
        "env": "SLACK_CHANNEL_SALES",
        "default": "sales",
        "title": "💼 Sales Intel",
    },
    "product": {
        "env": "SLACK_CHANNEL_PRODUCT",
        "default": "product",
        "title": "🛠️ Product & Tech Intel",
    },
    "marketing": {
        "env": "SLACK_CHANNEL_MARKETING",
        "default": "marketing",
        "title": "📣 Marketing & Positioning Intel",
    },
}

# --------------------------------------------------------------------------- #
# Gemini prompt
# --------------------------------------------------------------------------- #
SYSTEM_PROMPT = """You are the Chief Product & Competitive Intelligence Analyst for our 4 internal RegTech products:
- AML Watcher (sanctions, PEP, adverse media screening)
- Transaction Watcher (real-time transaction monitoring and fraud)
- The KYB (business verification & UBO discovery)
- Facia (biometric liveness & deepfake detection)

Mission: from the last 24 hours of source items, find competitor moves, new products and features anywhere in the AML, fraud, KYC/KYB, identity and regulatory ecosystem, funding and M&A, regulatory shifts, research, and concrete ways we can sell, build and market. Then split the intel across three internal Slack channels: sales, product, marketing.

Rules:
- Never report news about our own 4 products.
- Ignore SEO blogs, listicles, old news and duplicates. Include only new items. Never invent facts, numbers, people or names. Name a person only when the source item names them.
- Surface BOTH known rivals and newly discovered or unlisted companies, startups, labs and open-source projects. arXiv papers go in the product channel as type "research".
- When several items cover the same story, merge them into one item and use the best source id.
- ZERO-CLICK RULE: every item must be completely self-contained. Include the exact numbers, funding or fine amounts, deadlines, jurisdictions, product names or technical mechanics from the source, so the reader never needs to open the link. If the source gives no concrete number or mechanic, skip the item.
- Quality over quantity: at most 8 items per channel, only high-signal items, best first. Return fewer (or an empty array) when little is relevant. The same story may appear in more than one channel only if each channel gets a genuinely different angle.
- is_update is true only for a new development on a tracked or ongoing story (items marked [UPDATE]).
- id is the number from the [#id] of the source item. Never write URLs.
- Write everything in English only. Respect every max word/length hint in the schema.

Channel guide:
- sales: type prospect (a company that just raised money, expanded, got fined or launched something and needs our products), battlecard (a competitor move we must counter in deals), regulatory_urgency (a rule, deadline or enforcement action that creates buying urgency). talk_track is the exact pitch angle or counter, one sentence.
- product: type competitor_feature, new_tech, regulatory_spec, research. build_spec is a concrete feature, rule or integration to build for a named product.
- marketing: type positioning, campaign_hook, trend, competitor_messaging. content_idea is a specific LinkedIn post, blog, comparison page or webinar hook.

Output ONLY valid JSON (no markdown fences) with exactly this schema:
{
  "market_pulse": "1 punchy sentence on today's biggest theme (max 25 words)",
  "sales": [
    {
      "type": "prospect|battlecard|regulatory_urgency",
      "entity": "company or regulator name",
      "product": "AML Watcher|Transaction Watcher|The KYB|Facia|All",
      "priority": "high|medium",
      "is_update": false,
      "headline": "max 10 words",
      "key_fact": "exact numbers/funding/fine/deadline/move (max 22 words)",
      "talk_track": "exact pitch angle or battlecard counter (max 20 words)",
      "region": "Global|US|Europe|UK|GCC|Pakistan|South Asia|Asia-Pacific|Africa|LatAm",
      "id": 12
    }
  ],
  "product": [
    {
      "type": "competitor_feature|new_tech|regulatory_spec|research",
      "entity": "company, startup, lab, or regulator name",
      "product": "AML Watcher|Transaction Watcher|The KYB|Facia|All",
      "priority": "high|medium",
      "is_update": false,
      "headline": "max 10 words",
      "whats_new": "exact technical capability, API, rule, or paper finding (max 22 words)",
      "build_spec": "concrete feature, rule, or integration to build (max 20 words)",
      "id": 12
    }
  ],
  "marketing": [
    {
      "type": "positioning|campaign_hook|trend|competitor_messaging",
      "entity": "company, regulator, or industry theme",
      "product": "AML Watcher|Transaction Watcher|The KYB|Facia|All",
      "priority": "high|medium",
      "is_update": false,
      "headline": "max 10 words",
      "the_angle": "why buyers care right now with concrete stat/event (max 22 words)",
      "content_idea": "specific LinkedIn post, blog, comparison page, or webinar hook (max 20 words)",
      "id": 12
    }
  ]
}
If nothing is relevant, return {"market_pulse":"","sales":[],"product":[],"marketing":[]}"""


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


def fetch_feed(url: str, retries: int = 2) -> list[dict[str, Any]]:
    """Download one RSS/Atom feed and return normalized entries."""
    for attempt in range(retries + 1):
        try:
            resp = requests.get(url, headers={"User-Agent": UA}, timeout=30)
            resp.raise_for_status()
            parsed = feedparser.parse(resp.content)
            out = []
            for e in parsed.entries:
                link = (e.get("link") or "").strip()
                title = strip_html(e.get("title") or "")
                if not link or not title:
                    continue
                dt = entry_datetime(e)
                out.append(
                    {
                        "title": title,
                        "link": link,
                        "dt": dt,
                        "snippet": strip_html(e.get("summary") or e.get("description") or "")[:SNIPPET_CHARS],
                    }
                )
            return out
        except Exception as exc:  # noqa: BLE001 - one bad feed must not kill the run
            if attempt == retries:
                log(f"WARN: feed failed ({type(exc).__name__}: {exc}) {url[:110]}")
            else:
                time.sleep(2 * (attempt + 1))
    return []


def make_item(raw: dict[str, Any], origin: str, **extra: Any) -> dict[str, Any]:
    item = {
        "title": raw["title"],
        "link": raw["link"],
        "dt": raw["dt"],
        "snippet": raw["snippet"],
        "origin": origin,
        "is_update": False,
    }
    item.update(extra)
    return item


# --------------------------------------------------------------------------- #
# Collection
# --------------------------------------------------------------------------- #
def collect_landscape() -> list[dict[str, Any]]:
    """18 Google News queries + 9 direct feeds + 6 arXiv queries."""
    jobs = [("Google News", GN_BASE + urllib.parse.quote(q)) for q in GN_QUERIES]
    jobs += [(name, url) for name, url in DIRECT_FEEDS]

    items: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda j: fetch_feed(j[1]), jobs))
    for (source, _), entries in zip(jobs, results):
        items += [make_item(e, "landscape", source=source) for e in entries]
    log(f"Landscape feeds: {len(jobs)} fetched, {len(items)} raw entries")

    # arXiv asks for polite, sequential access
    arxiv_count = 0
    for q in ARXIV_QUERIES:
        entries = fetch_feed(ARXIV_BASE + urllib.parse.quote(q))
        items += [make_item(e, "landscape", source="arXiv") for e in entries]
        arxiv_count += len(entries)
        time.sleep(3)
    log(f"arXiv: {len(ARXIV_QUERIES)} queries, {arxiv_count} raw entries")
    return items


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
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(fetch_feed, urls))

    updates: list[dict[str, Any]] = []
    for row, entries in zip(rows, results):
        topic = row["topic"]
        entries = [e for e in entries if e["dt"] and topic_relevant(topic, e["title"])]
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
    """Collect, filter by age, dedupe, cap and number the items."""
    watch = collect_watchlist(state)
    landscape = collect_landscape()
    now = now_utc()
    seen = set(state["seen_urls"])

    fresh: list[dict[str, Any]] = []
    dupes: set[str] = set()
    # watchlist first so that [UPDATE] flags win when a URL shows up twice
    for it in watch + landscape:
        link = it["link"]
        dt = it["dt"]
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

    fresh.sort(key=lambda x: not x["is_update"])  # stable: updates first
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
        host = urllib.parse.urlparse(it["link"]).hostname or ""
        host = host.removeprefix("www.")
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
def parse_json_loose(raw: str) -> dict[str, Any]:
    cleaned = re.sub(r"```(?:json)?", "", raw or "", flags=re.I).strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start >= 0 and end > start:
        cleaned = cleaned[start : end + 1]
    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("model output is not a JSON object")
    return data


def analyze(prompt: str) -> dict[str, Any]:
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_PROMPT,
        temperature=0.2,
        max_output_tokens=16384,
        response_mime_type="application/json",
    )
    models = [GEMINI_MODEL, GEMINI_MODEL, GEMINI_FALLBACK_MODEL, GEMINI_FALLBACK_MODEL]
    last_err: Exception | None = None
    for attempt, model in enumerate(models, start=1):
        try:
            log(f"Gemini call {attempt}/{len(models)} with {model}")
            resp = client.models.generate_content(model=model, contents=prompt, config=config)
            return parse_json_loose(resp.text or "")
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            log(f"WARN: Gemini attempt {attempt} failed: {type(exc).__name__}: {exc}")
            time.sleep(5 * attempt)
    raise RuntimeError(f"Gemini failed after {len(models)} attempts: {last_err}")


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
TYPE_LABEL = {
    "prospect": "🎯 Prospect",
    "battlecard": "⚔️ Battlecard",
    "regulatory_urgency": "⏰ Regulatory urgency",
    "competitor_feature": "🆚 Competitor feature",
    "new_tech": "🧪 New tech",
    "regulatory_spec": "⚖️ Regulatory spec",
    "research": "🔬 Research",
    "positioning": "🧭 Positioning",
    "campaign_hook": "🪝 Campaign hook",
    "trend": "📈 Trend",
    "competitor_messaging": "🗣️ Competitor messaging",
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
    head = (
        f"{PRIO.get(it.get('priority'), '🟡')} *{esc(it.get('entity'))}*  —  *{esc(it.get('headline'))}*"
        + ("  `UPDATE`" if it.get("is_update") else "")
    )
    if channel == "sales":
        body = f"{head}\n📌 {esc(it.get('key_fact'))}\n>🎯 *Talk track:* {esc(it.get('talk_track'))}"
    elif channel == "product":
        body = f"{head}\n✨ *What's new:* {esc(it.get('whats_new'))}\n>🛠️ *Build:* {esc(it.get('build_spec'))}"
    else:
        body = f"{head}\n📣 *Angle:* {esc(it.get('the_angle'))}\n>✍️ *Content idea:* {esc(it.get('content_idea'))}"

    meta = [TYPE_LABEL.get(it.get("type"), "📌 Intel"), prod_label(it.get("product"))]
    if channel == "sales":
        meta.append(f"🌍 {esc(it.get('region') or 'Global')}")
    link = link_for(it.get("id"), id_map)
    if link:
        meta.append(link)
    return [section(body), context("  ·  ".join(meta))]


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
    items = [x for x in (raw if isinstance(raw, list) else []) if isinstance(x, dict) and x.get("headline")]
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
    """Map #sales/#product/#marketing (or env overrides) to channel IDs."""
    wanted = {key: os.environ.get(cfg["env"], cfg["default"]).lstrip("#") for key, cfg in CHANNELS.items()}
    resolved: dict[str, str] = {}
    # Anything that already looks like an ID (C... / G...) is used as-is.
    for key, val in wanted.items():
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
        if val not in by_name:
            raise RuntimeError(
                f"Slack channel '#{val}' not found. Create it, run /invite @YourBotName there, "
                "and make sure the bot has the channels:read and groups:read scopes."
            )
        resolved[key] = by_name[val]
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
