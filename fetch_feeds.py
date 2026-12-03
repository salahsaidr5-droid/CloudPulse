#!/usr/bin/env python3
"""CloudPulse: pull RSS/Atom feeds (official cloud blogs, tool blogs, Medium/dev.to),
render FEED.md, and send a Telegram digest organised by category and topic.
Runs every 12 hours from GitHub Actions; subscribers live in a Cloudflare Worker."""
import hashlib
import hmac
import html
import json
import os
import re
import sys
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
KEYWORDS = ROOT / "keywords.txt"          # applied to COMMUNITY sources only; empty = send everything
KEEP_DAYS = 30
MAX_NOTIFY = 80          # max posts per digest
MAX_PER_GROUP = 8        # max posts shown under one heading (rest: "+N more")
FRESH_HOURS = 48         # a post is "new" if published within this window when first seen
RETRY_HOURS = 96         # unsent posts are retried until they are this old
TG_LIMIT = 3800          # Telegram max is 4096, keep a safety margin
UA = "Mozilla/5.0 (compatible; cloud-writeups-feed/1.0)"
HEALTH = ROOT / "data" / "health.json"   # consecutive bad runs per source (public repo: no personal data)
DELIVERY = ROOT / "data" / "delivery.json"   # last digest time per subscriber (hashed ids, see sub_key)
DAILY_MIN_HOURS = 20     # a "every 24 hours" subscriber is skipped if they got a digest less than this ago
CATS = ["status", "official", "tools", "community"]   # same order as the topic flags in the Worker
HEALTH_RUNS = 4                          # alert the admin after this many bad runs in a row (4 x 12h = 2 days)

CAT_LABELS = {
    "status": "<b>\U0001F6A8 OUTAGES &amp; STATUS</b>",
    "official": "<b>\u2601\uFE0F CLOUD PROVIDERS</b>",
    "tools": "<b>\U0001F6E0 TOOLS</b>",
    "community": "<b>\u270D\uFE0F COMMUNITY</b>",
}
ATOM = "{http://www.w3.org/2005/Atom}"
DATE_TITLE = re.compile(
    r"^(January|February|March|April|May|June|July|August|September|October|November|December)"
    r"\s+\d{1,2},\s+\d{4}$"
)
DROP_PARAMS = {"source", "ref", "gi", "fbclid", "gclid"}
# Cloudflare names its data-center maintenance posts "IAD (Ashburn) on 2026-12-14"
DC_MAINT = re.compile(r"^[A-Z]{3,4} \([^)]+\) on \d{4}-\d{2}-\d{2}$")
CAT_ICON = {"status": "\U0001F6A8", "official": "\u2601\uFE0F", "tools": "\U0001F6E0", "community": "\u270D\uFE0F"}


def log(msg):
    """print + flush so GitHub Actions shows it immediately."""
    print(msg, flush=True)


# ---------------------------------------------------------------- feeds
def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


def clean_link(url: str) -> str:
    """Drop tracking params but keep real ones (Azure uses ?id=...) and #fragments."""
    p = urllib.parse.urlsplit(url.strip())
    q = [
        (k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True)
        if not (k.lower().startswith("utm_") or k.lower() in DROP_PARAMS)
    ]
    return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, urllib.parse.urlencode(q), p.fragment))


def parse_date(text):
    """Publish date in UTC. Never in the future: some feeds (e.g. Cloudflare status) list
    SCHEDULED maintenance with a future date, which would pin those posts to the top of
    FEED.md and into every new subscriber's backlog for weeks."""
    now = datetime.now(timezone.utc)
    if text:
        try:
            return min(parsedate_to_datetime(text).astimezone(timezone.utc), now)
        except Exception:
            pass
        try:
            dt = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
            return min((dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc), now)
        except Exception:
            pass
    return now


def title_from_html(raw: str, limit=110) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", " ", raw))
    return re.sub(r"\s+", " ", text).strip()[:limit]


