# Personalized Content Sourcing

Fetch short videos (reels / video pins) from **Instagram and Pinterest** through
**configurable Apify actors** and save them to MongoDB. Content is discovered
from **profiles, hashtags, or keywords**, seeded into the database, and pulled on
a schedule. Which Apify actor does the fetching is defined in `config.json`, so
adding or swapping an actor — or a whole new platform — is a config edit, **not a
code change**.

A deliberately small sibling of the larger `instagram-scraper-demo` pipeline: it
**fetches videos and stores them.** No object-storage upload, review dashboard,
publishing, or cleanup.

```
config.json (actors = HOW)        MongoDB.sources (WHAT, seeded via CLI)
        │                                  │
        └──────────────┬───────────────────┘
                       ▼
sourcing/fetch.py ─► Apify actor ─► normalize (field_map) ─► checkpoint + filter ─► MongoDB.reels
```

Two configurable halves:
- **Actors** (`config.json`) — HOW to fetch: the Apify actor id, input template, field map.
- **Sources** (MongoDB `sources` collection) — WHAT to fetch: lists of profiles /
  hashtags / keywords per platform, seeded with `python -m sourcing.seed`.

## Setup

```bash
cd personalized-content-sourcing
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cp config.example.json config.json   # then fill in apify_token + mongo_uri
python -m sourcing.seed import        # one-time: load example sources into the DB
```

`apify_token`, `mongo_uri`, and `db_name` can also be supplied via the
`APIFY_TOKEN`, `MONGO_URI`, and `DB_NAME` environment variables (handy on a
server — keeps secrets out of the file).

## Seeding the supply list

Sources live in MongoDB. Add/manage them with `sourcing.seed` (the actor is
auto-selected from platform+type; override with `--actor`):

```bash
# Instagram hashtags
python -m sourcing.seed add bolly-tags --platform instagram --type hashtag \
    --queries bollywood shahrukhkhan

# Instagram profiles (daily supply via checkpoint)
python -m sourcing.seed add ig-creators --platform instagram --type profile \
    --queries instantbollywood filmygyan

# Pinterest keyword (video search)
python -m sourcing.seed add shiv-kw --platform pinterest --type keyword --queries "shiv video"

# Pinterest profiles/boards — board paths yield far more than bare usernames
python -m sourcing.seed add shiv-boards --platform pinterest --type profile \
    --queries "vjbasawa9/shiv-shambho" "someuser/shiv-reels"

python -m sourcing.seed list [--platform pinterest]
python -m sourcing.seed queries ig-creators --add nofiltr.in
python -m sourcing.seed enable ig-creators
python -m sourcing.seed disable ig-creators
python -m sourcing.seed rm ig-creators
```

## Fetching

```bash
python -m sourcing.fetch                       # every enabled source
python -m sourcing.fetch --source ig-creators
python -m sourcing.fetch --platform pinterest  # only Pinterest sources
python -m sourcing.fetch --list                # show actors + seeded sources
python -m sourcing.fetch --dry-run             # fetch + normalize, save nothing
python -m sourcing.fetch --source X --debug    # print raw actor fields (to write a field_map)
python -m sourcing.fetch --source X --limit 20 # cap items per query (cheap testing)
```

## Daily supply (checkpoints)

Run `python -m sourcing.fetch` on a daily cron. How each source type gets *new*
content without re-saving old:

- **profile** sources keep a per-author **checkpoint** — the timestamp of the
  newest post already seen (`sources.checkpoints["<author>"]`). Each run saves
  only posts newer than the checkpoint, then advances it. So a daily run yields
  exactly what the creator posted since yesterday. (This is the parent project's
  `fetch_reels` model.)
- **hashtag / keyword** sources have no chronological guarantee (esp. Pinterest
  search, which is relevance-ranked — no "recent" sort), so they rely on
  `_id`=shortcode **dedup**: re-querying daily re-saves nothing already stored.

The `Old` column in the fetch summary counts checkpoint-skipped posts.

