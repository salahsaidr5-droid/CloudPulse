#!/usr/bin/env python3
"""Pull Medium tag RSS feeds, keep the last N days, render README.md."""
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
MAX_NOTIFY = 15
FRESH_HOURS = 48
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


def notify(items):
    """Send one Telegram digest message. Skipped if secrets are not set."""
    token = os.environ.get("TG_BOT_TOKEN")
    chat = os.environ.get("TG_CHAT_ID")
    if not (token and chat and items):
        return
    lines = [f"<b>CloudPulse: {len(items)} new</b>", ""]
    for title, link in items[:MAX_NOTIFY]:
        lines.append(f'• <a href="{html.escape(link)}">{html.escape(title[:110])}</a>')
    data = urllib.parse.urlencode({
        "chat_id": chat,
        "text": "\n".join(lines),
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode()
    try:
        urllib.request.urlopen(
            urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data),
            timeout=30,
        )
        print(f"telegram: sent {min(len(items), MAX_NOTIFY)} items")
    except Exception as e:
        print(f"telegram FAIL: {e}")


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
    new_items = {}

    for tag in load_tags():
        url = f"https://medium.com/feed/tag/{tag}"
        try:
            for title, link, dt in parse(fetch(url)):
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

    kws = load_keywords()
    to_send = [
        (t, l) for l, t in new_items.items()
        if not kws or any(k in t.lower() for k in kws)
    ]
    if not first_run:
        notify(to_send)


if __name__ == "__main__":
    main()
