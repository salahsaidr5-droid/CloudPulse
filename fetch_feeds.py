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
SUBS = ROOT / "data" / "subscribers.json"
OUT = ROOT / "FEED.md"
KEYWORDS = ROOT / "keywords.txt"   # one keyword per line, empty = send everything
KEEP_DAYS = 30
MAX_NOTIFY = 30
FRESH_HOURS = 48
TG_LIMIT = 3800                    # Telegram max is 4096, keep a safety margin
UA = "Mozilla/5.0 (compatible; cloud-writeups-feed/1.0)"

WELCOME = (
    "<b>Welcome to CloudPulse</b> \u2601\ufe0f\n"
    "You'll get new English Cloud / DevOps / Cloud Security writeups from Medium "
    "every 6 hours, grouped by topic.\n"
    "Send /stop anytime to unsubscribe."
)
GOODBYE = "Unsubscribed. Send any message to subscribe again."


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


def load_subs():
    if SUBS.exists():
        try:
            return json.loads(SUBS.read_text())
        except Exception:
            pass
    return {"offset": 0, "chats": []}


def save_subs(subs):
    SUBS.parent.mkdir(exist_ok=True)
    SUBS.write_text(json.dumps(subs, indent=1))


def sync_subscribers(token, subs):
    """Read messages sent to the bot since the last run.
    /stop -> unsubscribe, anything else -> subscribe. Returns the newly added chat ids."""
    added = []
    try:
        res = tg_api(token, "getUpdates", {
            "offset": subs["offset"],
            "timeout": 0,
            "allowed_updates": json.dumps(["message"]),
        })
    except Exception as e:
        print(f"getUpdates FAIL: {e}")
        return added
    for u in res.get("result", []):
        subs["offset"] = u["update_id"] + 1
        msg = u.get("message") or {}
        chat = msg.get("chat") or {}
        if chat.get("type") != "private":
            continue
        cid = chat["id"]
        text = (msg.get("text") or "").strip().lower()
        if text.startswith("/stop"):
            if cid in subs["chats"]:
                subs["chats"].remove(cid)
            tg_send(token, cid, GOODBYE)
        elif cid not in subs["chats"]:
            subs["chats"].append(cid)
            added.append(cid)
            tg_send(token, cid, WELCOME)
    print(f"subscribers: {len(subs['chats'])} total, {len(added)} new")
    return added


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


def deliver(token, subs, chats, messages):
    for cid in list(chats):
        for text in messages:
            status = tg_send(token, cid, text)
            if status == "blocked":
                if cid in subs["chats"]:
                    subs["chats"].remove(cid)
                break
            time.sleep(0.5)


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

    token = os.environ.get("TG_BOT_TOKEN")
    if not token:
        return
    kws = load_keywords()
    subs = load_subs()

    # owner (optional secret) is always subscribed
    owner = os.environ.get("TG_CHAT_ID", "").strip()
    if owner.lstrip("-").isdigit() and int(owner) not in subs["chats"]:
        subs["chats"].append(int(owner))

    added = sync_subscribers(token, subs)

    # 1) new subscribers get what was published in the last FRESH_HOURS
    backlog = recent_items(db, kws)
    if added and backlog:
        deliver(token, subs, added, build_messages(backlog, tag_order, "recent"))

    # 2) everyone else gets only the new posts
    to_send = [
        (t, l, db[l]["tags"]) for l, t in new_items.items()
        if l in db and matches(t, kws)
    ]
    others = [c for c in subs["chats"] if c not in added]
    if to_send and others and not first_run:
        deliver(token, subs, others, build_messages(to_send, tag_order))

    save_subs(subs)


if __name__ == "__main__":
    main()