> **Pinterest note:** keyword search is image-heavy, so the video actor uses
> `searchScope: "videos"` (100% video pins). For reliable daily supply, seed
> video-heavy **boards** (`type: profile`, query = `"user/board"`) — boards
> return many more pins than user profiles.

## Bulk download from a URL list (manual collection)

An alternate ingestion path that **skips Apify/fetch entirely**: when someone
hand-picks videos in the browser, download those directly.

The ops workflow: install the **Pinterest Video URL Collector** userscript
(Tampermonkey) — see `PINTEREST-COLLECTOR-GUIDE.md` — browse Pinterest, scroll,
and export a `.txt` of video URLs (one per line). Then feed that file here:

```bash
# thousands of URLs -> Spaces + reels (same bucket keys + schema as sourcing.download)
python -m sourcing.download_urls urls.txt --category Ganesha --genre gods

# many files at once, more parallelism
python -m sourcing.download_urls collected/*.txt --genre gods --workers 12

# just to local disk (no Spaces, no DB) — quick grab
python -m sourcing.download_urls urls.txt --local ./videos

python -m sourcing.download_urls urls.txt --dry-run     # show ids, download nothing
```

Why a separate module from `sourcing.download`: these are mostly Pinterest
idea-pin videos served as **HLS `.m3u8`** manifests, which the `requests`-based
streamer can't assemble. `download_urls` uses **yt-dlp** (needs **ffmpeg** on
PATH) to download + remux to mp4, then uploads to the same bucket with the same
`<platform>/<genre>/<category>/<shortcode>.mp4` key and upserts a reel
(`status: DOWNLOADED`, `cdn_url` set) — so these show in the dashboard and flow
to `sc_upload` exactly like fetched reels.

- **Dedup / resume:** the reel `_id` is the CDN filename hash, so re-running skips
  anything already `DOWNLOADED` and duplicate URLs collapse to one reel.
- **Failures:** written to `<input>.failed.txt`; retry by re-running on that file.
- **Prereqs:** `pip install -r requirements.txt` (adds `yt-dlp`) and a system
  `ffmpeg` (`apt-get install ffmpeg` / `brew install ffmpeg`).

## Config

The `config.json` half is **actors** (how to fetch). Sources (what to fetch) are
in the DB — see *Seeding* above; `config.json.sources` exists only for the
one-time `seed import`.

### Actors — the flexible part

Each actor declares its Apify id, an input template, and (optionally) a field
map. To add a new actor, add a new entry; nothing in the code needs to change.

```json
"actors": {
  "instagram-hashtag": {
    "actor_id": "breathtaking_anthem/instagram-hashtag-posts-scraper",
    "input": { "hashtag": "{query}", "scrape_type": "recent", "max_items": 200 },
    "field_map": {
      "shortcode": ["shortcode", "id"],
      "video_url": "video_url",
      "views": ["play_count", "ig_play_count"],
      "author": "author.username",
      "post_timestamp": "taken_at_timestamp"
    },
    "filters": { "min_views": 10000, "require_fields": ["video_url"] }
  }
}
```

**Input templating** — two placeholder tokens drive how the actor is called:

| Token        | Replaced with        | Actor runs        | Use for                                   |
|--------------|----------------------|-------------------|-------------------------------------------|
| `"{query}"`  | one query string     | **once per query**| hashtag / keyword actors (one term/run)   |
| `"{queries}"`| the whole query list | **once for all**  | profile actors taking a username list     |

`{query}` may sit inside a larger string (e.g. `"https://instagram.com/{query}/"`).
A template is "batch mode" if `{queries}` appears anywhere in it. All other
values (`max_items`, `scrape_type`, …) pass through unchanged.

**Field map** — maps the canonical reel fields to where they live in *this*
actor's output. A value can be a single dotted path (`"author.username"`) or a
list of candidates (first non-empty wins: `["play_count", "ig_play_count"]`).
Your `field_map` is layered on top of built-in defaults
(`DEFAULT_FIELD_MAP` in `sourcing/actors.py`), so an actor whose output already
uses common names (`shortcode`, `videoUrl`, `ownerUsername`, …) may need **no
`field_map` at all**. Use `--debug` to dump an actor's raw field names.

