"""Fill `tupaki` / `tupakiSource` in data/releases.json from Tupaki's Telugu movie reviews.

Usage:  python3 tools/tupaki.py [--since YYYY-MM-DD] [--pages N] [--all] [--dry-run]

Reads the review listing on www.tupaki.com (newest first, 4 per page) and each review page. A review gives
its rating at the end ("రేటింగ్ - 2.75/5") and lists the film's English name in its keywords meta tag, so a
title matches when its normalised name equals one of those keywords and the review came out within a few
weeks of the title's theatrical (or, for direct-to-OTT, its OTT) date. Titles that already have a rating are
left alone unless --all is given. Titles with no review stay null; the app then shows no Tupaki tile.

By default it reads 6 listing pages (~24 recent reviews), which is enough for the daily refresh. --since
keeps paging back until reviews are older than that date (use it for a backfill). Review pages are cached in
~/.cache/streamlens/tupaki.json so later runs only fetch new ones.
"""
import difflib
import html
import json
import os
import re
import subprocess
import sys
import time
from datetime import date, timedelta

FEED = os.path.join(os.path.dirname(__file__), "..", "data", "releases.json")
CACHE = os.path.expanduser("~/.cache/streamlens/tupaki.json")
SITE = "https://www.tupaki.com"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36"
RATING = re.compile(r"(?:రేటింగ్|Rating)\s*[-:–]?\s*(\d(?:\.\d{1,2})?)\s*/\s*5")


def fetch(url):
    for attempt in range(3):
        out = subprocess.run(["curl", "-sL", "-m", "30", "-A", UA, url], capture_output=True, text=True)
        if out.returncode == 0 and len(out.stdout) > 1000:
            return out.stdout
        time.sleep(2 + attempt)
    return ""


ORDINALS = {"1st": "first", "2nd": "second", "3rd": "third", "4th": "fourth"}
# Tupaki keywords are often "<name> movie review", "<name> review", "<name> rating"…
SUFFIXES = ("moviereview", "noviereview", "webseriesreview", "seriesreview", "ottreview", "filmreview", "review",
            "movierating", "rating", "telugumovie", "movie", "film", "telugu", "2026", "2025")


def norm(s):
    s = (s or "").lower()
    for k, v in ORDINALS.items():
        s = re.sub(rf"\b{k}\b", v, s)
    return re.sub(r"[^a-z0-9]+", "", s)


def keyword(k):
    n = norm(k)
    stripped = True
    while stripped:
        stripped = False
        for suf in SUFFIXES:
            if n.endswith(suf) and len(n) - len(suf) >= 3:
                n, stripped = n[: -len(suf)], True
    return n


def title_keys(title):
    """The full title, plus the part before a colon or dash ("Ramayana: Part 1" -> "Ramayana")."""
    keys = {norm(title)}
    head = re.split(r"\s*[:(]\s*|\s+[-–]\s+", title)[0]
    if len(norm(head)) >= 4:
        keys.add(norm(head))
    return keys


def same(a, b):
    return a == b or (min(len(a), len(b)) >= 8 and difflib.SequenceMatcher(None, a, b).ratio() >= 0.92)


def listing(page):
    path = "/movies-reviews" if page == 1 else f"/movies-reviews/{page}"
    page_html = fetch(f"{SITE}{path}?pageUrl=/movies-reviews&content_count=4")
    ids = []
    for m in re.finditer(r"/movies-reviews/content-(\d+)", page_html):
        if m.group(1) not in ids:
            ids.append(m.group(1))
    return ids


def meta(page_html, attr, name):
    m = re.search(rf'<meta[^>]*{attr}="{re.escape(name)}"[^>]*content="([^"]*)"', page_html)
    return html.unescape(m.group(1)) if m else ""


def review(cid):
    url = f"{SITE}/movies-reviews/content-{cid}"
    page_html = fetch(url)
    if not page_html:
        return None
    text = html.unescape(re.sub(r"<[^>]+>", " ", page_html))
    ratings = RATING.findall(text)
    names = [k.strip() for k in meta(page_html, "name", "keywords").split(",") if k.strip()]
    return {
        "url": url,
        "date": meta(page_html, "property", "article:published_time")[:10] or None,
        "title": meta(page_html, "property", "og:title"),
        "names": names,
        "rating": float(ratings[-1]) if ratings else None,
    }


def parse(d):
    try:
        return date.fromisoformat(d)
    except (TypeError, ValueError):
        return None


def main():
    args = sys.argv[1:]
    since = parse(args[args.index("--since") + 1]) if "--since" in args else None
    pages = int(args[args.index("--pages") + 1]) if "--pages" in args else (500 if since else 6)
    redo, dry = "--all" in args, "--dry-run" in args

    cache = json.load(open(CACHE)) if os.path.exists(CACHE) else {}
    reviews = []
    for page in range(1, pages + 1):
        ids = listing(page)
        if not ids:
            break
        oldest = None
        for cid in ids:
            if cid not in cache or cache[cid].get("rating") is None:
                r = review(cid)
                if r is None:
                    continue
                cache[cid] = r
                time.sleep(0.5)
            r = cache[cid]
            reviews.append(r)
            d = parse(r["date"])
            oldest = d if oldest is None or (d and d < oldest) else oldest
        if since and oldest and oldest < since:
            break
    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    json.dump(cache, open(CACHE, "w"), ensure_ascii=False, indent=1)
    print(f"tupaki: read {len(reviews)} reviews, back to {min((r['date'] for r in reviews if r['date']), default='-')}")

    rated = [(r, {k for k in map(keyword, r["names"]) if len(k) >= 3}) for r in reviews if r["rating"] is not None]

    feed = json.load(open(FEED))
    filled = []
    for t in feed["titles"]:
        if t.get("tupaki") is not None and not redo:
            continue
        anchor = parse(t.get("theatricalDate")) or parse(t.get("ottDate"))
        if anchor is None:
            continue
        keys = title_keys(t["title"])
        hits = [r for r, kws in rated
                if parse(r["date"]) and anchor - timedelta(days=10) <= parse(r["date"]) <= anchor + timedelta(days=75)
                and any(same(k, tk) for k in kws for tk in keys)]
        if len({r["url"] for r in hits}) != 1:
            if len(hits) > 1:
                print(f"  - {t['title']}: {len(hits)} reviews match, skipped")
            continue
        r = hits[0]
        if t.get("tupaki") != r["rating"] or t.get("tupakiSource") != r["url"]:
            t["tupaki"], t["tupakiSource"] = r["rating"], r["url"]
            filled.append(f"{t['title']} {r['rating']:g}/5")
    for f in filled:
        print(f"  + {f}")
    print(f"tupaki: {len(filled)} titles filled")
    if filled and not dry:
        json.dump(feed, open(FEED, "w"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
