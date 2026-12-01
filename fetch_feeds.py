#!/usr/bin/env python3
"""CloudPulse: pull Medium tag RSS feeds, render FEED.md, and send a Telegram digest
(grouped by tag) to everyone who subscribed to the bot. Runs every 6 hours."""
import html
import json
import os
import time
import urllib.error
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
RECENT = ROOT / "data" / "recent.json"   # ready-made messages the Worker sends to new subscribers
KEYWORDS = ROOT / "keywords.txt"   # one keyword per line, empty = send everything
KEEP_DAYS = 30
MAX_NOTIFY = 30
FRESH_HOURS = 48
TG_LIMIT = 3800                    # Telegram max is 4096, keep a safety margin
UA = "Mozilla/5.0 (compatible; cloud-writeups-feed/1.0)"

# ---------------------------------------------------------------- feeds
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
    Typographic punctuation and emoji are allowed."""
    return not any(c.isalpha() and ord(c) > 127 for c in title)


def _read_list(path: Path, lower=False):
    if not path.exists():
        return []
    out = []
    for l in path.read_text().splitlines():
        l = l.strip()
        if l and not l.startswith("#"):
            out.append(l.lower() if lower else l)
    return out


def load_tags():
    return _read_list(FEEDS)


def load_keywords():
    return _read_list(KEYWORDS, lower=True)


def matches(title: str, kws) -> bool:
    return not kws or any(k in title.lower() for k in kws)


# ------------------------------------------------------------- telegram
def tg_api(token, method, params=None):
    data = urllib.parse.urlencode(params or {}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", data=data)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def tg_send(token, chat_id, text):
    """Returns 'ok', 'blocked' (user blocked/deleted the bot) or 'fail'."""
    try:
        tg_api(token, "sendMessage", {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        })
        return "ok"
    except urllib.error.HTTPError as e:
        print(f"telegram FAIL {chat_id}: HTTP {e.code}")
        return "blocked" if e.code in (400, 403) else "fail"
    except Exception as e:
        print(f"telegram FAIL {chat_id}: {e}")
        return "fail"


def worker_call(path, payload=None):
    """Talk to the Cloudflare Worker that stores subscribers (KV)."""
    base = os.environ["WORKER_URL"].rstrip("/")
    headers = {
        "x-api-key": os.environ["API_KEY"],
        "Content-Type": "application/json",
        "User-Agent": UA,
    }
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(base + path, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def group_by_tag(items, tag_order):
    """items: (title, link, tags). Each post appears ONCE, under its first tag
    (feeds.txt order); the other tags are shown next to the title."""
    rank = {t: i for i, t in enumerate(tag_order)}
    groups = {}
    for title, link, tags in items:
        tags = sorted(tags, key=lambda t: rank.get(t, 999))
        groups.setdefault(tags[0], []).append((title, link, tags[1:]))
    return sorted(groups.items(), key=lambda kv: rank.get(kv[0], 999))


def build_messages(items, tag_order, label="new"):
    """List of Telegram HTML messages, split if too long."""
    items = items[:MAX_NOTIFY]
    header = f"<b>CloudPulse: {len(items)} {label}</b>"
    blocks = []
    for tag, posts in group_by_tag(items, tag_order):
        lines = [f"\U0001F4C2 <b>{html.escape(tag.upper())}</b> ({len(posts)})"]
        for title, link, others in posts:
            extra = f" <i>\u00b7 {html.escape(', '.join(others))}</i>" if others else ""
            lines.append(f'\u2022 <a href="{html.escape(link)}">{html.escape(title[:110])}</a>{extra}')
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


def deliver(token, chats, messages):
    """Send messages to every chat. Returns chats that blocked the bot."""
    blocked = []
    for cid in chats:
        for text in messages:
            status = tg_send(token, cid, text)
            if status == "blocked":
                blocked.append(cid)
                break
            time.sleep(0.5)
    return blocked


def recent_items(db, kws, hours=FRESH_HOURS):
    after = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    rows = sorted(db.items(), key=lambda kv: kv[1]["date"], reverse=True)
    return [
        (p["title"], l, p["tags"]) for l, p in rows
        if p["date"] >= after and matches(p["title"], kws)
    ]


# ------------------------------------------------------------------ md
def esc(s: str) -> str:
    return s.replace("[", "(").replace("]", ")").replace("|", "/")


def render(db: dict) -> str:
    posts = sorted(db.items(), key=lambda kv: kv[1]["date"], reverse=True)
    lines = [
        "# Cloud / DevOps / Cloud Security Writeups",
        "",
        f"_Last updated: {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC \u00b7 "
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
        lines.append(f"- [{esc(p['title'])}]({link}) \u00b7 {tags}")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- main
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

    kws = load_keywords()

    # What the Worker sends instantly to anyone who just subscribed (last 48h, filtered)
    backlog = recent_items(db, kws)
    RECENT.write_text(json.dumps(
        build_messages(backlog, tag_order, "recent") if backlog else []
    ))

    token = os.environ.get("TG_BOT_TOKEN")
    if not (token and os.environ.get("WORKER_URL") and os.environ.get("API_KEY")):
        print("TG_BOT_TOKEN / WORKER_URL / API_KEY missing: skipping Telegram")
        return

    to_send = [
        (t, l, db[l]["tags"]) for l, t in new_items.items()
        if l in db and matches(t, kws)
    ]
    if not to_send or first_run:
        return
    try:
        chats = worker_call("/subscribers")
    except Exception as e:
        print(f"worker FAIL: {e}")
        return
    print(f"subscribers: {len(chats)}")
    blocked = deliver(token, chats, build_messages(to_send, tag_order))
    if blocked:
        try:
            worker_call("/remove", {"ids": blocked})
        except Exception as e:
            print(f"worker remove FAIL: {e}")


if __name__ == "__main__":
    main()
