#!/usr/bin/env python3
"""
RSS/Atom feed fetcher for the digest engine with told-item tracking.

Fetches and parses RSS and Atom feeds using the stdlib XML parser.
Returns structured items for the agent to filter and compose into digests.
Digest JSON includes a failed list of feed URLs and fetch or XML parse errors,
empty when every feed succeeds. Items from successful feeds remain available.
Text output reports errors on stderr.
Fetching and checking URLs leave told history unchanged. The latest fetch
replaces pending feed items; subsequent URL checks append pending candidates.
A scheduled run calls --told NAME as its last step after judging the items,
recording every pending candidate, including items it leaves out of the digest.

Usage:
  feed_fetch.py                          — fetch all digests (dedup on)
  feed_fetch.py --digest Boxing          — fetch feeds for one digest
  feed_fetch.py --digest Boxing --check-urls URL ... — filter search URLs without marking told
  feed_fetch.py --told Boxing            — record pending feed items and URLs as told
  feed_fetch.py --url <feed_url>         — fetch a single feed URL (no dedup)
  feed_fetch.py --list                   — list configured digests and feeds
  feed_fetch.py --days 7                 — override the freshness window for this run
  feed_fetch.py --json                   — output as JSON
  feed_fetch.py --include-seen           — show all items (ignore dedup)
  feed_fetch.py --reset Boxing           — clear seen history for a digest
  feed_fetch.py --seen-stats             — show dedup stats per digest

Config: workspace/skills-data/digest-engine/digests.json
Seen data: skills-data/digest-engine/seen/DIGEST_NAME.json
Pending data: skills-data/digest-engine/pending/DIGEST_NAME.json

This script handles the RSS/Atom parsing that web_fetch does poorly. The
agent calls it for feed items, then handles web_search terms and filtering.
"""

import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).absolute().parent
SKILL_DIR = SCRIPT_DIR.parent

WORKSPACE = os.environ.get("WORKSPACE", "")
if not WORKSPACE:
    WORKSPACE = str(SKILL_DIR.parent.parent)

SKILL_DATA = Path(os.environ.get(
    "SKILL_DATA", str(Path(WORKSPACE) / "skills-data" / "digest-engine"),
))
# Skill-specific config lives in the skill's own data dir; config/ holds
# core data that skills read, such as location.json.
DIGESTS_FILE = SKILL_DATA / "digests.json"
SEEN_DIR = SKILL_DATA / "seen"

USER_AGENT = "faffmonkey"

SEEN_MAX_AGE_DAYS = 90

# Freshness window for a digest that does not set its own "days".
DEFAULT_DAYS = 7


# --- Seen item tracking ---

def _seen_path(digest_name):
    safe_name = re.sub(r'[^a-zA-Z0-9_-]', '_', digest_name.lower())
    return SEEN_DIR / f"{safe_name}.json"


def load_seen(digest_name):
    """
    Load seen items for a digest.
    Keys are item hashes or URL hashes prefixed with "url:".
    """
    path = _seen_path(digest_name)
    if not path.is_file():
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            return _prune_seen(json.load(f))
    except (json.JSONDecodeError, OSError) as e:
        print(f"Warning: Could not read {path}: {e}", file=sys.stderr)
        return {}


def _prune_seen(seen: dict) -> dict:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=SEEN_MAX_AGE_DAYS)).date().isoformat()
    return {k: v for k, v in seen.items() if v.get("last_seen", "") >= cutoff}


def save_seen(digest_name, seen) -> bool:
    """Save told history, pruning old entries. Return whether it was saved."""
    SEEN_DIR.mkdir(parents=True, exist_ok=True)
    path = _seen_path(digest_name)

    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(_prune_seen(seen), f, indent=2)
    except OSError as e:
        print(f"Warning: Could not write {path}: {e}", file=sys.stderr)
        return False
    return True


def _pending_path(digest_name: str) -> Path:
    return SKILL_DATA / "pending" / _seen_path(digest_name).name


