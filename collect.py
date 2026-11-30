#!/usr/bin/env python3
"""
Story collector for Richard's weekly paper.

Runs on GitHub every two hours. Each run it:
  1. reads every source in sources.json (politely: honest User-Agent, robots.txt respected),
  2. keeps only each story's headline, short summary, link and date,
  3. drops opinion pieces, live blogs, videos, sport/entertainment (general news only)
     and anything older than a week,
  4. saves the week's stories to data/stories.json,
  5. writes digest.md: a compact, de-duplicated list of the week's candidate stories,
     grouped by section, which Claude reads to write each edition,
  6. once a day, saves daily closing prices for Richard's holdings (sources.json "holdings")
     to data/prices.json, for the paper's Personal Finance section.

Uses only Python's standard library, so nothing needs installing.
"""

import datetime as dt
import hashlib
import html
import json
import os
import re
import time
import unicodedata
import urllib.error
import urllib.request
import urllib.robotparser
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

try:
    from zoneinfo import ZoneInfo
    SYDNEY = ZoneInfo("Australia/Sydney")
except Exception:  # zone data missing: fall back to a fixed offset (label only)
    SYDNEY = dt.timezone(dt.timedelta(hours=10))

ROOT = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(ROOT, "sources.json")
STORIES_PATH = os.path.join(ROOT, "data", "stories.json")
STATE_PATH = os.path.join(ROOT, "data", "state.json")
DIGEST_PATH = os.path.join(ROOT, "digest.md")
PRICES_PATH = os.path.join(ROOT, "data", "prices.json")

USER_AGENT = ("PersonalNewspaperCollector/1.0 "
              "(one person's private weekly news digest; non-commercial)")
TIMEOUT_SECONDS = 30
PAUSE_SECONDS = 2
KEEP_DAYS = 8          # how long stories stay in data/stories.json
DIGEST_DAYS = 7        # how far back the digest looks
SUMMARY_CHARS = 200
PRICE_KEEP_DAYS = 400      # a little over 12 months of daily closes per holding
PRICE_REFRESH_HOURS = 20   # prices are fetched at most about once a day, not every run

# How many story groups each digest section may list (keeps Claude's reading cost down).
DIGEST_CAPS = {
    "big": 40, "politics": 40, "other_general": 25,
    "it": 60, "tech": 50, "cars": 80, "science": 50, "green": 50, "qpr": 20,
    "holdings_news": 30, "filings": 20,
}
# Preferred outlet to link to when several cover the same story (free sites first; SMH can be paywalled).
OUTLET_PREFERENCE = ["ABC", "Guardian", "BBC", "SMH"]

STOPWORDS = set("""
a an the and or but if of to in on at by for from with into onto over under after before about
as is are was were be been being has have had do does did not no yes it its it's this that these
those their them they there here his her he she him we our you your who whom what when where why
how which will would could should may might can just more most than then so such also amid via
says said say new first last next year years week weeks day days month time people calls call
warns warning report reports reveals revealed reveal australia australian australians government
after against back still up out off over down up top big amid being one two three four five
""".split())

ITEM_RE = re.compile(r"<(item|entry)\b[^>]*>(.*?)</\1>", re.S | re.I)
CDATA_RE = re.compile(r"<!\[CDATA\[(.*?)\]\]>", re.S)
TRACKING_PREFIXES = ("utm_", "at_", "ns_", "cmp", "ocid", "fbclid", "gclid")


# ---------------------------------------------------------------- helpers

def now_utc():
    return dt.datetime.now(dt.timezone.utc)


def iso(moment):
    return moment.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def from_iso(text):
    return dt.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=1, sort_keys=True)
        handle.write("\n")


def clean_text(text):
    """Turn feed markup into plain readable text."""
    text = CDATA_RE.sub(r"\1", text or "")
    text = html.unescape(text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    return " ".join(text.split())


def shorten(text, limit):
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return cut.rstrip(",.;:–- ") + "…"


def normalise_link(url):
    """Remove tracking parameters so the same story always has the same address."""
    parts = urlparse(url.strip())
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if not k.lower().startswith(TRACKING_PREFIXES)]
    return urlunparse((parts.scheme, parts.netloc.lower(), parts.path, "", urlencode(query), ""))