def parse(xml_bytes: bytes, name: str = ""):
    """Yield (title, link, datetime) from an RSS 2.0 or Atom feed."""
    root = ET.fromstring(xml_bytes)
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or item.findtext("guid") or "").strip()
        if title and link:
            yield title, clean_link(link), parse_date(item.findtext("pubDate"))
    for entry in root.iter(ATOM + "entry"):
        title = (entry.findtext(ATOM + "title") or "").strip()
        link = ""
        for l in entry.findall(ATOM + "link"):
            if l.get("rel") in (None, "alternate"):
                link = l.get("href", "")
                break
        content = entry.findtext(ATOM + "content") or entry.findtext(ATOM + "summary") or ""
        if DATE_TITLE.match(title) and content:      # e.g. GCP release notes are titled by date
            title = f"{name}: {title_from_html(content)}" if name else title_from_html(content)
        if title and link:
            date = entry.findtext(ATOM + "published") or entry.findtext(ATOM + "updated")
            yield title, clean_link(link), parse_date(date)


def label_title(title: str, cat: str) -> str:
    """Make cryptic status titles self-explanatory."""
    if cat == "status" and DC_MAINT.match(title):
        return "Maintenance: " + title
    return title


def is_english(title: str) -> bool:
    """Reject titles containing non-ASCII letters (Turkish, Arabic, Cyrillic, accents...)."""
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


def load_sources():
    """feeds.txt lines:  `tag` (Medium tag)   or   `category | name | url`."""
    sources = []
    for l in _read_list(FEEDS):
        if "|" in l:
            cat, name, url = [x.strip() for x in l.split("|", 2)]
            cat = cat.lower() if cat.lower() in CAT_LABELS else "community"
            sources.append({"cat": cat, "name": name, "url": url})
        else:
            sources.append({"cat": "community", "name": l,
                            "url": f"https://medium.com/feed/tag/{l}"})
    return sources


def load_keywords():
    return _read_list(KEYWORDS, lower=True)


def passes_keywords(title: str, cat: str, kws) -> bool:
    """Keywords only filter community sources; official/tools posts always pass."""
    return cat != "community" or not kws or any(k in title.lower() for k in kws)


# ------------------------------------------------------------- telegram
def tg_send(token, chat_id, text):
    """Returns 'ok', 'blocked' (user blocked/deleted the bot) or 'fail'."""
    data = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode()
    try:
        urllib.request.urlopen(
            urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data),
            timeout=30,
        )
        return "ok"
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        log(f"telegram FAIL {chat_id}: HTTP {e.code} {body}")
        # Only a real block/deleted chat should remove the subscriber.
        # A plain 400 (bad HTML, message too long...) must NOT unsubscribe anyone.
        blocked = e.code == 403 or (e.code == 400 and "chat not found" in body.lower())
        return "blocked" if blocked else "fail"
    except Exception as e:
        log(f"telegram FAIL {chat_id}: {e}")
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


def group_items(items, name_order):
    """items: (title, link, names, cat). -> [(cat, [(name, [(title, link, other_names)])])]
    Each post appears ONCE (under its first source by feeds.txt order)."""
    rank = {n: i for i, n in enumerate(name_order)}
    cats = {}
    for title, link, names, cat in items:
        names = sorted(names, key=lambda n: rank.get(n, 999))
        cat = cat if cat in CAT_LABELS else "community"
        cats.setdefault(cat, {}).setdefault(names[0], []).append((title, link, names[1:]))
    return [
        (cat, sorted(cats[cat].items(), key=lambda kv: rank.get(kv[0], 999)))
        for cat in CAT_LABELS if cat in cats
    ]


def build_messages(items, name_order, label="new", header=True):
    """Telegram HTML messages: category -> topic -> posts, split if too long.
    header=False omits the "CloudPulse: N new" line (used for the per-topic backlog)."""
    items = items[:MAX_NOTIFY]
    head = f"<b>CloudPulse: {len(items)} {label}</b>" if header else ""
    blocks = []
    for cat, groups in group_items(items, name_order):
        for name, posts in groups:
            shown = posts[:MAX_PER_GROUP]
            shown_name = name.upper() if cat == "community" else name
            lines = [f"\U0001F4C2 <b>{html.escape(shown_name)}</b> ({len(posts)})"]
            for title, link, others in shown:
                extra = f" <i>\u00b7 {html.escape(', '.join(others))}</i>" if others else ""
                lines.append(f'\u2022 <a href="{html.escape(link)}">{html.escape(title[:110])}</a>{extra}')
            if len(posts) > len(shown):
                lines.append(f"<i>+{len(posts) - len(shown)} more in FEED.md</i>")
            blocks.append((cat, "\n".join(lines)))

    messages, current, cur_cat = [], head, None
    for cat, block in blocks:
        with_label = f"{CAT_LABELS[cat]}\n\n{block}"
        piece = block if cat == cur_cat else with_label
        sep = "\n\n" if current else ""
        if len(current) + len(piece) + len(sep) > TG_LIMIT:
            if current:
                messages.append(current)
            current = with_label
        else:
            current += sep + piece
        cur_cat = cat
    if current:
        messages.append(current)
    return messages


