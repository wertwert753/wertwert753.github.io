"""Discover stocks from current financial headlines, then enrich them with Yahoo news."""
import html
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode, urlsplit
from xml.etree import ElementTree

import requests
import yfinance as yf

TRENDS = "Trending U.S. searches"
FEEDS = {
    TRENDS: "https://trends.google.com/trending/rss?geo=US",
    "Business headlines": "https://news.google.com/rss/headlines/section/topic/BUSINESS?hl=en-US&gl=US&ceid=US:en",
    "Most popular": "https://seekingalpha.com/listing/most-popular-articles.xml",
    "Recent market news": "https://seekingalpha.com/market_currents.xml",
}

# Discover issuers by market event and industry, without seeding ticker symbols.
TOPIC_SEARCHES = {
    "Earnings": "earnings OR guidance OR quarterly results",
    "Deals": "merger OR acquisition OR takeover",
    "Market movers": "stocks surge OR shares jump OR shares fall OR stock downgrade",
    "Technology": "semiconductor OR software OR cybersecurity stocks",
    "Healthcare": "biotech OR drug approval OR clinical trial results",
    "Energy and industry": "energy OR aerospace OR manufacturing stocks",
    "Consumer": "retail OR automotive OR consumer stocks",
    "Financials": "bank OR insurance OR real estate stocks",
}
for topic, query in TOPIC_SEARCHES.items():
    params = urlencode({"q": f"{query} when:1d", "hl":"en-US", "gl":"US", "ceid":"US:en"})
    FEEDS[topic] = "https://news.google.com/rss/search?" + params


def listing_names():
    """SEC exchange directory is used only to identify issuers mentioned in stories."""
    try:
        r = requests.get("https://www.sec.gov/files/company_tickers_exchange.json",
                         headers={"User-Agent": "StockTrader research (local paper simulator)"}, timeout=15)
        r.raise_for_status()
        payload = r.json()
        listings = [dict(zip(payload["fields"], values)) for values in payload["data"]]
    except (requests.RequestException, ValueError, KeyError):
        listings = []
        query = yf.EquityQuery("eq", ["region", "us"])
        offset = 0
        while True:
            page = yf.screen(query, offset=offset, size=250)
            quotes = page["quotes"]
            exchanges = {"NYQ":"NYSE", "ASE":"NYSE American", "NMS":"Nasdaq", "NGM":"Nasdaq", "NCM":"Nasdaq"}
            listings.extend(dict(ticker=q["symbol"], name=q.get("longName") or q.get("shortName") or "",
                                 exchange=exchanges.get(q.get("exchange"))) for q in quotes)
            offset += len(quotes)
            if not quotes or offset >= page["total"]:
                break
    aliases = defaultdict(set)
    symbols = set()
    for row in listings:
        if row["exchange"] not in {"Nasdaq", "NYSE", "NYSE American"}:
            continue
        symbol = row["ticker"].replace(".", "-")
        symbols.add(symbol)
        name = re.sub(r"\s*/[^/]+/?\s*$", "", row["name"])
        name = re.split(r"\s*[,()]|\s+(?:incorporated|inc\.?|corp(?:oration)?\.?|plc|ltd\.?|holdings?|co\.?)\b",
                        name, maxsplit=1, flags=re.I)[0].strip(". ").casefold()
        if name in {"news", "target", "gap", "block", "strategy", "real", "range", "group"}:
            name = row["name"].split(",")[0].strip().casefold()
        if len(name) >= 3:
            aliases[name].add(symbol)
    if not aliases:
        raise ValueError("No U.S. listings available for news matching.")
    pattern = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(s) for s in sorted(aliases,key=len,reverse=True)) + r")(?!\w)")
    return symbols, aliases, pattern


def clean(value):
    return " ".join(html.unescape(re.sub("<[^>]+>", " ", value or "")).split())


def read_feed(item):
    name, url = item
    try:
        response = requests.get(url, timeout=15)
        response.raise_for_status()
        root = ElementTree.fromstring(response.content)
        if root.find("channel") is None:
            raise ValueError("Unrecognized feed format")
        rows = []
        for node in root.findall("./channel/item"):
            publisher = node.findtext("source") or urlsplit(url).hostname
            title = clean(node.findtext("title")).removesuffix(" - " + publisher)
            try:
                published = parsedate_to_datetime(node.findtext("pubDate") or "").timestamp()
            except (ValueError, TypeError, OverflowError):
                continue
            if name == TRENDS:
                for story in node.findall("{*}news_item"):
                    headline = clean(story.findtext("{*}news_item_title"))
                    link = story.findtext("{*}news_item_url")
                    if headline and link:
                        rows.append(dict(title=headline, summary=clean(story.findtext("{*}news_item_snippet")),
                                         url=link, publisher=story.findtext("{*}news_item_source") or "Unknown publisher",
                                         stamp=published, trend_time=True, source=name,
                                         tags=ElementTree.tostring(story, encoding="unicode")))
                continue
            if title:
                rows.append(dict(title=title, summary=clean(node.findtext("description")),
                                 url=node.findtext("link") or "", publisher=publisher,
                                 stamp=published, source=name, tags=ElementTree.tostring(node, encoding="unicode")))
        return name, rows, ""
    except Exception as exc:
        return name, [], type(exc).__name__


