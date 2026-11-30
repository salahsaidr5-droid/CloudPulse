# Cloud Writeups Feed

A daily-updated feed of Medium writeups about **cloud providers (AWS / GCP / Azure), DevOps, and cloud security**, collected automatically from Medium tag RSS feeds.

**Read the feed: [FEED.md](FEED.md)**

## How it works

1. `feeds.txt` lists the Medium tags to follow.
2. `fetch_feeds.py` pulls `https://medium.com/feed/tag/<tag>` for each tag, deduplicates posts by link, and keeps the last 30 days.
3. A GitHub Actions workflow (`.github/workflows/update.yml`) runs the script every 6 hours and commits the updated `FEED.md`.

No dependencies, standard-library Python only.

## Add or remove topics

Edit `feeds.txt`, one tag per line. Check a tag first in the browser:

```
https://medium.com/feed/tag/<tag>
```

## Run locally

```bash
python fetch_feeds.py
```

## Change the retention window

Set `KEEP_DAYS` at the top of `fetch_feeds.py`.

## Credits

Inspired by [rix4uni/medium-writeups](https://github.com/rix4uni/medium-writeups).
