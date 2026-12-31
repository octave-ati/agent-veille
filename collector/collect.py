#!/usr/bin/env python3
"""agent-veille collector.

Collects candidate items for the weekly veille and writes one JSON file per day
to candidates/YYYY-MM-DD.json. It selects nothing: the weekly Claude run reads
these files, reads the finalists in full and writes the edition.

Standard library only, so it runs on a stock GitHub Actions runner.

Usage:
  python collector/collect.py                                  # daily mode
  python collector/collect.py --from 2026-12-07 --to 2026-12-22  # backfill
  python collector/collect.py --validate                       # check sources

Parts of the HTTP, date and feed-parsing helpers are adapted from
joyce04/ai-curation-skills (MIT licence). See NOTICE.
"""

import argparse
import gzip
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
USER_AGENT = "agent-veille-collector/1.0 (+https://github.com/octave-ati/agent-veille)"
HTTP_TIMEOUT = 30
ATOM = "{http://www.w3.org/2005/Atom}"
HN_API = "https://hn.algolia.com/api/v1/search_by_date"
HF_PAPERS = "https://huggingface.co/api/daily_papers"
ARXIV_API = "https://export.arxiv.org/api/query"


# ---------------------------------------------------------------- http

def http_get(url, retries=2, headers=None):
    last = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(
            url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip", **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return raw
        except Exception as exc:  # noqa: BLE001 - reported in errors[]
            last = exc
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
    raise last


def http_json(url, headers=None):
    return json.loads(http_get(url, headers=headers).decode("utf-8", "replace"))


# ---------------------------------------------------------------- text and dates

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")


def clean(text, limit=600):
    if not text:
        return ""
    text = TAG_RE.sub(" ", text)
    for a, b in (("&amp;", "&"), ("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'),
                 ("&#39;", "'"), ("&nbsp;", " ")):
        text = text.replace(a, b)
    return WS_RE.sub(" ", text).strip()[:limit]


def parse_date(text):
    if not text:
        return None
    text = str(text).strip()
    try:
        dt = parsedate_to_datetime(text)
        if dt is not None:
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError, IndexError):
        pass
    iso = text.replace("Z", "+00:00")
    for cand in (iso, iso[:19], iso[:10]):
        try:
            dt = datetime.fromisoformat(cand)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


TRACKING = re.compile(r"^(utm_|ref$|ref_src$|source$|fbclid$|gclid$|mc_cid$|mc_eid$)")


def normalise_url(url):
    """Lower-case host, drop fragments and tracking parameters, drop trailing slash."""
    try:
        p = urllib.parse.urlsplit((url or "").strip())
    except ValueError:
        return (url or "").strip()
    query = urllib.parse.urlencode(
        [(k, v) for k, v in urllib.parse.parse_qsl(p.query) if not TRACKING.match(k)])
    path = p.path.rstrip("/") or "/"
    return urllib.parse.urlunsplit((p.scheme.lower(), p.netloc.lower(), path, query, ""))


# ---------------------------------------------------------------- topic routing

def compile_topics(topics):
    out = {}
    for key, t in topics.items():
        words = [re.escape(w.lower()) for w in t.get("keywords", [])]
        out[key] = re.compile(r"(?<![a-z0-9])(" + "|".join(words) + r")(?![a-z0-9])") if words else None
    return out


def route(text, compiled):
    text = (text or "").lower()
    return sorted(k for k, rx in compiled.items() if rx and rx.search(text))


# ---------------------------------------------------------------- feed parsing

def parse_atom(root):
    out = []
    for e in root.findall(f"{ATOM}entry"):
        link = ""
        for cand in e.findall(f"{ATOM}link"):
            if cand.get("rel", "alternate") == "alternate" or not link:
                link = cand.get("href", "") or link
        out.append({
            "title": clean(e.findtext(f"{ATOM}title"), 300),
            "url": link,
            "date": parse_date(e.findtext(f"{ATOM}published") or e.findtext(f"{ATOM}updated")),
            "body": clean(e.findtext(f"{ATOM}summary") or e.findtext(f"{ATOM}content")),
        })
    return out


def parse_feed(raw):
    """RSS 2.0, RDF or Atom -> list of {title, url, date, body}."""
    root = ET.fromstring(raw)
    out = []
    for item in root.iter():
        if item.tag.split("}")[-1] != "item":
            continue

        def txt(tag, item=item):
            for ch in item:
                if ch.tag.split("}")[-1] == tag:
                    return ch.text or ""
            return ""
        out.append({
            "title": clean(txt("title"), 300),
            "url": (txt("link") or txt("guid")).strip(),
            "date": parse_date(txt("pubDate") or txt("date") or txt("published")),
            "body": clean(txt("description") or txt("encoded") or txt("summary")),
        })
    return out or parse_atom(root)


# ---------------------------------------------------------------- fetchers
# Each fetcher returns (items, stats). stats records the depth of what the source
# returned, before any date filter, so frozen or shallow feeds are visible.

def depth_stats(dates):
    dates = [d for d in dates if d]
    return {
        "returned": len(dates),
        "oldest": min(dates).isoformat() if dates else None,
        "newest": max(dates).isoformat() if dates else None,
    }


LINK_RE = re.compile(r"<link\b[^>]*>", re.I)


def discover_feed(html, base):
    """The feed a blog page declares in its <link rel="alternate"> tags, or None."""
    for tag in LINK_RE.findall(html):
        if re.search(r"application/(rss|atom)\+xml", tag, re.I):
            href = re.search(r"""href=["']?([^"'\s>]+)""", tag, re.I)
            if href:
                return urllib.parse.urljoin(base, href.group(1).replace("&amp;", "&"))
    return None


def get_feed_entries(url):
    """Parse a feed address, or a blog page that declares its feed."""
    raw = http_get(url)
    try:
        return parse_feed(raw)
    except ET.ParseError:
        found = discover_feed(raw.decode("utf-8", "replace"), url)
        if not found or found == url:
            raise ValueError("not a feed, and the page declares none") from None
        return parse_feed(http_get(found))


def fetch_feed(src, start, end):
    entries = get_feed_entries(src["url"])
    stats = depth_stats([e["date"] for e in entries])
    if not entries:
        raise ValueError("parsed 0 entries")
    items = []
    for e in entries:
        if e["date"] is None or not (start <= e["date"] < end):
            continue
        items.append({"title": e["title"], "url": e["url"], "published": e["date"],
                      "excerpt": e["body"]})
    return items, stats


def github_release_entries(repo, start, max_pages):
    """Releases newest first through the REST API, stopping once older than the window."""
    headers = {"Accept": "application/vnd.github+json"}
    if os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['GITHUB_TOKEN']}"
    entries = []
    for page in range(1, max_pages + 1):
        rows = http_json(f"https://api.github.com/repos/{repo}/releases?per_page=100&page={page}", headers)
        for r in rows:
            if r.get("draft"):
                continue
            entries.append({"title": r.get("name") or r.get("tag_name") or "", "url": r.get("html_url", ""),
                            "date": parse_date(r.get("published_at")), "body": clean(r.get("body"))})
        dated = [e["date"] for e in entries if e["date"]]
        if len(rows) < 100 or (dated and min(dated) < start):
            break
    return entries


