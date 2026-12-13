"""Trend scanner: collect AI/tech trends, filter, score, save the best as 'idea' rows.

  python workers/trend_scan.py --dry    prints the ranking, needs no database
  python workers/trend_scan.py          saves new ideas to Postgres (DATABASE_URL)
Run from the repo root so config.yaml is found.
"""
import datetime as dt
import json
import os
import re
import sys
import time
from collections import defaultdict

import feedparser
import requests
import yaml

UA = "reel-bot/0.1 (personal project)"
CFG = yaml.safe_load(open("config.yaml", encoding="utf-8"))


def words_re(words):
    return re.compile(r"\b(" + "|".join(re.escape(w) for w in words) + r")\b", re.I)


INCLUDE = words_re(CFG["include_keywords"])
BLOCK = words_re(CFG["blocklist"])
ENTITIES = [(e, words_re([e])) for e in CFG["entities"]]


def ranked(items, source):
    """Score each item by its position in the source's own ranking (1.0 = top)."""
    n = max(len(items), 1)
    return [{**it, "source": source, "rank": 1 - i / n} for i, it in enumerate(items)]


def hn_item(h):
    return {"title": h["title"],
            "url": h.get("url") or f"https://news.ycombinator.com/item?id={h['objectID']}"}


def hackernews():
    r = requests.get("https://hn.algolia.com/api/v1/search", headers={"User-Agent": UA},
                     params={"tags": "front_page", "hitsPerPage": 40}, timeout=20)
    r.raise_for_status()
    return ranked([hn_item(h) for h in r.json()["hits"] if h.get("title")], "hackernews")


def hackernews_ai():
    """Search HN for recent AI/tech stories, one query at a time, keep each title's best rank."""
    since = int(time.time()) - 36 * 3600
    best = {}
    for q in CFG["hn_queries"]:
        r = requests.get("https://hn.algolia.com/api/v1/search", headers={"User-Agent": UA},
                         params={"query": q, "tags": "story", "hitsPerPage": 15,
                                 "numericFilters": f"created_at_i>{since},points>30"}, timeout=20)
        r.raise_for_status()
        hits = [h for h in r.json()["hits"] if h.get("title")]
        for it in ranked([hn_item(h) for h in hits], "hackernews"):
            if it["title"] not in best or it["rank"] > best[it["title"]]["rank"]:
                best[it["title"]] = it
    return list(best.values())


def github():
    since = (dt.date.today() - dt.timedelta(days=7)).isoformat()
    headers = {"User-Agent": UA}
    if os.getenv("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['GITHUB_TOKEN']}"
    r = requests.get("https://api.github.com/search/repositories", headers=headers, timeout=20,
                     params={"q": f"created:>{since} topic:llm", "sort": "stars",
                             "order": "desc", "per_page": 20})
    r.raise_for_status()
    items = [{"title": f"{i['full_name']}: {(i['description'] or '')[:100]}", "url": i["html_url"]}
             for i in r.json()["items"]]
    return ranked(items, "github")


def google_trends():
    feed = feedparser.parse(
        f"https://trends.google.com/trending/rss?geo={CFG['google_trends_geo']}", agent=UA)
    return ranked([{"title": e.title, "url": e.link} for e in feed.entries], "google_trends")


def reddit():
    out = []
    for sub in CFG["sources"]["reddit"]:
        feed = feedparser.parse(f"https://www.reddit.com/r/{sub}/top/.rss?t=day", agent=UA)
        out += ranked([{"title": e.title, "url": e.link} for e in feed.entries[:15]], "reddit")
    return out


FETCHERS = {"hackernews": hackernews, "hackernews_ai": hackernews_ai, "github": github,
            "google_trends": google_trends, "reddit": reddit}


def topic_key(title):
    for name, rx in ENTITIES:
        if rx.search(title[:80]):
            return name
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", title.lower()).split()[:5])


def score_items(items):
    keep = [i for i in items if INCLUDE.search(i["title"]) and not BLOCK.search(i["title"])]
    print(f"kept {len(keep)} of {len(items)} items after filters")
    clusters = defaultdict(list)
    for it in keep:
        clusters[topic_key(it["title"])].append(it)
    weights = CFG.get("source_weights", {})
    ideas = []
    for key, its in clusters.items():
        best = {}
        for it in its:
            best[it["source"]] = max(best.get(it["source"], 0), it["rank"])
        text = " ".join(i["title"] for i in its).lower()
        score = sum(r * weights.get(s, 0.5) for s, r in best.items())
        score += sum(w for k, w in CFG["boost_keywords"].items() if k in text)
        lead = max(its, key=lambda i: i["rank"] * weights.get(i["source"], 0.5))
        ideas.append({"key": key, "topic": lead["title"], "score": round(score, 3),
                      "sources": [{"source": i["source"], "title": i["title"], "url": i["url"]}
                                  for i in its]})
    return sorted(ideas, key=lambda x: x["score"], reverse=True)


def save(ideas):
    import psycopg
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        conn.execute("update reels set status='expired' "
                     "where status='idea' and created_at < now() - interval '2 days'")
        rows = conn.execute("select topic_key from reels "
                            "where created_at > now() - make_interval(days => %s)",
                            (CFG["dedupe_days"],)).fetchall()
        seen = {r[0] for r in rows}
        added = 0
        for idea in ideas:
            if added >= CFG["ideas_per_run"]:
                break
            if idea["key"] in seen:
                continue
            conn.execute("insert into reels (topic, topic_key, score, sources, status) "
                         "values (%s, %s, %s, %s::jsonb, 'idea')",
                         (idea["topic"], idea["key"], idea["score"], json.dumps(idea["sources"])))
            added += 1
        print(f"saved {added} new ideas")


def main():
    if CFG["kill_switch"]:
        print("kill switch is on, exiting")
        return
    items = []
    for name, fn in FETCHERS.items():
        if not CFG["sources"].get(name):
            continue
        try:
            got = fn()
            print(f"{name}: {len(got)} items")
            items += got
        except Exception as e:
            print(f"{name} failed: {e}")
    ideas = score_items(items)
    if "--dry" in sys.argv:
        for i in ideas[:CFG["ideas_per_run"] * 2]:
            print(f"{i['score']:.2f}  [{i['key']}]  {i['topic'][:110]}")
        return
    save(ideas)


if __name__ == "__main__":
    main()