def sub_key(chat_id) -> str:
    """Keyed hash of a chat id. posts.json lives in a PUBLIC repo, so raw Telegram ids
    must never be written there; without API_KEY the hash cannot be reversed."""
    return hmac.new(os.environ["API_KEY"].encode(), str(chat_id).encode(),
                    hashlib.sha256).hexdigest()[:16]


def cat_of(cat) -> str:
    return cat if cat in CATS else "community"


def parse_subscribers(raw):
    """Worker /subscribers?full=1 -> {chat_id: {"cats": set, "every": 12|24}}.
    Also accepts the old format (a plain list of ids = everything, every 12 hours)."""
    subs = {}
    for r in raw:
        if isinstance(r, dict):
            cid = r["id"]
            mask = r.get("c") or "1111"
            if len(mask) != 4 or "1" not in mask:
                mask = "1111"
            cats = {c for c, bit in zip(CATS, mask) if bit == "1"}
            every = 24 if r.get("f") == 24 else 12
        else:
            cid, cats, every = r, set(CATS), 12
        subs[cid] = {"cats": cats, "every": every}
    return subs


def due(pref, last_iso, now) -> bool:
    """12-hour subscribers get every digest; 24-hour ones only if the last one is old enough."""
    if pref["every"] != 24 or not last_iso:
        return True
    try:
        last = datetime.fromisoformat(last_iso)
    except ValueError:
        return True
    return now - last >= timedelta(hours=DAILY_MIN_HOURS)


def deliver(token, subs, db, candidates, name_order, delivered_at):
    """Send each subscriber ONLY the posts in their topics that they have not received yet,
    and only when their digest interval (12 / 24 hours) is due.
    Delivery is tracked per subscriber in db[link]["sent_to"], so one failing subscriber never
    affects the others. db and delivered_at are saved after every subscriber.
    candidates: (title, link, tags, cat). Returns (blocked chats, messages sent OK)."""
    blocked = []
    sent = failed = skipped = 0
    cache = {}      # same pending set -> same messages, build once
    now = datetime.now(timezone.utc)
    for cid, pref in subs.items():
        key = sub_key(cid)
        if not due(pref, delivered_at.get(key), now):
            skipped += 1
            continue
        pending = [c for c in candidates
                   if cat_of(c[3]) in pref["cats"] and key not in db[c[1]].setdefault("sent_to", [])]
        if not pending:
            continue
        ck = tuple(c[1] for c in pending)
        if ck not in cache:
            cache[ck] = build_messages(pending, name_order)
        messages = cache[ck]
        ok_all = True
        for text in messages:
            res = tg_send(token, cid, text)
            if res == "ok":
                sent += 1
            else:
                failed += 1
                ok_all = False
            if res == "blocked":
                blocked.append(cid)
                break
            time.sleep(0.5)
        if ok_all:
            # build_messages() caps at MAX_NOTIFY posts: only those were really sent
            for _, l, _, _ in pending[:MAX_NOTIFY]:
                db[l]["sent_to"].append(key)
            delivered_at[key] = now.isoformat()
        DB.write_text(json.dumps(db, indent=1, ensure_ascii=False))   # persist progress
        DELIVERY.write_text(json.dumps(delivered_at, indent=1))
    log(f"telegram: sent={sent} failed={failed} blocked={len(blocked)} skipped_24h={skipped}")
    return blocked, sent


def mark_done(to_send, subs, blocked, db):
    """A post is finished once every still-active subscriber who wants its topic has it."""
    blocked_keys = {sub_key(b) for b in blocked}
    for _, l, _, cat in to_send:
        relevant = {sub_key(c) for c, pref in subs.items() if cat_of(cat) in pref["cats"]} - blocked_keys
        if relevant <= set(db[l].get("sent_to", [])):
            db[l]["sent"] = True
            db[l].pop("sent_to", None)      # finished: nothing left to track


