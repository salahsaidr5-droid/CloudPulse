#!/usr/bin/env python3
"""Pull Medium tag RSS feeds, keep the last N days, render FEED.md, notify Telegram grouped by tag."""
import html
import json
import os
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).parent
FEEDS = ROOT / "feeds.txt"
DB = ROOT / "data" / "posts.json"
OUT = ROOT / "FEED.md"
KEYWORDS = ROOT / "keywords.txt"   # optional: one keyword per line, empty = send everything
KEEP_DAYS = 30
MAX_NOTIFY = 30
FRESH_HOURS = 48
TG_LIMIT = 3800                    # Telegram max is 4096, keep a safety margin
UA = "Mozilla/5.0 (compatible; cloud-writeups-feed/1.0)"


def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


def parse(xml_bytes: bytes):
    root = ET.fromstring(xml_bytes)
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").split("?")[0].strip()
        if not title or not link:
            continue
        try:
            dt = parsedate_to_datetime(item.findtext("pubDate")).astimezone(timezone.utc)
        except Exception:
            dt = datetime.now(timezone.utc)
        yield title, link, dt


def is_english(title: str) -> bool:
    """Reject titles containing non-ASCII letters (Turkish, Arabic, Cyrillic, accents...).
    Typographic punctuation (’ “ ” — emoji) is allowed."""
    return not any(c.isalpha() and ord(c) > 127 for c in title)


def load_tags():
    return [
        l.strip()
        for l in FEEDS.read_text().splitlines()
        if l.strip() and not l.strip().startswith("#")
    ]


def load_keywords():
    if not KEYWORDS.exists():
        return []
    return [
        l.strip().lower()
        for l in KEYWORDS.read_text().splitlines()
        if l.strip() and not l.strip().startswith("#")
    ]


def group_by_tag(items, tag_order):
    """items: list of (title, link, tags). Each post appears ONCE, under its first matching tag
    (by feeds.txt order). Other tags are shown next to the title."""
    rank = {t: i for i, t in enumerate(tag_order)}
    groups = {}
    for title, link, tags in items:
        tags = sorted(tags, key=lambda t: rank.get(t, 999))
        groups.setdefault(tags[0], []).append((title, link, tags[1:]))
    return sorted(groups.items(), key=lambda kv: rank.get(kv[0], 999))


def build_messages(items, tag_order):
    """Return a list of Telegram HTML messages (split if too long)."""
    items = items[:MAX_NOTIFY]
    header = f"<b>CloudPulse: {len(items)} new</b>"
    blocks = []
    for tag, posts in group_by_tag(items, tag_order):
        lines = [f"\U0001F4C2 <b>{html.escape(tag.upper())}</b> ({len(posts)})"]
        for title, link, others in posts:
            extra = f" <i>· {html.escape(', '.join(others))}</i>" if others else ""
            lines.append(f'• <a href="{html.escape(link)}">{html.escape(title[:110])}</a>{extra}')
        blocks.append("\n".join(lines))

    messages, current = [], header
    for block in blocks:
        if len(current) + len(block) + 2 > TG_LIMIT:
            messages.append(current)
            current = block
        else:
            current += "\n\n" + block
    messages.append(current)
    return messages


def notify(items, tag_order):
    """Send Telegram digest grouped by tag. Skipped if secrets are not set."""
    token = os.environ.get("TG_BOT_TOKEN")
    chat = os.environ.get("TG_CHAT_ID")
    if not (token and chat and items):
        return
    for text in build_messages(items, tag_order):
        data = urllib.parse.urlencode({
            "chat_id": chat,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        }).encode()
        try:
            urllib.request.urlopen(
                urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data),
                timeout=30,
            )
            print("telegram: message sent")
        except Exception as e:
            print(f"telegram FAIL: {e}")
        time.sleep(1)


def esc(s: str) -> str:
    return s.replace("[", "(").replace("]", ")").replace("|", "/")


def render(db: dict) -> str:
    posts = sorted(db.items(), key=lambda kv: kv[1]["date"], reverse=True)
    lines = [
        "# Cloud / DevOps / Cloud Security Writeups",
        "",
        f"_Last updated: {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC · "
        f"{len(posts)} posts from the last {KEEP_DAYS} days_",
        "",
    ]
    current_day = None
    for link, p in posts:
        day = p["date"][:10]
        if day != current_day:
            current_day = day
            lines += ["", f"## {day}", ""]
        tags = " ".join(f"`{t}`" for t in sorted(p["tags"]))
        lines.append(f"- [{esc(p['title'])}]({link}) · {tags}")
    return "\n".join(lines) + "\n"


def main():
    db = json.loads(DB.read_text()) if DB.exists() else {}
    first_run = not db
    fresh_after = datetime.now(timezone.utc) - timedelta(hours=FRESH_HOURS)
    new_items = {}          # link -> title
    tag_order = load_tags()

    for tag in tag_order:
        url = f"https://medium.com/feed/tag/{tag}"
        try:
            for title, link, dt in parse(fetch(url)):
                if not is_english(title):
                    continue
                if link not in db and dt >= fresh_after:
                    new_items[link] = title
                entry = db.setdefault(
                    link, {"title": title, "date": dt.isoformat(), "tags": []}
                )
                if tag not in entry["tags"]:
                    entry["tags"].append(tag)
            print(f"ok   {tag}")
        except Exception as e:
            print(f"FAIL {tag}: {e}")
        time.sleep(1)

    cutoff = (datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)).isoformat()
    db = {k: v for k, v in db.items() if v["date"] >= cutoff}

    DB.parent.mkdir(exist_ok=True)
    DB.write_text(json.dumps(db, indent=1, ensure_ascii=False))
    OUT.write_text(render(db))
    print(f"{len(db)} posts written to {OUT.name}")

    # Tags are read from db AFTER the loop, so a post that appears in several tags
    # carries all of them.
    kws = load_keywords()
    to_send = [
        (t, l, db[l]["tags"]) for l, t in new_items.items()
        if l in db and (not kws or any(k in t.lower() for k in kws))
    ]
    if not first_run:
        notify(to_send, tag_order)


if __name__ == "__main__":
    main()
