import asyncio
from hashlib import sha256
import feedparser
import httpx

FEEDS = {
    "NSE": "https://nsearchives.nseindia.in/content/RSS/Online_announcements.xml",
    "RBI": "https://www.rbi.org.in/pressreleases_rss.xml",
    "SEBI": "https://www.sebi.gov.in/sebirss.xml",
    "Federal Reserve": "https://www.federalreserve.gov/feeds/press_monetary.xml",
    "Government": "https://pib.gov.in/RssMain.aspx?ModId=6",
}


async def official_news(http):
    async def fetch(source, url):
        headers = {"User-Agent": "Mozilla/5.0", "Accept": "application/rss+xml,text/xml,*/*"}
        try:
            res = await http.get(url, follow_redirects=True, headers=headers, timeout=8)
            res.raise_for_status()
        except httpx.HTTPError:
            if source != "NSE":
                raise
            res = await http.get(
                "https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml",
                follow_redirects=True, headers=headers, timeout=8,
            )
            res.raise_for_status()
        items = []
        feed = feedparser.parse(res.content)
        if feed.bozo and not feed.entries:
            raise ValueError("Invalid disclosure feed")
        for node in feed.entries[:500 if source == "NSE" else 80]:
            title, link = node.get("title"), node.get("link")
            if not title or not link:
                continue
            items.append(
                {
                    "title": title,
                    "url": link,
                    "published": node.get("published"),
                    "source": source,
                    "summary": node.get("summary", "")[:1200],
                }
            )
        return items

    batches = await asyncio.gather(
        *(fetch(k, v) for k, v in FEEDS.items()), return_exceptions=True
    )
    return [x for b in batches if isinstance(b, list) for x in b], [
        source for source, b in zip(FEEDS, batches) if isinstance(b, Exception)
    ]


def news_id(item):
    return sha256((item["url"] + item["title"]).encode()).hexdigest()


def observe(items, store, now):
    indexed = {}
    for item in items:
        key = news_id(item)
        indexed.setdefault("news/" + key, {**item, "id": key, "first_seen": now.isoformat()})
    saved = store.get_many(indexed)
    missing = [key for key in indexed if not saved.get(key)]
    for key in missing:
        store.put(key, indexed[key])
    if missing:
        saved.update(store.get_many(missing))
    return [saved[key] for key in indexed if saved.get(key)]