def recent_items(db, kws, hours=FRESH_HOURS):
    after = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    rows = sorted(db.items(), key=lambda kv: kv[1]["date"], reverse=True)
    return [
        (p["title"], l, p["tags"], p.get("cat", "community")) for l, p in rows
        if p["date"] >= after and passes_keywords(p["title"], p.get("cat", "community"), kws)
    ]


# ------------------------------------------------------------------ md
def esc(s: str) -> str:
    return s.replace("[", "(").replace("]", ")").replace("|", "/")


def render(db: dict, cat_by_name=None) -> str:
    cat_by_name = cat_by_name or {}
    posts = sorted(db.items(), key=lambda kv: kv[1]["date"], reverse=True)
    lines = [
        "# Cloud / DevOps / Cloud Security Updates",
        "",
        f"_Last updated: {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC \u00b7 "
        f"{len(posts)} posts from the last {KEEP_DAYS} days_",
        "",
        "\U0001F6A8 status \u00b7 \u2601\uFE0F cloud providers (AWS, Google Cloud, Azure) "
        "\u00b7 \U0001F6E0 tools \u00b7 \u270D\uFE0F community",
        "",
    ]
    current_day = None
    for link, p in posts:
        day = p["date"][:10]
        if day != current_day:
            current_day = day
            lines += ["", f"## {day}", ""]
        tags = " ".join(f"`{t}`" for t in sorted(p["tags"]))
        cat = p.get("cat") or cat_by_name.get(p["tags"][0] if p["tags"] else "", "community")
        lines.append(f"- {CAT_ICON.get(cat, '')} [{esc(p['title'])}]({link}) \u00b7 {tags}")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------- health
def update_health(results, token):
    """results: [(source, count)] where count is None when the fetch raised an error.
    A run is 'bad' if the fetch failed, or returned 0 posts for a non-status source
    (status feeds are legitimately empty when there are no incidents).
    Sends ONE Telegram alert to ADMIN_CHAT_ID when a source reaches HEALTH_RUNS bad runs
    in a row, and one message when it recovers. Does nothing without ADMIN_CHAT_ID."""
    state = json.loads(HEALTH.read_text()) if HEALTH.exists() else {}
    admin = os.environ.get("ADMIN_CHAT_ID")
    alerts = []
    for src, count in results:
        st = state.setdefault(src["url"], {"name": src["name"], "bad": 0})
        bad = count is None or (count == 0 and src["cat"] != "status")
        if bad:
            st["bad"] += 1
            if st["bad"] == HEALTH_RUNS:
                why = "keeps failing" if count is None else "keeps returning 0 posts"
                alerts.append(f"\u26A0\uFE0F <b>{html.escape(src['name'])}</b> {why} "
                              f"({HEALTH_RUNS} runs in a row)\n{html.escape(src['url'])}")
        else:
            if st["bad"] >= HEALTH_RUNS:
                alerts.append(f"\u2705 <b>{html.escape(src['name'])}</b> is working again")
            st["bad"] = 0
    live = {src["url"] for src, _ in results}
    state = {u: v for u, v in state.items() if u in live}     # forget removed sources
    HEALTH.parent.mkdir(exist_ok=True)
    HEALTH.write_text(json.dumps(state, indent=1, ensure_ascii=False))
    if admin and token:
        for text in alerts:
            tg_send(token, admin, text)
    for text in alerts:
        log("health: " + re.sub(r"<[^>]+>", "", text).replace("\n", " | "))


