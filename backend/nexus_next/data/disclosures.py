import asyncio
from hashlib import sha256
import feedparser

FEEDS = {
    "NSE": "https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml",
    "RBI": "https://www.rbi.org.in/pressreleases_rss.xml",
    "SEBI": "https://www.sebi.gov.in/sebirss.xml",
}


async def official_news(http):
    async def fetch(source, url):
        res = await http.get(url, follow_redirects=True)
        res.raise_for_status()
        items = []
        feed = feedparser.parse(res.content)
        if feed.bozo and not feed.entries:
            raise ValueError("Invalid disclosure feed")
        for node in feed.entries[:80]:
            title, link = node.get("title"), node.get("link")
            if not title or not link:
                continue
            items.append(
                {
                    "title": title,
                    "url": link,
                    "published": node.get("published"),
                    "source": source,
                }
            )
        return items

    batches = await asyncio.gather(
        *(fetch(k, v) for k, v in FEEDS.items()), return_exceptions=True
    )
    return [x for b in batches if isinstance(b, list) for x in b], [
        source for source, b in zip(FEEDS, batches) if isinstance(b, Exception)
    ]


def observe(items, store, now):
    result = []
    for item in items:
        key = sha256((item["url"] + item["title"]).encode()).hexdigest()
        store.put("news/" + key, {**item, "id": key, "first_seen": now.isoformat()})
        saved = store.get("news/" + key)
        if saved and not any(existing["id"] == key for existing in result):
            result.append(saved)
    return result
