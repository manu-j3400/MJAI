"""
Idea Scraper — fetches trending content from HN, GitHub, Reddit, Product Hunt.
All sources use public APIs / JSON endpoints. No API keys required.
Results are formatted as plain text suitable for feeding into Claude.
"""
import json
import logging
import re
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import Optional

log = logging.getLogger(__name__)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                  "AppleScript/537.36 UnamOS/2.0 Idea-Scraper",
    "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
}

TIMEOUT = 8


def _get(url: str, as_json: bool = True) -> Optional[dict | list | str]:
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            body = r.read().decode("utf-8", errors="replace")
            if as_json:
                return json.loads(body)
            return body
    except Exception as e:
        log.debug("fetch failed %s: %s", url, e)
        return None


# ── Hacker News ───────────────────────────────────────────────────────────────

def _fetch_hn_item(item_id: int) -> Optional[dict]:
    item = _get(f"https://hacker-news.firebaseio.com/v0/item/{item_id}.json")
    if not item or item.get("type") != "story":
        return None
    return {
        "title": item.get("title", ""),
        "url": item.get("url", f"https://news.ycombinator.com/item?id={item_id}"),
        "score": item.get("score", 0),
        "comments": item.get("descendants", 0),
    }


def fetch_hn_top(limit: int = 12) -> list[dict]:
    """Top HN stories — fetched in parallel for speed."""
    ids = _get("https://hacker-news.firebaseio.com/v0/topstories.json")
    if not ids:
        return []
    candidate_ids = ids[:limit * 2]
    results = []
    with ThreadPoolExecutor(max_workers=10) as pool:
        futures = {pool.submit(_fetch_hn_item, iid): iid for iid in candidate_ids}
        for fut in as_completed(futures):
            item = fut.result()
            if item:
                results.append(item)
    # Sort by score descending, return top N
    results.sort(key=lambda x: x["score"], reverse=True)
    return results[:limit]


def fetch_hn_ask(limit: int = 8) -> list[dict]:
    """Ask HN posts — great source for 'what would you pay for' ideas."""
    ids = _get("https://hacker-news.firebaseio.com/v0/askstories.json")
    if not ids:
        return []
    results = []
    for item_id in ids[:limit * 3]:
        item = _get(f"https://hacker-news.firebaseio.com/v0/item/{item_id}.json")
        if not item:
            continue
        title = item.get("title", "")
        # Prioritise questions about needs, tools, pain points
        keywords = ["wish", "need", "want", "pay for", "build", "tool", "automate",
                    "pain", "problem", "replace", "better", "faster", "mac", "dev"]
        if any(k in title.lower() for k in keywords):
            results.append({
                "title": title,
                "url": f"https://news.ycombinator.com/item?id={item_id}",
                "score": item.get("score", 0),
                "comments": item.get("descendants", 0),
            })
        if len(results) >= limit:
            break
    return results


# ── GitHub Trending ───────────────────────────────────────────────────────────

def fetch_github_trending(language: str = "", since: str = "weekly") -> list[dict]:
    """Scrape GitHub trending repos. language='' for all languages."""
    url = f"https://github.com/trending/{language}?since={since}"
    html = _get(url, as_json=False)
    if not html:
        return []

    results = []
    # Match repo entries: <h2 class="h3 lh-condensed"><a href="/user/repo">
    pattern = re.compile(
        r'href="/([a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+)"[^>]*>\s*\n?\s*'
        r'<span[^>]*>([^<]*)</span>\s*/\s*\n?\s*<span[^>]*>([^<]*)</span>',
        re.DOTALL
    )
    # Simpler fallback: just find all repo slugs in trending context
    repo_pattern = re.compile(r'href="/([a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+)" data-view-component')
    desc_pattern = re.compile(r'<p[^>]*class="[^"]*col-9[^"]*"[^>]*>\s*(.*?)\s*</p>', re.DOTALL)
    star_pattern = re.compile(r'aria-label="(\d[\d,]*) users starred this repository"')

    repos = repo_pattern.findall(html)
    descs = [re.sub(r'\s+', ' ', d).strip() for d in desc_pattern.findall(html)]
    stars_raw = star_pattern.findall(html)
    stars = [s.replace(',', '') for s in stars_raw]

    for i, repo in enumerate(repos[:25]):
        if '/' not in repo:
            continue
        results.append({
            "repo": repo,
            "url": f"https://github.com/{repo}",
            "description": descs[i] if i < len(descs) else "",
            "stars": int(stars[i]) if i < len(stars) else 0,
        })
        if len(results) >= 12:
            break
    return results


# ── Lobste.rs ─────────────────────────────────────────────────────────────────

def fetch_lobsters(limit: int = 10) -> list[dict]:
    """Fetch hottest stories from lobste.rs (tech-focused, no auth needed)."""
    data = _get("https://lobste.rs/hottest.json")
    if not isinstance(data, list):
        return []
    results = []
    for item in data[:limit]:
        results.append({
            "title": item.get("title", ""),
            "url": item.get("url", item.get("short_id_url", "")),
            "score": item.get("score", 0),
            "comments": item.get("comments_count", 0),
            "tags": ", ".join(item.get("tags", [])),
        })
    return results