def related_symbols(article, directory):
    symbols, aliases, pattern = directory
    # Prefer explicit exchange/cashtag notation and publisher ticker links.
    explicit = re.findall(r"(?:\$|(?:NASDAQ|NYSE|NYSEAMERICAN)\s*:\s*)([A-Z][A-Z0-9.-]{0,9})\b",
                          article["tags"])
    explicit.extend(s.upper() for s in re.findall(r"/symbol/([\w.-]+)", article["tags"], re.I))
    found = {s.replace(".", "-") for s in explicit} & symbols
    text = " ".join((article["title"], article["summary"])).casefold()
    for m in pattern.finditer(text):
        found.update(aliases[m.group()])
    return found


def yahoo_news(symbol, now):
    rows = []
    try:
        ticker = yf.Ticker(symbol)
        # get_news returns newest first. Grow the request until the day is covered.
        count = 25
        while True:
            items = ticker.get_news(count=count)
            rows = []
            reached_cutoff = False
            for raw in items:
                c = raw.get("content", raw)
                try:
                    stamp = datetime.fromisoformat(c["pubDate"].replace("Z", "+00:00")).timestamp()
                except (KeyError, ValueError, TypeError):
                    continue
                if stamp < now - 86400:
                    reached_cutoff = True
                elif stamp <= now and c.get("title"):
                    tagged = {t.get("symbol") for t in (c.get("finance") or {}).get("stockTickers") or []}
                    if tagged and symbol not in tagged:
                        continue
                    rows.append(dict(title=clean(c["title"]), summary=clean(c.get("summary")),
                                     url=(c.get("canonicalUrl") or {}).get("url",""),
                                     publisher=(c.get("provider") or {}).get("displayName","Yahoo Finance"),
                                     stamp=stamp, source="Yahoo Finance"))
            if reached_cutoff or len(items) < count:
                return symbol, rows, ""
            count *= 2
    except Exception as exc:
        return symbol, rows, type(exc).__name__


def discover_articles():
    now = datetime.now(timezone.utc).timestamp()
    directory = listing_names()
    by_pair = {}
    symbols = set()
    notes = []
    scanned = 0

    def add(symbol, row):
        # A syndicated headline appearing in multiple feeds counts once per stock.
        key = re.sub(r"\W+", " ", row["title"].casefold()).strip()
        article = dict(title=row["title"], summary=row["summary"], publisher=row["publisher"],
                       url=row["url"], published_at=None if row.get("trend_time") else datetime.fromtimestamp(row["stamp"],timezone.utc).isoformat(),
                       source=row["source"], symbol=symbol, article_id=key)
        existing = by_pair.setdefault((symbol, key), article)
        if row["source"] not in existing["source"].split(" / "):
            existing["source"] += " / " + row["source"]
        if not existing["published_at"]:
            existing["published_at"] = article["published_at"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        successful = 0
        for name, rows, error in pool.map(read_feed, FEEDS.items()):
            if error:
                notes.append(f"{name}: unavailable ({error})")
                continue
            successful += bool(rows)
            scanned += len(rows)
            matched = 0
            for row in rows:
                recent = name in TOPIC_SEARCHES or name == "Recent market news"
                if row["stamp"] > now or (recent and row["stamp"] < now-86400):
                    continue
                related = related_symbols(row, directory)
                matched += bool(related)
                for symbol in related:
                    symbols.add(symbol)
                    add(symbol, row)
            notes.append(f"{name}: {len(rows)} items, {matched} matched")
        if not successful:
            raise RuntimeError("No discovery feeds returned articles. " + " · ".join(notes))
        failed = 0
        for symbol, articles, error in pool.map(lambda s: yahoo_news(s, now), sorted(symbols)):
            failed += bool(error)
            scanned += len(articles)
            for row in articles:
                add(symbol,row)
        notes.append(f"Yahoo news lookup failures: {failed}")
    notes.insert(0, f"Screened {scanned} news items before deduplication.")
    return list(by_pair.values()), " · ".join(notes)