# ---------------------------------------------------------------- main
def main():
    db = json.loads(DB.read_text()) if DB.exists() else {}
    now_iso = datetime.now(timezone.utc).isoformat()
    for p in db.values():
        if p.get("sent", True):              # finished posts keep no per-subscriber data
            p.pop("sent_to", None)
        if p["date"] > now_iso:              # old entries stored with a future date
            p["date"] = now_iso
        p["title"] = label_title(p["title"], p.get("cat", ""))
    first_run = not db
    fresh_after = datetime.now(timezone.utc) - timedelta(hours=FRESH_HOURS)
    new_items = {}          # link -> title
    sources = load_sources()
    name_order = list(dict.fromkeys(s["name"] for s in sources))
    log(f"start: db={len(db)} sources={len(sources)} first_run={first_run}")
    results = []            # (source, post count or None on error) for the health check

    for src in sources:
        try:
            count = 0
            for title, link, dt in parse(fetch(src["url"]), src["name"]):
                if not is_english(title):
                    continue
                title = label_title(title, src["cat"])
                count += 1
                if link not in db and dt >= fresh_after:
                    new_items[link] = title
                # "sent": False = still waiting to be delivered (retried on later runs)
                entry = db.setdefault(
                    link, {"title": title, "date": dt.isoformat(), "tags": [], "cat": src["cat"],
                           "sent": first_run or dt < fresh_after, "sent_to": []}
                )
                if src["name"] not in entry["tags"]:
                    entry["tags"].append(src["name"])
            results.append((src, count))
            log(f"ok   {src['cat']:9} {src['name']} ({count})")
        except Exception as e:
            results.append((src, None))
            log(f"FAIL {src['cat']:9} {src['name']}: {e}")
        time.sleep(1)

    cutoff = (datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)).isoformat()
    db = {k: v for k, v in db.items() if v["date"] >= cutoff}

    DB.parent.mkdir(exist_ok=True)
    DB.write_text(json.dumps(db, indent=1, ensure_ascii=False))
    OUT.write_text(render(db, {s['name']: s['cat'] for s in sources}))
    log(f"{len(db)} posts written to {OUT.name}")
    update_health(results, os.environ.get("TG_BOT_TOKEN"))

    kws = load_keywords()
    log(f"keywords loaded: {len(kws)}")

    # What the Worker sends instantly to anyone who just subscribed (last 48h)
    # recent.json = {topic: [messages]} so the Worker can send only the topics the person chose
    backlog = recent_items(db, kws)
    RECENT.write_text(json.dumps({
        c: build_messages([i for i in backlog if cat_of(i[3]) == c], name_order, header=False)
        for c in CATS if any(cat_of(i[3]) == c for i in backlog)
    }))
    log(f"recent backlog (last {FRESH_HOURS}h): {len(backlog)} posts")

    token = os.environ.get("TG_BOT_TOKEN")
    if not (token and os.environ.get("WORKER_URL") and os.environ.get("API_KEY")):
        log("TG_BOT_TOKEN / WORKER_URL / API_KEY missing: skipping Telegram")
        return

    # Pending = never delivered yet (works across failures / missed runs).
    # Old entries without a "sent" flag count as already sent.
    retry_after = (datetime.now(timezone.utc) - timedelta(hours=RETRY_HOURS)).isoformat()
    to_send = []
    for l, p in db.items():
        if p.get("sent", True):
            continue
        cat = p.get("cat", "community")
        if p["date"] < retry_after or not passes_keywords(p["title"], cat, kws):
            p["sent"] = True          # too old or filtered out: stop retrying
            continue
        to_send.append((p["title"], l, p["tags"], cat))

    log(f"new_items={len(new_items)} to_send={len(to_send)} first_run={first_run}")
    if first_run:
        log("first run: skipping send")
        DB.write_text(json.dumps(db, indent=1, ensure_ascii=False))
        return
    if not to_send:
        log("nothing new to send")
        DB.write_text(json.dumps(db, indent=1, ensure_ascii=False))
        return

    try:
        subs = parse_subscribers(worker_call("/subscribers?full=1"))
    except Exception as e:
        log(f"worker FAIL: {e}")
        DB.write_text(json.dumps(db, indent=1, ensure_ascii=False))
        return
    log(f"subscribers: {len(subs)} (every 24h: {sum(1 for p in subs.values() if p['every'] == 24)})")
    if not subs:
        log("no subscribers: posts stay pending")
        DB.write_text(json.dumps(db, indent=1, ensure_ascii=False))
        return

    delivered_at = json.loads(DELIVERY.read_text()) if DELIVERY.exists() else {}
    blocked, sent = deliver(token, subs, db, to_send, name_order, delivered_at)
    mark_done(to_send, subs, blocked, db)
    live = {sub_key(c) for c in subs}               # forget people who left
    DELIVERY.write_text(json.dumps({k: v for k, v in delivered_at.items() if k in live}, indent=1))
    if not sent:
        log("nothing delivered: posts stay pending and will be retried next run")
    DB.write_text(json.dumps(db, indent=1, ensure_ascii=False))
    if blocked:
        log(f"removing blocked chats: {blocked}")
        try:
            worker_call("/remove", {"ids": blocked})
        except Exception as e:
            log(f"worker remove FAIL: {e}")


if __name__ == "__main__":
    main()