# ── Dev.to ────────────────────────────────────────────────────────────────────

def fetch_devto(limit: int = 10) -> list[dict]:
    """Fetch top articles from dev.to (free API, no key needed)."""
    data = _get(f"https://dev.to/api/articles?top=1&per_page={limit}")
    if not isinstance(data, list):
        return []
    results = []
    for item in data:
        results.append({
            "title": item.get("title", ""),
            "url": item.get("url", ""),
            "tags": ", ".join(item.get("tag_list", [])),
            "reactions": item.get("positive_reactions_count", 0),
        })
    return results


# ── Product Hunt ──────────────────────────────────────────────────────────────

def fetch_producthunt_rss(limit: int = 10) -> list[dict]:
    """Fetch today's trending Product Hunt posts via their RSS feed."""
    xml = _get("https://www.producthunt.com/feed", as_json=False)
    if not xml:
        return []
    items = re.findall(r'<item>(.*?)</item>', xml, re.DOTALL)
    results = []
    for item in items[:limit]:
        title = re.search(r'<title><!\[CDATA\[(.*?)\]\]></title>', item)
        link  = re.search(r'<link>(.*?)</link>', item)
        desc  = re.search(r'<description><!\[CDATA\[(.*?)\]\]></description>', item)
        if title:
            results.append({
                "title": title.group(1).strip(),
                "url": link.group(1).strip() if link else "",
                "description": re.sub(r'<[^>]+>', '', desc.group(1)).strip()[:150] if desc else "",
            })
    return results


# ── Main aggregator ───────────────────────────────────────────────────────────

def scrape_all(focus: str = "developer tools") -> str:
    """
    Aggregate all sources in parallel. Returns a formatted text block for Claude.
    focus: hint for what niche we care about (passed through to the caller's prompt)
    """
    def _safe(fn, *args, label=""):
        try:
            return fn(*args)
        except Exception as e:
            log.debug("%s failed: %s", label, e)
            return None

    sources = [
        ("HN_TOP",     lambda: _safe(fetch_hn_top, 12, label="HN top")),
        ("HN_ASK",     lambda: _safe(fetch_hn_ask, 6, label="HN ask")),
        ("GH_PY",      lambda: _safe(fetch_github_trending, "python", "weekly", label="GitHub py")),
        ("GH_ALL",     lambda: _safe(fetch_github_trending, "", "daily", label="GitHub all")),
        ("LOBSTERS",   lambda: _safe(fetch_lobsters, 10, label="Lobsters")),
        ("DEVTO",      lambda: _safe(fetch_devto, 8, label="Dev.to")),
        ("PH",         lambda: _safe(fetch_producthunt_rss, 8, label="Product Hunt")),
    ]

    raw: dict = {}
    with ThreadPoolExecutor(max_workers=7) as pool:
        futs = {pool.submit(fn): key for key, fn in sources}
        for fut in as_completed(futs):
            raw[futs[fut]] = fut.result()

    sections = []

    if raw.get("HN_TOP"):
        lines = [f"  · [{s['score']}↑ {s['comments']}💬] {s['title']}" for s in raw["HN_TOP"]]
        sections.append("=== HACKER NEWS TOP ===\n" + "\n".join(lines))

    if raw.get("HN_ASK"):
        lines = [f"  · [{s['score']}↑] {s['title']}" for s in raw["HN_ASK"]]
        sections.append("=== ASK HN (pain points / needs) ===\n" + "\n".join(lines))

    if raw.get("GH_PY"):
        lines = [f"  · {r['repo']} — {r['description'][:80]}" for r in raw["GH_PY"][:8]]
        sections.append("=== GITHUB TRENDING (Python, weekly) ===\n" + "\n".join(lines))

    if raw.get("GH_ALL"):
        lines = [f"  · {r['repo']} — {r['description'][:80]}" for r in raw["GH_ALL"][:6]]
        sections.append("=== GITHUB TRENDING (all languages, today) ===\n" + "\n".join(lines))

    if raw.get("LOBSTERS"):
        lines = [f"  · [{s['score']}↑] {s['title']} [{s['tags']}]" for s in raw["LOBSTERS"]]
        sections.append("=== LOBSTE.RS (hottest) ===\n" + "\n".join(lines))

    if raw.get("DEVTO"):
        lines = [f"  · [{s['reactions']}❤] {s['title']} [{s['tags']}]" for s in raw["DEVTO"]]
        sections.append("=== DEV.TO (trending) ===\n" + "\n".join(lines))

    if raw.get("PH"):
        lines = [f"  · {p['title']} — {p['description'][:80]}" for p in raw["PH"]]
        sections.append("=== PRODUCT HUNT (trending) ===\n" + "\n".join(lines))

    ts = datetime.now().strftime("%Y-%m-%d %H:%M")
    header = f"[Scraped {ts}] Focus: {focus}\n\n"
    return header + "\n\n".join(sections) if sections else "No data fetched."