def story_id(link):
    return hashlib.sha1(link.encode("utf-8")).hexdigest()[:12]


def parse_date(text):
    text = clean_text(text)
    if not text:
        return None
    try:
        moment = parsedate_to_datetime(text)
    except Exception:
        try:
            moment = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        except Exception:
            return None
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    return moment.astimezone(dt.timezone.utc)


# ---------------------------------------------------------------- fetching

_robots_cache = {}


def robots_allowed(url):
    """True/False from the site's robots.txt; True if it has none or it can't be read."""
    parts = urlparse(url)
    key = f"{parts.scheme}://{parts.netloc}"
    if key not in _robots_cache:
        parser = None
        request = urllib.request.Request(key + "/robots.txt", headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                lines = response.read().decode("utf-8", errors="replace").splitlines()
            parser = urllib.robotparser.RobotFileParser()
            parser.parse(lines)
        except Exception:
            parser = None
        _robots_cache[key] = parser
    parser = _robots_cache[key]
    return True if parser is None else parser.can_fetch(USER_AGENT, url)


def fetch(url, user_agent=None):
    request = urllib.request.Request(url, headers={
        "User-Agent": user_agent or USER_AGENT,
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, "
                  "text/html;q=0.8, */*;q=0.5",
    })
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return response.read().decode("utf-8", errors="replace"), ""
    except urllib.error.HTTPError as err:
        return "", f"HTTP {err.code}"
    except Exception as err:
        message = f"{type(err).__name__}: {err}"
        return "", re.sub(r"api_token=[^&\s]+", "api_token=…", message)[:120]


# ---------------------------------------------------------------- parsing

def tag_text(block, names):
    for name in names:
        found = re.search(rf"<{name}\b[^>]*>(.*?)</{name}>", block, re.S | re.I)
        if found and clean_text(found.group(1)):
            return found.group(1)
    return ""


def item_link(block):
    found = re.search(r"<link\b[^>]*>\s*(?:<!\[CDATA\[)?\s*(https?://[^<\s\]]+)", block, re.I)
    if found:
        return html.unescape(found.group(1))
    for found in re.finditer(r"<link\b([^>]*)/?>", block, re.I):
        href = re.search(r"href=[\"']([^\"']+)", found.group(1))
        rel = re.search(r"rel=[\"']([^\"']+)", found.group(1))
        if href and (not rel or rel.group(1) == "alternate"):
            return html.unescape(href.group(1))
    found = re.search(r"<guid\b[^>]*>\s*(https?://[^<\s]+)", block, re.I)
    return html.unescape(found.group(1)) if found else ""


def item_categories(block):
    names = [clean_text(m) for m in re.findall(r"<category\b[^>]*>(.*?)</category>", block, re.S | re.I)]
    names += re.findall(r"<category\b[^>]*term=[\"']([^\"']+)", block, re.I)
    return [n for n in names if n][:8]


def parse_feed(body):
    """Return a list of stories (dicts) from an RSS or Atom feed, or None if it isn't a feed."""
    if not re.search(r"<(rss|feed|rdf:RDF)\b", body[:5000], re.I):
        return None
    stories = []
    for match in ITEM_RE.finditer(body):
        block = match.group(2)
        title = clean_text(tag_text(block, ["title"]))
        link = item_link(block)
        if not title or not link:
            continue
        summary = clean_text(tag_text(block, ["description", "summary", "content:encoded", "content"]))
        if summary.lower().startswith(title.lower()):
            summary = summary[len(title):].lstrip(" .:-–")
        stories.append({
            "title": title,
            "link": normalise_link(link),
            "summary": shorten(summary, SUMMARY_CHARS),
            "published": parse_date(tag_text(block, ["pubDate", "published", "updated", "dc:date"])),
            "categories": item_categories(block),
        })
    return stories


LFW_LINK_RE = re.compile(
    r"<a\b[^>]*href=[\"']((?:https?://www\.fansnetwork\.co\.uk)?/(?:football/queensparkrangers/)?"
    r"news/(\d+)/[^\"']*)[\"'][^>]*>(.*?)</a>", re.S | re.I)
REPORT_RE = re.compile(r"^(.*?[-–—]\s*report)\b", re.I)


def parse_lfw_page(body):
    """Loft For Words news page: return match reports only (title ending '- Report'),
    ignoring the 'On this day' archive links."""
    found = {}
    for href, number, text in LFW_LINK_RE.findall(body):
        if "on-this-day" in href:
            continue
        text = clean_text(text)
        entry = found.setdefault(int(number), {"title": "", "summary": "", "href": href})
        report = REPORT_RE.match(text)
        if report:
            entry["title"] = report.group(1)
            if "/football/queensparkrangers/" in href:
                entry["href"] = href
        elif len(text) > len(entry["summary"]):
            entry["summary"] = re.sub(r"\s+\d+$", "", text)  # drop trailing comment count
    stories = []
    for number, entry in found.items():
        if not entry["title"]:
            continue
        link = entry["href"]
        if link.startswith("/"):
            link = "https://www.fansnetwork.co.uk" + link
        stories.append({
            "title": entry["title"], "link": normalise_link(link), "number": number,
            "summary": shorten(entry["summary"], SUMMARY_CHARS), "published": None, "categories": [],
        })
    return stories


# ---------------------------------------------------------------- filtering

def compile_rules(config):
    lower = lambda items: [s.lower() for s in items]
    return {
        "links": lower(config.get("exclude_link_contains", [])),
        "titles": [re.compile(p, re.I) for p in config.get("exclude_title_matches", [])],
        "general_links": lower(config.get("general_exclude_link_contains", [])),
        "general_categories": set(lower(config.get("general_exclude_categories", []))),
        "politics": lower(config.get("politics_keywords", [])),
        "highlight": config.get("highlight_names", []),
        "holdings": [re.compile(r"\b" + re.escape(k) + r"\b", re.I) for k in config.get("holdings_keywords", [])],
    }


def excluded(story, pool, rules):
    link = story["link"].lower()
    if any(part in link for part in rules["links"]):
        return True
    if any(pattern.search(story["title"]) for pattern in rules["titles"]):
        return True
    if pool == "general":
        if any(part in link for part in rules["general_links"]):
            return True
        if any(c.lower() in rules["general_categories"] for c in story["categories"]):
            return True
    return False


# ---------------------------------------------------------------- collecting

def collect(config, stories, state, rules, run_time):
    oldest_allowed = run_time - dt.timedelta(days=KEEP_DAYS)
    for index, source in enumerate(config["sources"]):
        if index:
            time.sleep(PAUSE_SECONDS)
        name = source["name"]
        health = state.setdefault("sources", {}).setdefault(name, {})
        found, problem, used_url = None, "", ""
        # Try the address that worked last time first, then the rest in order.
        urls = list(source["urls"])
        if health.get("url_used") in urls:
            urls.remove(health["url_used"])
            urls.insert(0, health["url_used"])
        agent = None
        if source.get("type") == "sec":
            contact = config.get("sec_contact", "").strip()
            if not contact:
                urls = []
                problem = "SEC asks for a contact email: add one as sec_contact in sources.json"
            else:
                agent = f"RK Review personal news collector {contact}"
        for url in urls:
            if not robots_allowed(url):
                problem = "robots.txt asks us not to fetch this"
                continue
            body, problem = fetch(url, agent)
            if not body:
                continue
            parsed = parse_lfw_page(body) if source.get("type") == "lfw-page" else parse_feed(body)
            if parsed is None:
                problem = "address did not return a feed"
                continue
            found, used_url, problem = parsed, url, ""
            break

        if found is None:
            health.update(last_error=problem or "no address worked", last_error_at=iso(run_time))
            print(f"FAIL  {name}: {health['last_error']}")
            continue

        # Loft For Words: the first ever run only records where we are up to,
        # so last season's reports don't appear as new.
        if source.get("type") == "lfw-page":
            highest = max((s["number"] for s in found), default=0)
            if "max_report" not in health:
                health["max_report"] = highest
                found = []
            else:
                previous = health["max_report"]
                found = [s for s in found if s["number"] > previous]
                health["max_report"] = max(previous, highest)

        new_count = 0
        for item in found:
            if excluded(item, source["pool"], rules):
                continue
            published = item["published"]
            if published and published > run_time + dt.timedelta(days=1):
                published = None  # nonsense future date
            if published and published < oldest_allowed:
                continue
            key = story_id(item["link"])
            existing = stories.get(key)
            if existing:
                existing["last_seen"] = iso(run_time)
                existing["times_seen"] = existing.get("times_seen", 1) + 1
                continue
            stories[key] = {
                "id": key, "source": name, "outlet": source["outlet"], "pool": source["pool"],
                "title": item["title"], "link": item["link"], "summary": item["summary"],
                "categories": item["categories"],
                "published": iso(published) if published else None,
                "first_seen": iso(run_time), "last_seen": iso(run_time), "times_seen": 1,
            }
            new_count += 1
        health.update(last_success=iso(run_time), url_used=used_url,
                      last_count=len(found), last_new=new_count)
        health.pop("last_error", None)
        health.pop("last_error_at", None)
        print(f"OK    {name}: {len(found)} in feed, {new_count} new")


def story_date(story):
    return from_iso(story["published"] or story["first_seen"])


def prune(stories, run_time):
    cutoff = run_time - dt.timedelta(days=KEEP_DAYS)
    for key in [k for k, s in stories.items() if story_date(s) < cutoff]:
        del stories[key]


# ---------------------------------------------------------------- grouping duplicates

def words(text):
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))  # Sánchez -> Sanchez
    tokens = re.findall(r"[a-z0-9]+", text.lower().replace("'", "").replace("’", ""))
    return {t for t in tokens if len(t) >= 3 and t not in STOPWORDS}