def fetch_github_releases(src, start, end):
    try:
        entries = github_release_entries(src["repo"], start, src.get("max_pages", 5))
    except Exception:  # noqa: BLE001 - API rate limit: fall back to the public feed
        entries = parse_atom(ET.fromstring(http_get(f"https://github.com/{src['repo']}/releases.atom")))
    stats = depth_stats([e["date"] for e in entries])
    tag_rx = re.compile(src["tag_filter"]) if src.get("tag_filter") else None
    items = []
    for e in entries:
        if e["date"] is None or not (start <= e["date"] < end):
            continue
        if tag_rx and not tag_rx.search(e["title"] + " " + e["url"]):
            continue
        items.append({"title": f"{src['repo']} {e['title']}", "url": e["url"],
                      "published": e["date"], "excerpt": e["body"],
                      "event_key": f"gh:{src['repo'].lower()}@{e['url'].rsplit('/', 1)[-1]}"})
    return items, stats


def fetch_hn(src, start, end):
    """Hacker News stories. The API stops at 1,000 hits a query, so long windows are split."""
    if src.get("queries"):  # one search per phrase over the whole window
        found, dates = {}, []
        for phrase in src["queries"]:
            got, seen = hn_window(src, start, end, phrase)
            found.update({it["discussion_url"]: it for it in got})
            dates.extend(seen)
            time.sleep(0.3)
        return list(found.values()), depth_stats(dates)
    items, dates = [], []
    lo = start
    while lo < end:
        hi = min(lo + timedelta(days=3), end)
        got, seen = hn_window(src, lo, hi)
        items.extend(got)
        dates.extend(seen)
        lo = hi
    return items, depth_stats(dates)