def _load_pending(digest_name: str) -> list[dict[str, str]]:
    """Read candidates without treating them as told."""
    path = _pending_path(digest_name)
    try:
        items = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (json.JSONDecodeError, OSError) as e:
        sys.exit(f"Cannot read {path}: {e}")
    return items


def _save_pending(digest_name: str, items: list[dict]) -> None:
    """Keep only identity fields needed when --told commits the candidates."""
    path = _pending_path(digest_name)
    candidates = [{key: item.get(key) or "" for key in ("title", "link", "guid")} for item in items]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(candidates), encoding="utf-8")
        temporary.replace(path)
    except OSError as e:
        sys.exit(f"Cannot write {path}: {e}")


def reset_seen(digest_name):
    _pending_path(digest_name).unlink(missing_ok=True)
    path = _seen_path(digest_name)
    if path.is_file():
        path.unlink()
        print(f"Cleared seen history: {path}")
    else:
        print(f"No seen history found for: {digest_name}")


def item_hash(item):
    """Generate a stable hash for an item. Uses guid, falling back to title+link."""
    key = item.get("guid") or f"{item.get('title', '')}|{item.get('link', '')}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def _url_hash(url: str) -> str | None:
    """Use the same page identity for feed links and search results."""
    try:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return None
    except ValueError:
        return None
    userinfo, separator, host = parts.netloc.rpartition("@")
    host = host.lower().removeprefix("www.")
    query = urllib.parse.urlencode([
        (key, value) for key, value in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if not key.startswith("utm_")
    ])
    canonical = urllib.parse.urlunsplit((
        "", f"{userinfo}{separator}{host}", parts.path.rstrip("/"), query, "",
    ))
    return "url:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def mark_seen(seen, items):
    """Record items as told using today's date. Return the updated history."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    for item in items:
        url_key = _url_hash(item.get("link") or "")
        keys = [item_hash(item)]
        if url_key is not None:
            keys.append(url_key)
        for key in keys:
            if key in seen:
                seen[key]["last_seen"] = now
            else:
                seen[key] = {
                    "title": (item.get("title") or "")[:100],
                    "first_seen": now,
                    "last_seen": now,
                }
    return seen


def filter_unseen(items, seen):
    """Filter items to only those not in the seen set. Returns (new_items, seen_count)."""
    new_items = []
    seen_count = 0
    page_keys = set(seen)
    for item in items:
        h = item_hash(item)
        url_key = _url_hash(item.get("link") or "")
        if h in seen or (url_key is not None and url_key in page_keys):
            seen_count += 1
        else:
            new_items.append(item)
        if url_key is not None:
            page_keys.add(url_key)
    return new_items, seen_count


# --- Feed fetching and parsing ---

def load_digests():
    if not DIGESTS_FILE.is_file():
        print(f"Config not found: {DIGESTS_FILE}", file=sys.stderr)
        return []
    try:
        with open(DIGESTS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        print(f"Cannot read {DIGESTS_FILE}: {e}", file=sys.stderr)
        return []
    if not isinstance(data, dict):
        print(f"{DIGESTS_FILE} must contain a JSON object", file=sys.stderr)
        return []
    digests = data.get("digests", [])
    return digests if isinstance(digests, list) else []


def fetch_feed(url: str, failed: list[dict[str, str]] | None = None) -> bytes | None:
    """Return feed bytes or None, reporting errors to stderr and optionally failed."""
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
    }
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        error = f"HTTP {e.code} fetching {url}"
    except Exception as e:
        error = f"Error fetching {url}: {e}"
    print(f"  {error}", file=sys.stderr)
    if failed is not None:
        failed.append({"url": url, "error": error})
    return None


def _get_text(element, tag, ns=""):
    if ns:
        child = element.find(f"{{{ns}}}{tag}")
    else:
        child = element.find(tag)
    if child is not None and child.text:
        return child.text.strip()
    return ""


def _get_link(element, ns=""):
    """Extract link from element — handles both RSS and Atom patterns."""
    if ns:
        link_el = element.find(f"{{{ns}}}link")
    else:
        link_el = element.find("link")

    if link_el is not None:
        href = link_el.get("href", "")
        if href:
            return href
        if link_el.text:
            return link_el.text.strip()
    return ""


def _parse_date(date_str):
    if not date_str:
        return None

    for parse in (parsedate_to_datetime, datetime.fromisoformat):
        try:
            dt = parse(date_str)
        except Exception:
            continue
        # Both parsers return naive datetimes for a bare date or a -0000
        # offset, and the freshness cutoff is aware, so normalise to UTC.
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt

    return None


def _clean_html(text):
    if not text:
        return ""
    clean = re.sub(r'<[^>]+>', ' ', text)
    clean = re.sub(r'\s+', ' ', clean).strip()
    return clean


def parse_feed(
    xml_bytes: bytes | None, source_url: str = "", failed: list[dict[str, str]] | None = None,
) -> list[dict]:
    """Auto-detect RSS or Atom, reporting XML errors to stderr and optionally failed.

    Missing bytes return no items without adding a second failure for a fetch error.
    """
    if xml_bytes is None:
        return []

    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as e:
        error = f"XML parse error for {source_url}: {e}"
        print(f"  {error}", file=sys.stderr)
        if failed is not None:
            failed.append({"url": source_url, "error": error})
        return []

    tag = root.tag.lower()

    if "rss" in tag or root.find("channel") is not None:
        return _parse_rss(root, source_url)
    elif "feed" in tag:
        return _parse_atom(root, source_url)
    else:
        items = _parse_rss(root, source_url)
        if items:
            return items
        return _parse_atom(root, source_url)


def _parse_rss(root, source_url):
    items = []
    channel = root.find("channel")
    if channel is None:
        channel = root

    feed_title = _get_text(channel, "title") or source_url

    for item in channel.findall("item"):
        title = _get_text(item, "title")
        link = _get_text(item, "link") or _get_link(item)
        description = _get_text(item, "description")
        pub_date = _get_text(item, "pubDate")
        guid = _get_text(item, "guid")
        author = _get_text(item, "author") or _get_text(item, "{http://purl.org/dc/elements/1.1/}creator")

        items.append({
            "title": title,
            "link": link,
            "description": _clean_html(description)[:300],
            "date_str": pub_date,
            "date": _parse_date(pub_date),
            "author": author,
            "guid": guid or link,
            "feed": feed_title,
            "source_url": source_url,
        })

    return items


def _parse_atom(root, source_url):
    items = []
    tag = root.tag
    ns = ""
    if tag.startswith("{"):
        ns = tag[1:tag.index("}")]

    feed_title = _get_text(root, "title", ns) or source_url

    entry_tag = f"{{{ns}}}entry" if ns else "entry"
    for entry in root.findall(entry_tag):
        title = _get_text(entry, "title", ns)
        link = _get_link(entry, ns)
        updated = _get_text(entry, "updated", ns)
        published = _get_text(entry, "published", ns)
        entry_id = _get_text(entry, "id", ns)
        content = _get_text(entry, "content", ns) or _get_text(entry, "summary", ns)

        author = ""
        author_tag = f"{{{ns}}}author" if ns else "author"
        author_el = entry.find(author_tag)
        if author_el is not None:
            author = _get_text(author_el, "name", ns)

        date_str = published or updated
        items.append({
            "title": title,
            "link": link,
            "description": _clean_html(content)[:300],
            "date_str": date_str,
            "date": _parse_date(date_str),
            "author": author,
            "guid": entry_id or link,
            "feed": feed_title,
            "source_url": source_url,
        })

    return items


def digest_days(digest, override=None):
    """The freshness window for a digest, in days.

    A --days flag wins, then the digest's own "days", then DEFAULT_DAYS.
    A "days" that is not a positive integer is reported and ignored rather
    than silently widening the window to everything.
    """
    if override:
        return override
    days = digest.get("days")
    if isinstance(days, int) and not isinstance(days, bool) and days > 0:
        return days
    if days is not None:
        print(
            f"  {digest.get('name', '?')}: \"days\" must be a positive integer, "
            f"got {days!r}; using {DEFAULT_DAYS}",
            file=sys.stderr,
        )
    return DEFAULT_DAYS


def fetch_digest_feeds(
    digest: dict, days: int | None = None, failed: list[dict[str, str]] | None = None,
) -> list[dict]:
    """Fetch all RSS feeds for a digest, within its freshness window.

    Return successful items and append each fetch or XML error to failed when supplied.
    """
    rss_urls = digest.get("sources", {}).get("rss", [])
    all_items = []

    cutoff = datetime.now(timezone.utc) - timedelta(days=digest_days(digest, days))

    for url in rss_urls:
        print(f"  Fetching: {url}", file=sys.stderr)
        xml_bytes = fetch_feed(url, failed=failed)
        items = parse_feed(xml_bytes, source_url=url, failed=failed)

        for item in items:
            if item["date"] and item["date"] < cutoff:
                continue
            all_items.append(item)

    all_items.sort(key=lambda x: x["date"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return all_items


def format_items(items, max_items=None):
    if not items:
        print("  No items found.")
        return

    shown = 0
    for item in items:
        if max_items and shown >= max_items:
            remaining = len(items) - shown
            if remaining > 0:
                print(f"\n  ... and {remaining} more items")
            break

        date_display = item["date"].strftime("%Y-%m-%d") if item["date"] else "no date"
        print(f"\n  [{date_display}] {item['title']}")
        if item["link"]:
            print(f"    {item['link']}")
        if item["description"]:
            desc = item["description"][:150]
            print(f"    {desc}{'...' if len(item['description']) > 150 else ''}")
        shown += 1


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Digest feed fetcher with dedup")
    parser.add_argument("--digest", type=str, help="Fetch digest feeds without marking items told")
    parser.add_argument("--check-urls", nargs="*", metavar="URL", help="Return unseen URLs in input order for --digest, without marking told")
    parser.add_argument("--told", type=str, metavar="NAME", help="Record the latest fetch and all URLs checked since it as told, as the scheduled run's last step")
    parser.add_argument("--url", type=str, help="Fetch a single feed URL (no dedup)")
    parser.add_argument("--days", type=int, help="Override the digest's freshness window (days)")
    parser.add_argument("--list", action="store_true", help="List configured digests")
    parser.add_argument("--json", action="store_true", help="Output as JSON")
    parser.add_argument("--max", type=int, default=20, help="Max items to show (default: 20)")
    parser.add_argument("--include-seen", action="store_true", help="Show all items including previously seen")
    parser.add_argument("--reset", type=str, metavar="DIGEST", help="Clear seen history for a digest")
    parser.add_argument("--seen-stats", action="store_true", help="Show dedup stats per digest")

    args = parser.parse_args()

    if args.reset:
        reset_seen(args.reset)
        sys.exit(0)

    if args.told:
        if not any(d["name"].lower() == args.told.lower() for d in load_digests()):
            print(f"No digest named: {args.told}")
            sys.exit(1)
        pending = _load_pending(args.told)
        if pending and not save_seen(args.told, mark_seen(load_seen(args.told), pending)):
            sys.exit(1)
        _pending_path(args.told).unlink(missing_ok=True)
        sys.exit(0)

    if args.check_urls is not None and not args.digest:
        parser.error("--check-urls requires --digest NAME")

    if args.check_urls is None and args.seen_stats:
        digests = load_digests()
        for d in digests:
            seen = load_seen(d["name"])
            if seen:
                dates = [v.get("first_seen", "") for v in seen.values()]
                oldest = min(dates)
                newest = max(dates)
                print(f"{d['name']:20s}  {len(seen):>4} seen items  (oldest: {oldest}, newest: {newest})")
            else:
                print(f"{d['name']:20s}     0 seen items")
        print(f"\nSeen data location: {SEEN_DIR}")
        sys.exit(0)

    if args.check_urls is None and args.url:
        print(f"Fetching: {args.url}", file=sys.stderr)
        xml_bytes = fetch_feed(args.url)
        items = parse_feed(xml_bytes, source_url=args.url)

        if args.days:
            cutoff = datetime.now(timezone.utc) - timedelta(days=args.days)
            items = [i for i in items if not i["date"] or i["date"] >= cutoff]

        if args.json:
            serialisable = [{k: (v.isoformat() if isinstance(v, datetime) else v)
                            for k, v in item.items()} for item in items]
            print(json.dumps(serialisable, indent=2))
        else:
            print(f"Feed: {items[0]['feed'] if items else 'unknown'} ({len(items)} items)")
            format_items(items, max_items=args.max)
        sys.exit(0)

    digests = load_digests()

    if args.check_urls is None and args.list:
        if not digests:
            print("No digests configured.")
        else:
            for d in digests:
                rss = d.get("sources", {}).get("rss", [])
                web = d.get("sources", {}).get("web_search", [])
                seen = load_seen(d["name"])
                print(
                    f"\n{d['name']} (window: {digest_days(d)} days, {len(seen)} seen)"
                )
                if rss:
                    print(f"  RSS feeds ({len(rss)}):")
                    for url in rss:
                        print(f"    {url}")
                if web:
                    print(f"  Web searches ({len(web)}):")
                    for q in web:
                        print(f"    \"{q}\"")
                print(f"  Filter: {d.get('filter', 'none')}")
        sys.exit(0)

    if args.digest:
        digests = [d for d in digests if d["name"].lower() == args.digest.lower()]
        if not digests:
            print(f"No digest named: {args.digest}")
            sys.exit(1)

    if args.check_urls is not None:
        for url in args.check_urls:
            if _url_hash(url) is None:
                parser.error(f"invalid web search URL: {url}")
        digest_name = digests[0]["name"]
        candidates = [{"link": url} for url in args.check_urls]
        seen = load_seen(digest_name)
        unseen, _ = filter_unseen(candidates, seen)
        _save_pending(digest_name, _load_pending(digest_name) + candidates)
        print("\n".join(item["link"] for item in unseen) if unseen else "No unseen URLs.")
        sys.exit(0)

    if not digests:
        print("No digests to process.")
        sys.exit(1)

    for digest in digests:
        print(f"\n{'='*60}", file=sys.stderr)
        print(f"Digest: {digest['name']}", file=sys.stderr)
        print(f"{'='*60}", file=sys.stderr)

        days = digest_days(digest, args.days)
        failed = []
        all_items = fetch_digest_feeds(digest, days=days, failed=failed)

        seen = load_seen(digest["name"])
        if args.include_seen:
            items = all_items
            seen_count = 0
        else:
            items, seen_count = filter_unseen(all_items, seen)

        # Keep the complete latest fetch for --told, including filtered items.
        _save_pending(digest["name"], all_items)

        if seen_count > 0:
            print(f"  Filtered {seen_count} previously seen item(s)", file=sys.stderr)

        if args.json:
            serialisable = [{k: (v.isoformat() if isinstance(v, datetime) else v)
                            for k, v in item.items()} for item in items]
            output = {
                "digest": digest["name"],
                "filter": digest.get("filter", ""),
                "days": days,
                "max_items": digest.get("max_items"),
                "web_searches": digest.get("sources", {}).get("web_search", []),
                "rss_items": serialisable,
                "failed": failed,
                "rss_item_count": len(serialisable),
                "seen_filtered": seen_count,
                "total_fetched": len(all_items),
            }
            print(json.dumps(output, indent=2))
        else:
            new_label = f" ({len(items)} new)" if seen_count > 0 else ""
            print(
                f"\n{digest['name']} — {len(all_items)} RSS items in the last "
                f"{days} days, {seen_count} seen{new_label}"
            )
            if digest.get("sources", {}).get("web_search"):
                searches = digest["sources"]["web_search"]
                print(f"  (also needs {len(searches)} web search(es) — run those separately)")
            format_items(items, max_items=args.max)