def same_story(a, b):
    shared = len(a & b)
    if shared < 2:
        return False
    overlap = shared / len(a | b)
    return (shared >= 3 and overlap >= 0.25) or overlap >= 0.5


def group_stories(items):
    """Group stories that look like the same news (similar headlines within 3 days)."""
    groups = []
    for story in sorted(items, key=story_date):
        tokens = words(story["title"])
        moment = story_date(story)
        home = None
        for group in groups:
            if abs((moment - group["latest"]).total_seconds()) > 3 * 86400:
                continue
            if any(same_story(tokens, t) for t in group["tokens"]):
                home = group
                break
        if home is None:
            home = {"members": [], "tokens": [], "latest": moment}
            groups.append(home)
        home["members"].append(story)
        home["tokens"].append(tokens)
        home["latest"] = max(home["latest"], moment)
    for group in groups:
        members = group["members"]
        group["outlets"] = sorted({m["outlet"] for m in members})
        group["seen"] = sum(m.get("times_seen", 1) for m in members)
        def preference(m):
            rank = OUTLET_PREFERENCE.index(m["outlet"]) if m["outlet"] in OUTLET_PREFERENCE else 9
            return (rank, -len(m["summary"]))
        group["lead"] = sorted(members, key=preference)[0]
    return groups