def hn_window(src, start, end, phrase=None):
    items, dates, page = [], [], 0
    extra = {}
    if src.get("url_contains"):  # for example github.com: only links to that site
        extra = {"query": src["url_contains"], "restrictSearchableAttributes": "url"}
    if phrase:
        extra = {"query": f'"{phrase}"', "advancedSyntax": "true", "restrictSearchableAttributes": "title"}
    while page < src.get("max_pages", 10):
        url = HN_API + "?" + urllib.parse.urlencode({
            **extra,
            "tags": "story",
            "numericFilters": (f"created_at_i>={int(start.timestamp())},"
                               f"created_at_i<{int(end.timestamp())},"
                               f"points>={src.get('min_points', 100)}"),
            "hitsPerPage": 200,
            "page": page,
        })
        data = http_json(url)
        for hit in data.get("hits", []):
            stamp = parse_date(hit.get("created_at"))
            dates.append(stamp)
            oid = hit.get("objectID")
            items.append({
                "title": clean(hit.get("title"), 300),
                "url": hit.get("url") or f"https://news.ycombinator.com/item?id={oid}",
                "published": stamp,
                "excerpt": "",
                "discussion_url": f"https://news.ycombinator.com/item?id={oid}",
                "votes": hit.get("points", 0),
                "comments": hit.get("num_comments", 0),
            })
        page += 1
        if page >= data.get("nbPages", 0):
            break
        time.sleep(0.3)
    return items, dates


def fetch_hf_papers(src, start, end):
    items, dates = [], []
    day = start.date()
    while datetime(day.year, day.month, day.day, tzinfo=timezone.utc) < end:
        data = http_json(HF_PAPERS + "?" + urllib.parse.urlencode({"date": day.isoformat(), "limit": 100}))
        for entry in data:
            paper = entry.get("paper") or {}
            stamp = parse_date(entry.get("publishedAt") or paper.get("publishedAt"))
            dates.append(stamp)
            up = paper.get("upvotes") or 0
            if up < src.get("min_upvotes", 20) or stamp is None:
                continue
            pid = paper.get("id")
            items.append({
                "title": clean(paper.get("title") or entry.get("title"), 300),
                "url": f"https://arxiv.org/abs/{pid}",
                "published": stamp,
                "excerpt": clean(paper.get("summary") or entry.get("summary")),
                "discussion_url": f"https://huggingface.co/papers/{pid}",
                "votes": up,
                "event_key": f"arxiv:{pid}",
            })
        day += timedelta(days=1)
        time.sleep(0.3)
    return items, depth_stats(dates)