Canonical fields: `shortcode` (required — also the Mongo `_id`), `video_url`,
`url` (derived from shortcode if absent), `author`, `caption`, `views`, `likes`,
`duration_secs`, `post_timestamp`.

**Not Instagram-only.** The abstraction is platform-agnostic — any Apify actor
fits. The example config ships with a **Pinterest** actor
(`memo23/pinterest-scraper`) whose video URL lives at a nested path
(`videos.video_list.V_720P.url`) the dot-path field map resolves directly.
Pinterest keyword results are image-heavy, so `require_fields: ["video_url"]`
keeps only true video pins (a `"shiv video"` query nets ~25–30% videos).

> **Batch-mode `source_value`:** for a batch actor (one run for the whole list,
> e.g. profiles or a single keyword search), an item can only be attributed to a
> specific query when the source has exactly **one** query — then `source_value`
> is that query. With several batched queries it falls back to the reel's own
> `author`. Per-query actors always record the exact query.

**Filters** (optional, actor-level; a source can override): `min_views` and
`require_fields` (normalized fields that must be present). Default applied to
every source is `require_fields: ["video_url"]`, which keeps results to actual
reels — set it to `[]` to save every post.

### Sources — what to fetch (MongoDB `sources`)

Sources are seeded via `python -m sourcing.seed` (see *Seeding* above), not edited
by hand. Each document:

```json
{
  "_id": "shiv-boards", "name": "shiv-boards",
  "platform": "pinterest", "type": "profile",
  "actor": "pinterest-profile",
  "queries": ["vjbasawa9/shiv-shambho"],
  "enabled": true,
  "checkpoints": { "vjbasawa9": "2026-06-14T23:39:05+00:00" },
  "last_run": "2026-06-30T12:00:00+00:00", "saved_total": 42
}
```

- `actor` must reference a key in `config.actors` (auto-selected from
  `platform`+`type` when seeding; see `sources.DEFAULT_ACTORS`).
- `type` drives behavior: `profile` enables checkpointing; `hashtag`/`keyword`
  rely on dedup.
- `queries` — usernames / hashtags / keywords / `"user/board"` paths.
- `checkpoints` — managed automatically (per-author watermark for profiles).
- A source may carry its own `filters` to override the actor's.

## Reel schema (MongoDB `reels`)

```json
{
  "_id": "ABC123",                 // shortcode — gives free dedup on insert
  "shortcode": "ABC123",
  "url": "https://www.instagram.com/reel/ABC123/",
  "video_url": "https://cdn.../v.mp4",
  "author": "creator",
  "caption": "...",
  "views": 12345,
  "likes": 678,
  "duration_secs": 30.5,
  "post_timestamp": "2024-05-22T15:00:00+00:00",
  "platform": "instagram",               // instagram | pinterest
  "source_name": "ig-creators",          // which seeded source produced it
  "source_type": "profile",
  "source_value": "creator",             // exact profile/hashtag/keyword it came from
  "actor": "instagram-profile-reels",
  "status": "NEW",
  "discovered_at": "2026-06-30T08:00:00+00:00"
}
```

Dedup is free: `_id == shortcode`, so re-fetching the same reel is a no-op insert
(no separate unique index). A small `runs` collection logs one doc per fetch.

## Tests

```bash
python -m unittest discover -s tests -v
```

The actor logic (path resolution, input templating, normalization, filtering)
is pure and fully unit-tested without any network or database.

## Genres & the full supply pipeline

Content is organized by **genre** (top-level) → **category** (finer, e.g. a god
within devotion) → **platform**. Seven genres, each seeded with on-theme
*background* hashtags (IG, `scrape_type=top` → real reels) and background-video
keywords (Pinterest, `searchScope=videos`):