# ---------------------------------------------------------------- digest

def matches_any(text, phrases):
    text = text.lower()
    return any(re.search(r"\b" + re.escape(p) + r"\b", text) for p in phrases)


def describe(group, highlight):
    lead = group["lead"]
    others = [o for o in group["outlets"] if o != lead["outlet"]]
    outlets = lead["outlet"] + (f" +{len(others)} ({', '.join(others)})" if others else "")
    flag = ""
    for name in highlight:
        if any(name.lower() in (m["title"] + " " + m["summary"]).lower() for m in group["members"]):
            flag = f" **[{name}]**"
    when = story_date(lead).astimezone(SYDNEY).strftime("%d %b")
    line = f"- {lead['title']}{flag} — {outlets} · {when} · {lead['link']}"
    if lead["summary"]:
        line += f"\n  {lead['summary']}"
    return line


def build_digest(config, stories, state, rules, run_time, prices=None):
    since = run_time - dt.timedelta(days=DIGEST_DAYS)
    recent = [s for s in stories.values() if story_date(s) >= since]
    pools = {}
    for story in recent:
        pools.setdefault(story["pool"], []).append(story)

    local = run_time.astimezone(SYDNEY)
    healthy = [s["name"] for s in config["sources"]
               if "last_error" not in state["sources"].get(s["name"], {"last_error": 1})]
    failing = [s["name"] for s in config["sources"] if s["name"] not in healthy]
    lines = [
        "# Weekly paper – story digest",
        "",
        f"Updated {local:%a %d %b %Y, %H:%M} Sydney time. Stories from {since.astimezone(SYDNEY):%d %b} "
        f"to {local:%d %b}. {len(recent)} stories held from {len(healthy)} of {len(config['sources'])} sources.",
    ]
    if failing:
        lines.append(f"**Sources with problems:** {', '.join(failing)} (details at the end).")
    lines += ["", "Format: headline — lead outlet (+ other outlets covering it) · date · link, then summary.", ""]

    def section(title, groups, cap, note=""):
        lines.append(f"## {title}")
        if note:
            lines.append(note)
        if not groups:
            lines.extend(["(none this week)", ""])
            return
        for group in groups[:cap]:
            lines.append(describe(group, rules["highlight"]))
        if len(groups) > cap:
            lines.append(f"(+{len(groups) - cap} more not listed)")
        lines.append("")

    newest_first = lambda groups: sorted(groups, key=lambda g: g["latest"], reverse=True)

    general = group_stories(pools.get("general", []))
    by_weight = sorted(general, key=lambda g: (len(g["outlets"]), g["seen"], g["latest"]), reverse=True)
    big = [g for g in by_weight if len(g["outlets"]) >= 2]
    used = {id(g) for g in big[:DIGEST_CAPS["big"]]}

    politics_sources = {s["name"] for s in config["sources"] if s.get("politics")}

    def political(group):
        # Australian sources only, so overseas elections and tax stories don't crowd the list.
        return any(m["source"] in politics_sources and
                   matches_any(m["title"] + " " + m["summary"] + " " + " ".join(m["categories"]),
                               rules["politics"]) for m in group["members"])
    politics = [g for g in by_weight if id(g) not in used and political(g)]
    used |= {id(g) for g in politics[:DIGEST_CAPS["politics"]]}
    other = [g for g in by_weight if id(g) not in used]

    section("Big stories – covered by two or more outlets (Australia and world)", big, DIGEST_CAPS["big"],
            "Ranked by number of outlets, then by how long they stayed in the feeds.")
    section("Australian politics and economy – other candidates", politics, DIGEST_CAPS["politics"])
    section("Other prominent general stories – one outlet", other, DIGEST_CAPS["other_general"])
    section("IT services (iTnews, CRN, ARN)", newest_first(group_stories(pools.get("it", []))),
            DIGEST_CAPS["it"])
    section("Technology news (BBC, Guardian)", newest_first(group_stories(pools.get("tech", []))),
            DIGEST_CAPS["tech"])
    section("Cars (CarExpert)", newest_first(group_stories(pools.get("cars", []))), DIGEST_CAPS["cars"])
    section("Science (Guardian, BBC)", newest_first(group_stories(pools.get("science", []))),
            DIGEST_CAPS["science"])
    section("Green economy (ABC, Guardian, Carbon Brief)", newest_first(group_stories(pools.get("green", []))),
            DIGEST_CAPS["green"])
    section("QPR match reports (Loft For Words)", newest_first(group_stories(pools.get("qpr", []))),
            DIGEST_CAPS["qpr"])

    # Personal finance: stories from any trusted source that mention a holding, plus company filings.
    def mentions_holding(story):
        text = story["title"] + " " + story["summary"]
        return any(p.search(text) for p in rules["holdings"])
    mentions = [s for s in recent if s["pool"] != "finance" and mentions_holding(s)]
    section("Personal finance – stories mentioning Richard's holdings (any source above)",
            newest_first(group_stories(mentions)), DIGEST_CAPS["holdings_news"],
            "Matched on: " + ", ".join(config.get("holdings_keywords", [])) + ". Many will also appear in sections above.")
    section("Personal finance – company filings (SEC 8-K: results, leadership, material events)",
            newest_first(group_stories(pools.get("finance", []))), DIGEST_CAPS["filings"])
    lines += ["## Personal finance – prices", "",
              "Daily closes for each holding are in "
              "https://raw.githubusercontent.com/RKK76-GH/weekly-paper/main/data/prices.json "
              "(work out changes with a script from that file, never by hand).", "",
              "| Holding | Exchange | Currency | Last close | Closes held | Source | Status |",
              "|---|---|---|---|---|---|---|"]
    for holding in config.get("holdings", []):
        entry = (prices or {}).get("holdings", {}).get(holding["code"], {})
        closes = entry.get("closes", [])
        last = f"{closes[-1][1]} on {closes[-1][0]}" if closes else "none"
        held = f"{len(closes)} from {closes[0][0]}" if closes else "0"
        status = "Problem: " + entry["problem"] if entry.get("problem") else "OK"
        lines.append(f"| {holding['code']} {holding['name']} | {holding['exchange']} | {entry.get('currency') or ''} | "
                     f"{last} | {held} | {entry.get('provider', '')} | {status} |")
    lines.append("")

    lines += ["## Source health", "",
              "| Source | Status | Last success (Sydney) | In feed last run | Address used |",
              "|---|---|---|---|---|"]
    for source in config["sources"]:
        health = state["sources"].get(source["name"], {})
        status = "Problem: " + health["last_error"] if "last_error" in health else "OK"
        if source.get("trial"):
            status += " (trial)"
        last = health.get("last_success")
        last = from_iso(last).astimezone(SYDNEY).strftime("%d %b %H:%M") if last else "never"
        lines.append(f"| {source['name']} | {status} | {last} | {health.get('last_count', '')} | "
                     f"{health.get('url_used', '')} |")
    text = "\n".join(lines) + "\n"
    text += f"\n_Approximate reading cost of this digest: {len(text) // 4:,} tokens._\n"
    return text


