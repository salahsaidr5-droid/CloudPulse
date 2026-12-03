# CloudPulse

A Telegram bot and a public feed that collect new **cloud, DevOps and cloud security** content from official provider blogs, tool blogs and the community, and deliver it every 12 hours, organised by category and topic.

**Bot:** CloudPulse on Telegram: [@CloudPulseAlertBot](https://t.me/CloudPulseAlertBot). Send it any message to subscribe, `/settings` to choose your topics and how often (every 12 or 24 hours), `/stop` to unsubscribe, `/help` for the commands.
**Feed:** [FEED.md](FEED.md) (everything collected in the last 30 days)

## What you get

Every 12 hours, only what is new, English only, grouped like this:

```
CloudPulse: 12 new

🚨 OUTAGES & STATUS
📂 AWS Status (1)

☁️ CLOUD PROVIDERS
📂 AWS (4)
📂 Google Cloud (2)
📂 Azure (1)

🛠 TOOLS
📂 Kubernetes (1)
📂 Docker (2)

✍️ COMMUNITY
📂 DEVOPS (3)
```

| Category | Sources |
|---|---|
| Outages & status | AWS, Google Cloud, Azure, IBM Cloud, Cloudflare, GitHub, DigitalOcean status feeds |
| Cloud providers | AWS, Google Cloud, Azure (announcements, release notes, blogs, security bulletins) |
| Tools | Kubernetes, Docker, HashiCorp / Terraform, GitHub, CNCF, Cloudflare |
| Community | Medium tags, dev.to, The New Stack, Huawei |

A post that appears in several sources is sent once, under its first source, with the others shown next to the title.

## How it works

```
Cloudflare Worker (worker.js)
  ├─ Cron Trigger (every 12 hours): starts the GitHub workflow on time
  ├─ Telegram webhook: subscribes / unsubscribes people instantly
  ├─ asks each new subscriber for topics and interval (buttons; /settings changes them later)
  ├─ sends new subscribers the last 48 hours of their topics (data/recent.json), once
  └─ stores subscribers in Workers KV (never in this repository)

GitHub Actions (update-feed, every 12 hours; runs never overlap)
  └─ fetch_feeds.py
       ├─ reads feeds.txt (RSS / Atom feeds and Medium tags)
       ├─ keeps English posts, de-duplicates by link, keeps the last 30 days
       ├─ writes FEED.md, data/posts.json, data/recent.json
       ├─ checks source health (data/health.json) and alerts the admin
       ├─ asks the Worker for the subscriber list
       └─ sends each subscriber only the posts in their topics they have not received yet,
          every 12 or 24 hours as they chose
```

Subscribers are stored only in Cloudflare KV, so this repository can stay public. While a post is still being delivered, `data/posts.json` tracks who received it with a keyed hash of the chat id (never the real id); that tracking is deleted once every subscriber who wants the post has it. `data/delivery.json` keeps the time of each subscriber's last digest the same way (hashed ids only), which is how 24-hour subscribers are skipped on alternate runs. If sending to one subscriber fails, only that subscriber is retried on the next run.

Source health: a source that fails, or returns 0 posts (status feeds excepted), for 4 runs in a row triggers one Telegram message to `ADMIN_CHAT_ID`, and another when it recovers.

## Add or remove sources

Edit `feeds.txt`, one source per line:

```
# category | name | feed URL       any RSS or Atom feed
tools | Kubernetes | https://kubernetes.io/feed.xml

# tag                              Medium tag (community)
terraform
```

- Categories: `status`, `official` (shown as Cloud providers), `tools`, `community`.
- `name` is the heading shown in Telegram. Several feeds can share one name (for example, several AWS blogs under `AWS`).
- Check a feed in the browser first. After a run, the Actions log shows `ok` or `FAIL` for every source, so a broken URL never stops the others.

## Filter community posts by keyword

`keywords.txt` takes one keyword per line. Community posts are sent only if the title contains one of them. Status, official and tools posts are never filtered. A file with only comments sends everything.

## Setup

1. **Telegram:** create a bot with [@BotFather](https://t.me/BotFather) and keep the token.
2. **Cloudflare Worker:** create a Worker from `worker.js`, bind a KV namespace named `SUBS`, and set:
   - secrets `BOT_TOKEN`, `WEBHOOK_SECRET`, `API_KEY`
   - variable `RECENT_URL` = the raw URL of `data/recent.json` in this repository
   - optional secret `ADMIN_CHAT_ID` (your own Telegram chat id): enables the `/stats` command for you only, which shows active / joined / left counts. The same numbers are available at `GET <WORKER_URL>/stats` with the `x-api-key` header. Only counts are stored, never a list of users outside Workers KV.
   - Cron Trigger `0 */12 * * *` (Settings > Triggers), secret `GH_TOKEN` (fine-grained token for this repo only, Actions: read & write), optional variables `GH_REPO` and `GH_WORKFLOW`. GitHub's own cron is also in `update.yml` as a backup; runs never overlap.
3. **Webhook:** point Telegram at the Worker:
   ```
   https://api.telegram.org/bot<BOT_TOKEN>/setWebhook?url=<WORKER_URL>/webhook&secret_token=<WEBHOOK_SECRET>
   ```
4. **GitHub secrets:** `TG_BOT_TOKEN`, `WORKER_URL` (without `/webhook`), `API_KEY` (same value as in the Worker). Optional: `ADMIN_CHAT_ID` (your own Telegram chat id) to receive source-health alerts.
5. Run the **update-feed** workflow once from the Actions tab, then message the bot.

## Run locally

```
python fetch_feeds.py
```

Standard-library Python only, no dependencies. Without the Telegram variables it updates `FEED.md` and skips sending.

## Settings

At the top of `fetch_feeds.py`:

| Setting | Meaning | Default |
|---|---|---|
| `KEEP_DAYS` | How long posts stay in the feed | 30 |
| `FRESH_HOURS` | How old a post can be and still count as new | 48 |
| `MAX_NOTIFY` | Maximum posts in one digest | 80 |
| `MAX_PER_GROUP` | Maximum posts shown under one heading | 8 |
| `RETRY_HOURS` | Undelivered posts are retried until they are this old | 96 |
| `HEALTH_RUNS` | Bad runs in a row before the admin is alerted | 4 |

## Credits

Inspired by [rix4uni/medium-writeups](https://github.com/rix4uni/medium-writeups).