| Genre | Theme | e.g. |
|-------|-------|------|
| `devotion` | gods (category = Shiva/Hanuman/Ganesha/Lakshmi/Suryadev) | `mahadevstatus`, "shiva background video" |
| `horoscope` | cosmic / galaxy / zodiac | `galaxyvideo`, "zodiac aesthetic video" |
| `shayari` | moonlight / rain / candles / flowers | `rainvibes`, "candle background video" |
| `good_morning` | sunrise / morning nature | `goodmorningstatus`, "sunrise background video" |
| `good_evening` | sunset / evening | `goodeveningstatus`, "sunset background video" |
| `good_night` | night sky / moon / stars | `goodnightstatus`, "night sky background video" |
| `quotes` | aesthetic / motivational | `quotesstatus`, "aesthetic quotes video" |

```bash
python seed_genres.py                    # seed all 7 genres (idempotent; --reset; --only <genres>)
python -m sourcing.fetch --genre shayari # fetch one genre (IG + Pinterest), or omit for all
python -m sourcing.download              # push new videos to DO Spaces
python -m sourcing.shortlist --seed-sources   # build the genre-wise creator dataset (below)
```

Hashtag/keyword lists are the per-source `queries`, deduped ($addToSet); manage
them with `python -m sourcing.seed queries <source> --add x y --remove z`.

### Profile shortlisting — genre-wise creator dataset

`sourcing/shortlist.py` mines the fetched `reels`, finds authors who post
repeatedly within a genre (constant domain posters), and writes them to the
**`profiles`** collection (`_id=<platform>:<genre>:<username>`, with `post_count`,
`categories`, sample shortcodes). `--seed-sources` also creates **disabled**
profile-type sources per genre+platform from the top creators — enable them and
they feed the checkpoint daily-supply (per-author `created_at` watermark). The
dashboard's **Creators** tab renders this dataset.

## End-to-end: god background-video supply → Spaces → dashboard

Fetch devotional background videos for a set of gods (Shiva, Hanuman, Ganesha,
Lakshmi, Suryadev) from both platforms, push them to DO Spaces, and view them.
Every reel is stamped with `category` (god) + `platform` for bifurcation.

```bash
# 1. Seed 5 gods x 2 platforms (IG hashtags + Pinterest "<god> background video"), cap 50 each
python seed_gods.py                       # idempotent;  --reset to wipe sources first

# 2. Fetch (Apify) — ~50 videos/god/platform, saved NEW
python -m sourcing.fetch --platform instagram
python -m sourcing.fetch --platform pinterest

# 3. Download every fetched video to DO Spaces (bucket sc-content), record cdn_url
python -m sourcing.download               # keys: <platform>/<god>/<shortcode>.mp4

# 4. View — dashboard is deployed on the DO server (see Dashboard hosting)
```

Reels carry `category` (god) and `platform`, so the dashboard and any query can
split supply by god and by source.

### Dashboard hosting (DigitalOcean)

`bash deploy.sh` rsyncs the project to the server, builds the venv, and starts the
FastAPI gallery on **:8095** (8080 is the parent project). It's a read-only
gallery filterable by god + platform, playing each video from its Spaces `cdn_url`
(fallback `video_url`). A systemd unit (`dashboard/content-dashboard.service`) is
provided for durable hosting once you have sudo on the box.

> **Requires MongoDB Atlas Network Access to allow the connecting IP.** The fetch,
> download, and dashboard-data steps all need the `cluster0.jgbb4c9` cluster to
> accept connections — add `0.0.0.0/0` (or the specific server/client IPs) under
> Atlas → Network Access, and un-pause the cluster if it's a paused free tier.

## Scheduling

No scheduler is built in. For daily supply, cron the fetch (server in UTC):

```cron
# Daily at 06:00 UTC — pulls only new posts per profile checkpoint + dedup
0 6 * * * cd /path/to/personalized-content-sourcing && .venv/bin/python -m sourcing.fetch >> fetch.log 2>&1
```

## Notes / possible extensions

- **Pinterest profile yield:** board paths (`"user/board"`) return many more pins
  than bare usernames — prefer boards when seeding Pinterest `profile` sources.
- **Cooloff/rotation:** hashtag/keyword sources re-query in full each run; a
  per-source cooloff (like the parent project's 20h rule) could be added to
  `sources` if Apify cost becomes a concern.