# ---------------------------------------------------------------- prices

def stooq_url(symbol, run_time):
    start = run_time - dt.timedelta(days=PRICE_KEEP_DAYS + 7)
    return f"https://stooq.com/q/d/l/?s={symbol}&d1={start:%Y%m%d}&d2={run_time:%Y%m%d}&i=d"


def yahoo_url(symbol, run_time):
    return f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=2y&interval=1d"


def eodhd_url(symbol, run_time):
    # EODHD's free personal plan: 20 calls a day, one year of daily closes. The key is a GitHub secret,
    # passed in as the EODHD_KEY environment variable; it never appears in the repo or the digest.
    start = run_time - dt.timedelta(days=PRICE_KEEP_DAYS)
    return (f"https://eodhd.com/api/eod/{symbol}?fmt=json&period=d&from={start:%Y-%m-%d}"
            f"&api_token={os.environ.get('EODHD_KEY', '')}")


def parse_eodhd(body):
    try:
        rows = json.loads(body)
        closes = [[row["date"], round(float(row["close"]), 4)] for row in rows
                  if row.get("date") and row.get("close") is not None]
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    return sorted(closes), None


def parse_stooq(body):
    lines = [line.strip() for line in body.strip().splitlines() if line.strip()]
    if not lines or not lines[0].lower().startswith("date,"):
        return None
    header = [h.strip().lower() for h in lines[0].split(",")]
    if "close" not in header:
        return None
    at = header.index("close")
    closes = []
    for line in lines[1:]:
        cells = line.split(",")
        try:
            dt.date.fromisoformat(cells[0])
            closes.append([cells[0], round(float(cells[at]), 4)])
        except (ValueError, IndexError):
            continue
    return closes, None


