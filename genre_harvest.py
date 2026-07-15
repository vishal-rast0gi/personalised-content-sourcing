#!/usr/bin/env python3
"""Aggressive parallel genre harvest — CLEAN background videos (no text overlays)
for the non-devotion buckets, across three pipelines.

quotes + shayari are merged into ONE shared 'aesthetic' bucket (romantic/nature/
cinematic backgrounds work for both) — and we deliberately avoid text/quote/status
terms so nothing with on-screen text is pulled.

Each pipeline generates a VARIED theme×intent keyword/tag set and harvests at
maxItems=500 (the floor), dedup-saving into the genre bucket:

  python genre_harvest.py --pipeline pinterest    # memo23 videos-feed
  python genre_harvest.py --pipeline ig-hashtag   # breathtaking_anthem top (deep)
  python genre_harvest.py --pipeline ig-keyword   # apidojo (9:16 + >=640w filtered)
"""

import argparse
from datetime import datetime, timezone

from apify_client import ApifyClient
from pymongo.errors import DuplicateKeyError

from sourcing import actors
from sourcing.config import load as load_config
from sourcing.db import get_db, ensure_indexes

# CLEAN, text-free background themes. 'aesthetic' serves BOTH shayari + quotes.
THEMES = {
    "aesthetic":    ["cinematic nature", "rain window", "candle light", "rose flowers",
                     "moonlight night", "ocean waves", "mountains landscape", "forest waterfall"],
    "horoscope":    ["galaxy", "cosmic nebula", "zodiac constellation", "starry night sky",
                     "aurora borealis", "milky way"],
    "good_morning": ["sunrise", "morning nature", "morning flowers dew", "misty mountain sunrise",
                     "birds morning nature", "forest morning light"],
    "good_evening": ["sunset", "golden hour", "dusk sky", "beach sunset", "twilight nature"],
    "good_night":   ["moon", "night starry sky", "full moon", "moonlight clouds", "calm night nature"],
}
PIN_INTENT = ["live wallpaper", "4k background video", "motion background", "cinematic loop video"]
HASH_SUFFIX = ["4k", "aesthetic", "cinematic", "wallpaper"]   # no status/edit → avoids text

PIPE = {
    "pinterest":  {"actor": "pinterest-video-search", "platform": "pinterest", "hashtag": False,
                   "build": lambda kw: {"searchQueries": [kw], "searchScope": "videos", "maxItems": 500}},
    "ig-keyword": {"actor": "ig-keyword", "platform": "instagram", "hashtag": False,
                   "build": lambda kw: {"keywords": [kw], "maxItems": 500}},
    "ig-hashtag": {"actor": "instagram-hashtag", "platform": "instagram", "hashtag": True,
                   "build": lambda tag: {"hashtag": tag, "scrape_type": "top", "max_items": 500}},
}


def _now():
    return datetime.now(timezone.utc).isoformat()


def gen_terms(bucket, pipeline):
    themes = THEMES[bucket]
    if pipeline == "ig-hashtag":
        return [f"{t.replace(' ', '')}{suf}" for t in themes for suf in HASH_SUFFIX]
    return [f"{t} {suf}" for t in themes for suf in PIN_INTENT]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pipeline", required=True, choices=list(PIPE))
    ap.add_argument("--only", nargs="+", help="limit to these buckets")
    args = ap.parse_args()

    cfg = load_config()
    db = get_db(cfg["mongo_uri"], cfg["db_name"]); ensure_indexes(db)
    client = ApifyClient(cfg["apify_token"])
    pipe = PIPE[args.pipeline]
    actor = cfg["actors"][pipe["actor"]]
    fm = actors.merge_field_map(actor)
    filters = {"require_fields": ["video_url"], **(actor.get("filters") or {})}
    svf = actor.get("source_value_field")

    buckets = args.only or list(THEMES)
    for bucket in buckets:
        terms = gen_terms(bucket, args.pipeline)
        print(f"\n###### {bucket} / {args.pipeline}  ({len(terms)} terms) ######", flush=True)
        saved = 0
        for i, term in enumerate(terms, 1):
            try:
                items = actors.run_actor(client, actor["actor_id"], pipe["build"](term))
            except Exception as e:  # noqa: BLE001
                print(f"[{args.pipeline}] {bucket} {i}/{len(terms)} {term!r} err {str(e)[:60]}", flush=True); continue
            s = d = f = 0
            for raw in items:
                if pipe["hashtag"] and raw.get("media_type") != 2 and not raw.get("video_url"):
                    f += 1; continue
                reel = actors.normalize_item(raw, fm)
                sc = reel.get("shortcode")
                if not sc or not reel.get("video_url"):
                    f += 1; continue
                ok, _r = actors.passes_filters(reel, filters)
                if not ok:
                    f += 1; continue
                sv = (actors.resolve_path(raw, svf) if svf else None) or term
                doc = {"_id": sc, **reel, "platform": pipe["platform"], "genre": bucket, "category": None,
                       "source_name": f"{bucket}-{args.pipeline}",
                       "source_type": "hashtag" if pipe["hashtag"] else "keyword",
                       "source_value": sv, "actor": pipe["actor"], "status": "NEW", "discovered_at": _now()}
                try:
                    db.reels.insert_one(doc); s += 1
                except DuplicateKeyError:
                    d += 1
            saved += s
            print(f"[{args.pipeline}] {bucket} {i}/{len(terms)} {term!r}: {len(items)} -> {s} new, {d} dup, {f} filt | bucket {saved}", flush=True)
        print(f"[done] {bucket}/{args.pipeline}: +{saved}", flush=True)


if __name__ == "__main__":
    main()