def fetch_arxiv(src, start, end):
    window = f"submittedDate:[{start:%Y%m%d%H%M} TO {(end - timedelta(minutes=1)):%Y%m%d%H%M}]"
    page_size, cap = 100, src.get("max_results", 1000)
    entries, offset = [], 0
    while offset < cap:
        url = ARXIV_API + "?" + urllib.parse.urlencode({
            "search_query": f"({src['query']}) AND {window}",
            "sortBy": "submittedDate", "sortOrder": "descending",
            "start": offset, "max_results": page_size,
        })
        page = ET.fromstring(http_get(url)).findall(f"{ATOM}entry")
        entries.extend(page)
        time.sleep(3.1)  # arXiv asks for at least 3 seconds between requests
        if len(page) < page_size:
            break
        offset += page_size
    items, dates = [], []
    for e in entries:
        stamp = parse_date(e.findtext(f"{ATOM}published"))
        dates.append(stamp)
        abs_url = (e.findtext(f"{ATOM}id") or "").strip()
        pid = re.sub(r"v\d+$", "", abs_url.rsplit("/abs/", 1)[-1])
        items.append({
            "title": clean(e.findtext(f"{ATOM}title"), 300),
            "url": f"https://arxiv.org/abs/{pid}",
            "published": stamp,
            "excerpt": clean(e.findtext(f"{ATOM}summary")),
            "event_key": f"arxiv:{pid}",
        })
    stats = depth_stats(dates)
    stats["capped"] = len(entries) >= cap
    return items, stats


FETCHERS = {
    "feed": fetch_feed,
    "github_releases": fetch_github_releases,
    "hn": fetch_hn,
    "hf_papers": fetch_hf_papers,
    "arxiv": fetch_arxiv,
}


# ---------------------------------------------------------------- collection

def collect(config, start, end):
    compiled = compile_topics(config["topics"])
    frozen_days = config.get("frozen_after_days", 30)
    now = datetime.now(timezone.utc)
    items, sources, errors = [], {}, []
    for src in config["sources"]:
        if not src.get("enabled", True):
            continue
        sid = src["id"]
        if src["type"] == "weekly_read":
            sources[sid] = {"ok": True, "weekly_read": src["url"], "why": src.get("why", "")}
            continue
        try:
            got, stats = FETCHERS[src["type"]](src, start, end)
        except Exception as exc:  # noqa: BLE001
            errors.append({"source": sid, "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
            sources[sid] = {"ok": False}
            continue
        kept = 0
        for it in got:
            text = f"{it['title']} {it.get('excerpt', '')}"
            matched = route(text, compiled)
            if src.get("topics") == "route":
                if not matched:
                    continue
                topics = matched
            else:
                topics = sorted(set(src["topics"]) | set(matched))
            url = normalise_url(it["url"])
            items.append({
                "id": it.get("event_key") or f"url:{url}",
                "title": it["title"],
                "url": url,
                "published": it["published"].isoformat() if it.get("published") else None,
                "source_id": sid,
                "source": src["name"],
                "tier": src["tier"],
                "topics": topics,
                "votes": it.get("votes"),
                "comments": it.get("comments"),
                "discussion_url": it.get("discussion_url"),
                "excerpt": it.get("excerpt", ""),
            })
            kept += 1
        newest = parse_date(stats.get("newest"))
        frozen = newest is not None and (now - newest).days > frozen_days
        sources[sid] = {"ok": True, "kept": kept, **stats, "frozen": frozen}
    return items, sources, errors


def merge_existing(path, payload, only):
    """Add the results of a few sources to a day file without touching the others."""
    if not os.path.exists(path):
        return payload
    with open(path, encoding="utf-8") as fh:
        old = json.load(fh)
    kept = [i for i in old["items"] if i["source_id"] not in only]
    old["items"] = sorted(kept + payload["items"], key=lambda i: (-(i["votes"] or 0), i["published"] or ""))
    old["sources"] = {**old["sources"], **payload["sources"]}
    old["errors"] = [e for e in old["errors"] if e["source"] not in only] + payload["errors"]
    old["merged_at"] = payload["generated_at"]
    old["merged_sources"] = sorted(set(old.get("merged_sources", [])) | set(only))
    return old


def write_day_files(items, sources, errors, days, mode, out_dir, only=None):
    """Write one file per day. An item goes in the file of its publication day."""
    os.makedirs(out_dir, exist_ok=True)
    now = datetime.now(timezone.utc).isoformat()
    by_day = {d.isoformat(): [] for d in days}
    for it in items:
        key = (it["published"] or "")[:10]
        if mode == "daily":
            key = days[-1].isoformat()  # daily mode: everything seen today goes in today's file
        if key in by_day:
            by_day[key].append(it)
    written = []
    for key, day_items in by_day.items():
        path = os.path.join(out_dir, f"{key}.json")
        payload = {
            "date": key,
            "mode": mode,
            "generated_at": now,
            "votes_observed_at": now,
            "note": ("Candidate pool, not an edition. Vote counts are as observed at generated_at; "
                     "in backfill mode they are later than the day the item appeared."),
            "items": sorted(day_items, key=lambda i: (-(i["votes"] or 0), i["published"] or "")),
            "sources": sources,
            "errors": errors,
        }
        if only:
            payload = merge_existing(path, payload, only)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=1, ensure_ascii=False)
        written.append((path, len(day_items)))
    return written


def to_utc(d):
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)