def parse_yahoo(body):
    try:
        result = json.loads(body)["chart"]["result"][0]
        stamps = result["timestamp"]
        values = result["indicators"]["quote"][0]["close"]
        offset = int(result.get("meta", {}).get("gmtoffset", 0))
        currency = result.get("meta", {}).get("currency")
    except (ValueError, KeyError, IndexError, TypeError):
        return None
    closes = {}
    for stamp, value in zip(stamps, values):
        if value is None:
            continue
        day = dt.datetime.fromtimestamp(stamp + offset, dt.timezone.utc).date().isoformat()
        closes[day] = round(float(value), 4)
    return sorted([d, c] for d, c in closes.items()), currency


PRICE_PROVIDERS = {"stooq": (stooq_url, parse_stooq), "yahoo": (yahoo_url, parse_yahoo),
                   "eodhd": (eodhd_url, parse_eodhd)}
# Keyed APIs we have signed up to use: robots.txt (meant for web-page crawlers) is not consulted.
KEYED_PROVIDERS = {"eodhd": "EODHD_KEY"}


def collect_prices(config, run_time):
    """Daily closing prices for each holding, kept for about 13 months. Facts only, no articles."""
    prices = load_json(PRICES_PATH, {})
    held = prices.setdefault("holdings", {})
    keep_from = (run_time - dt.timedelta(days=PRICE_KEEP_DAYS)).date().isoformat()
    unreachable = {}  # provider -> reason, once it fails to answer at all this run
    for position, holding in enumerate(config.get("holdings", [])):
        code = holding["code"]
        entry = held.setdefault(code, {})
        entry.update(name=holding["name"], exchange=holding["exchange"], order=position,
                     currency=entry.get("currency") or holding.get("currency"))
        recent = lambda stamp: stamp and run_time - from_iso(stamp) < dt.timedelta(hours=PRICE_REFRESH_HOURS)
        # Fetched, or refused by the provider, within the last day: leave it (the free plan allows 20 calls a day).
        if (entry.get("closes") and recent(entry.get("checked"))) or recent(entry.get("refused_at")):
            continue
        order = [p for p in holding.get("providers", config.get("price_providers", ["eodhd"])) if holding.get(p)]
        if entry.get("provider") in order:
            order.remove(entry["provider"])
            order.insert(0, entry["provider"])
        problems = []
        for provider in order:
            make_url, parse = PRICE_PROVIDERS[provider]
            if provider in unreachable:
                problems.append(f"{provider}: {unreachable[provider]}")
                continue
            key_name = KEYED_PROVIDERS.get(provider)
            if key_name and not os.environ.get(key_name):
                unreachable[provider] = f"no {key_name} secret set in GitHub"
                problems.append(f"{provider}: {unreachable[provider]}")
                continue
            url = make_url(holding[provider], run_time)
            if not key_name and not robots_allowed(url):
                unreachable[provider] = "robots.txt asks us not to fetch this"
                problems.append(f"{provider}: {unreachable[provider]}")
                continue
            time.sleep(PAUSE_SECONDS)
            body, problem = fetch(url)
            if problem.startswith("HTTP"):
                entry["refused_at"] = iso(run_time)  # a real answer from the provider: count the call, retry tomorrow
            if not body and problem and not problem.startswith("HTTP"):
                unreachable[provider] = problem  # site not answering: don't wait on it for every holding
            parsed = parse(body) if body else None
            if not parsed or len(parsed[0]) < 20:
                problems.append(f"{provider}: {problem or 'no usable price data'}")
                continue
            closes, currency = parsed
            merged = dict(map(tuple, entry.get("closes", [])))
            merged.update(dict(map(tuple, closes)))
            entry.update(provider=provider, checked=iso(run_time),
                         closes=sorted([d, c] for d, c in merged.items() if d >= keep_from))
            if currency:
                entry["currency"] = currency
            entry.pop("problem", None)
            entry.pop("refused_at", None)
            print(f"OK    prices {code}: {len(closes)} closes from {provider}")
            break
        else:
            entry["problem"] = "; ".join(problems) or "no price source configured"
            entry["problem_at"] = iso(run_time)
            print(f"FAIL  prices {code}: {entry['problem']}")
    prices["updated"] = iso(run_time)
    save_json(PRICES_PATH, prices)
    return prices


# ---------------------------------------------------------------- main

def main():
    run_time = now_utc().replace(microsecond=0)
    config = load_json(CONFIG_PATH, None)
    if not config:
        raise SystemExit("sources.json is missing or not valid JSON")
    rules = compile_rules(config)
    stories = load_json(STORIES_PATH, {}).get("stories", {})
    state = load_json(STATE_PATH, {})
    state.setdefault("sources", {})

    collect(config, stories, state, rules, run_time)
    prune(stories, run_time)
    try:
        prices = collect_prices(config, run_time)
    except Exception as err:  # never let prices stop the news collection
        print(f"FAIL  prices: {type(err).__name__}: {err}")
        prices = load_json(PRICES_PATH, {})
    state["last_run"] = iso(run_time)

    save_json(STORIES_PATH, {"updated": iso(run_time), "stories": stories})
    save_json(STATE_PATH, state)
    digest = build_digest(config, stories, state, rules, run_time, prices)
    with open(DIGEST_PATH, "w", encoding="utf-8") as handle:
        handle.write(digest)
    print(f"Digest written: {len(digest) // 4:,} tokens approx, {len(stories)} stories held")


if __name__ == "__main__":
    main()
