#!/usr/bin/env python3
"""Pull Sunu's Medium posts into _data/medium_posts.json for the /blog/ page.

Medium's RSS feed only carries the ~10 most recent posts, so this script
*merges* the feed into the existing data file instead of replacing it:
older posts stay on the website after they drop out of the feed, and posts
added to the JSON by hand (backfill) are kept as they are.

Run by .github/workflows/medium_posts.yml. Standard library only.

Usage:
  python scripts/update_medium_posts.py                 # fetch the live feed
  python scripts/update_medium_posts.py --feed-file x   # parse a saved feed
"""
import argparse
import html
import json
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
import xml.etree.ElementTree as ET

USERNAME = "sunu.wibirama"
FEED_URLS = [
    f"https://medium.com/feed/@{USERNAME}",
    f"https://{USERNAME}.medium.com/feed",
]
DATA_FILE = Path(__file__).resolve().parent.parent / "_data" / "medium_posts.json"
EXCERPT_CHARS = 220
NS = {
    "content": "http://purl.org/rss/1.0/modules/content/",
    "dc": "http://purl.org/dc/elements/1.1/",
    "atom": "http://www.w3.org/2005/Atom",
}


def fetch(url: str) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            # Medium sometimes refuses requests without a browser-like agent.
            "User-Agent": "Mozilla/5.0 (compatible; sunuwibirama.com blog sync)",
            "Accept": "application/rss+xml, application/xml;q=0.9, */*;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read()


def fetch_feed() -> bytes:
    errors = []
    for attempt in range(3):
        for url in FEED_URLS:
            try:
                data = fetch(url)
                if b"<rss" in data[:2000]:
                    return data
                errors.append(f"{url}: response is not RSS")
            except Exception as exc:  # noqa: BLE001 - report and try the next URL
                errors.append(f"{url}: {exc}")
        time.sleep(5 * (attempt + 1))
    raise RuntimeError("Could not fetch the Medium feed:\n  " + "\n  ".join(errors))


class _ContentParser(HTMLParser):
    """Finds the first image and the readable text of a post's HTML body."""

    TEXT_TAGS = {"p", "h3", "h4", "blockquote", "li"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.image = ""
        self.blocks = []
        self._depth = 0
        self._buf = []
        self._skip = 0  # inside figcaption / pre / code

    def handle_starttag(self, tag, attrs):
        if tag == "img" and not self.image:
            src = dict(attrs).get("src") or ""
            # Medium appends a 1x1 tracking pixel ("/_/stat?...") to every item.
            if src.startswith("http") and "/_/stat" not in src:
                self.image = src
        if tag in ("figcaption", "pre", "code"):
            self._skip += 1
        if tag in self.TEXT_TAGS:
            self._depth += 1
            if self._depth == 1:
                self._buf = []
        if tag == "br" and self._depth:
            self._buf.append(" ")

    def handle_endtag(self, tag):
        if tag in ("figcaption", "pre", "code") and self._skip:
            self._skip -= 1
        if tag in self.TEXT_TAGS and self._depth:
            self._depth -= 1
            if self._depth == 0:
                text = re.sub(r"\s+", " ", "".join(self._buf)).strip()
                if text:
                    self.blocks.append(text)

    def handle_data(self, data):
        if self._depth and not self._skip:
            self._buf.append(data)


def make_excerpt(blocks, title):
    norm = lambda s: re.sub(r"\W+", "", s).lower()  # noqa: E731
    parts, length = [], 0
    for block in blocks:
        if norm(block) == norm(title):
            continue  # Medium often repeats the title as the first heading
        parts.append(block)
        length += len(block) + 1
        if length >= EXCERPT_CHARS:
            break
    text = " ".join(parts)
    if len(text) <= EXCERPT_CHARS:
        return text
    cut = text[:EXCERPT_CHARS].rsplit(" ", 1)[0].rstrip(",.;:!?-–— ")
    return cut + "…"


def clean_url(url):
    """Drop Medium's ?source=rss-... tracking query so links stay stable."""
    parts = urlsplit(url.strip())
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def post_id(guid, url):
    m = re.search(r"/p/([0-9a-f]+)", guid or "")
    if m:
        return m.group(1)
    m = re.search(r"-([0-9a-f]{8,})$", urlsplit(url).path)
    return m.group(1) if m else url


def to_iso(value):
    if not value:
        return ""
    value = value.strip()
    try:
        dt = parsedate_to_datetime(value)  # RFC 822 (pubDate)
    except (TypeError, ValueError):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))  # atom:updated
        except ValueError:
            return ""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_feed(xml_bytes):
    root = ET.fromstring(xml_bytes)
    posts = []
    for item in root.iter("item"):
        title = html.unescape((item.findtext("title") or "").strip())
        link = clean_url(item.findtext("link") or "")
        if not title or not link:
            continue
        body = item.findtext("content:encoded", default="", namespaces=NS) or item.findtext("description") or ""
        parser = _ContentParser()
        parser.feed(body)
        guid = item.findtext("guid") or ""
        posts.append(
            {
                "id": post_id(guid, link),
                "title": title,
                "url": link,
                "date": to_iso(item.findtext("pubDate")),
                "updated": to_iso(item.findtext("atom:updated", namespaces=NS)),
                "image": parser.image,
                "excerpt": make_excerpt(parser.blocks, title),
                "tags": [(c.text or "").strip() for c in item.findall("category") if (c.text or "").strip()],
            }
        )
    return posts


def merge(existing, fresh):
    by_id = {p["id"]: p for p in existing}
    for post in fresh:
        old = by_id.get(post["id"], {})
        # Keep anything typed by hand (e.g. a better excerpt) unless the feed has a value.
        merged = {**post, **old, **{k: v for k, v in post.items() if v not in ("", [], None)}}
        if old.get("manual_excerpt"):
            merged["excerpt"] = old["excerpt"]
        by_id[post["id"]] = merged
    return sorted(by_id.values(), key=lambda p: (p.get("date") or "", p["id"]), reverse=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--feed-file", help="parse this saved RSS file instead of downloading")
    ap.add_argument("--data-file", default=str(DATA_FILE))
    args = ap.parse_args()

    xml_bytes = Path(args.feed_file).read_bytes() if args.feed_file else fetch_feed()
    fresh = parse_feed(xml_bytes)
    if not fresh:
        # Never wipe the page because of an odd or empty response.
        sys.exit("The feed had no posts; leaving the data file unchanged.")

    data_path = Path(args.data_file)
    existing = json.loads(data_path.read_text(encoding="utf-8")) if data_path.exists() else []
    merged = merge(existing, fresh)
    new_ids = {p["id"] for p in fresh} - {p["id"] for p in existing}

    out = json.dumps(merged, ensure_ascii=False, indent=2) + "\n"
    if data_path.exists() and data_path.read_text(encoding="utf-8") == out:
        print(f"No changes ({len(merged)} posts on the page).")
        return
    data_path.write_text(out, encoding="utf-8")
    print(f"Wrote {len(merged)} posts to {data_path} ({len(new_ids)} new).")


if __name__ == "__main__":
    main()