def main():
    ap = argparse.ArgumentParser(description="Collect veille candidates.")
    ap.add_argument("--config", default=os.path.join(ROOT, "sources.json"))
    ap.add_argument("--from", dest="date_from", help="backfill start date, YYYY-MM-DD")
    ap.add_argument("--to", dest="date_to", help="backfill end date, YYYY-MM-DD (inclusive)")
    ap.add_argument("--out", default=os.path.join(ROOT, "candidates"))
    ap.add_argument("--only", help="comma-separated source ids: collect these and merge them into existing files")
    ap.add_argument("--validate", action="store_true", help="check every source over 30 days")
    args = ap.parse_args()

    with open(args.config, encoding="utf-8") as fh:
        config = json.load(fh)

    only = [x.strip() for x in (args.only or "").split(",") if x.strip()]
    if only:
        unknown = set(only) - {s["id"] for s in config["sources"]}
        if unknown:
            ap.error(f"unknown source ids: {', '.join(sorted(unknown))}")
        if not args.date_from:
            ap.error("--only needs --from")
        config["sources"] = [s for s in config["sources"] if s["id"] in only]

    today = datetime.now(timezone.utc).date()
    if args.validate:
        _, sources, errors = collect(config, to_utc(today - timedelta(days=30)), to_utc(today + timedelta(days=1)))
        for sid, s in sources.items():
            print(f"{sid:28s} {'ok' if s.get('ok') else 'FAILED':6s} returned={s.get('returned')} "
                  f"newest={s.get('newest')} frozen={s.get('frozen')}")
        for e in errors:
            print(f"ERROR {e['source']}: {e['error']}")
        return 0

    if args.date_from:
        first = date.fromisoformat(args.date_from)
        last = date.fromisoformat(args.date_to) if args.date_to else today
        if last < first:
            ap.error("--to is before --from")
        mode = "backfill"
        start, end = to_utc(first), to_utc(last + timedelta(days=1))
        days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    else:
        mode = "daily"
        lookback = config.get("daily_lookback_days", 3)
        start, end = to_utc(today - timedelta(days=lookback - 1)), to_utc(today + timedelta(days=1))
        days = [today]

    items, sources, errors = collect(config, start, end)
    written = write_day_files(items, sources, errors, days, mode, args.out, only)
    ok = sum(1 for s in sources.values() if s.get("ok"))
    print(f"mode={mode} items={len(items)} sources_ok={ok}/{len(sources)} errors={len(errors)}")
    for path, n in written:
        print(f"  {os.path.relpath(path, ROOT)}: {n} items")
    for e in errors:
        print(f"  ERROR {e['source']}: {e['error']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
