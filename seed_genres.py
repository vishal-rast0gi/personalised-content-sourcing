#!/usr/bin/env python3
"""Seed the full genre-wise supply list for both Instagram and Pinterest.

Seven genres, each seeded with on-theme background hashtags (IG, scrape_type=top
→ actual reels) and background-video keywords (Pinterest, searchScope=videos):

  devotion       — per-god sources (Shiva/Hanuman/Ganesha/Lakshmi/Suryadev),
                   category=<god>
  horoscope      — cosmic / galaxy / zodiac backgrounds
  shayari        — moonlight / rain / candles / flowers backgrounds
  good_morning   — sunrise / morning nature backgrounds
  good_evening   — sunset / evening backgrounds
  good_night     — night sky / moon / stars backgrounds
  quotes         — aesthetic / motivational backgrounds

Every reel is stamped with genre + category + platform. Hashtag/keyword lists are
deduped ($addToSet); reel dedup is by _id=shortcode. Idempotent — existing
sources are skipped.

    python seed_genres.py                 # add all genres (skip existing)
    python seed_genres.py --reset         # wipe ALL sources first, then seed
    python seed_genres.py --only horoscope shayari   # seed just these genres
"""

import argparse

from pymongo.errors import DuplicateKeyError

from sourcing import sources as src
from sourcing.config import load as load_config
from sourcing.db import get_db, ensure_indexes

MAX_SAVE = 50
IG_FILTERS = {"min_views": 0, "require_fields": ["video_url"]}

# devotion is special: one source pair PER GOD, category=<god>
DEVOTION = {
    "Shiva":    {"ig": ["mahadevstatus", "mahakalstatus", "shivareels"],       "pin": "shiva background video"},
    "Hanuman":  {"ig": ["hanumanstatus", "hanumanreels", "bajrangbalistatus"], "pin": "hanuman background video"},
    "Ganesha":  {"ig": ["ganeshstatus", "ganeshreels", "ganpatistatus"],       "pin": "ganesha background video"},
    "Lakshmi":  {"ig": ["mahalaxmistatus", "lakshmistatus", "lakshmireels"],   "pin": "lakshmi background video"},
    "Suryadev": {"ig": ["suryadevstatus", "chhathpujastatus", "suryastatus"],  "pin": "surya dev background video"},
}

# other genres: one IG + one Pinterest source each (category=None)
GENRES = {
    "horoscope": {
        "ig":  ["galaxyvideo", "cosmicvibes", "zodiacsigns"],
        "pin": ["galaxy background video", "zodiac aesthetic video", "cosmic background video"],
    },
    "shayari": {
        "ig":  ["rainvibes", "moonlightvibes", "candlelightvibes"],
        "pin": ["rain background video", "moonlight background video",
                "candle background video", "flowers background video"],
    },
    "good_morning": {
        "ig":  ["goodmorningstatus", "morningvibes", "sunrisevideo"],
        "pin": ["good morning background video", "sunrise nature background video"],
    },
    "good_evening": {
        "ig":  ["goodeveningstatus", "eveningvibes", "sunsetvideo"],
        "pin": ["good evening background video", "sunset background video"],
    },
    "good_night": {
        "ig":  ["goodnightstatus", "nightvibes", "moonvibes"],
        "pin": ["good night background video", "night sky background video"],
    },
    "quotes": {
        "ig":  ["quotesstatus", "motivationstatus", "quotesvideo"],
        "pin": ["motivational quote background video", "aesthetic quotes video"],
    },
}


def _add(db, **kw):
    try:
        src.add_source(db, max_save=MAX_SAVE, **kw)
        print(f"  + {kw['name']:26} ({kw['platform']}/{kw['stype']}, genre={kw['genre']}"
              f"{', cat='+kw['category'] if kw.get('category') else ''})")
        return 1, 0
    except DuplicateKeyError:
        print(f"  = {kw['name']:26} exists")
        return 0, 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reset", action="store_true", help="Delete ALL sources first")
    ap.add_argument("--only", nargs="+", help="Seed only these genres")
    args = ap.parse_args()

    cfg = load_config()
    db = get_db(cfg["mongo_uri"], cfg["db_name"]); ensure_indexes(db)

    if args.reset:
        for s in list(db.sources.find({}, {"_id": 1})):
            src.remove_source(db, s["_id"])
        print("reset: cleared all sources")

    want = set(args.only) if args.only else None
    added = skipped = 0

    # devotion (per-god)
    if not want or "devotion" in want:
        for god, q in DEVOTION.items():
            # names match the existing devotion sources (seed_gods.py) so re-runs skip them
            a, s = _add(db, name=f"{god.lower()}-instagram", platform="instagram",
                        stype="hashtag", queries=q["ig"], genre="devotion", category=god, filters=IG_FILTERS)
            added += a; skipped += s
            a, s = _add(db, name=f"{god.lower()}-pinterest", platform="pinterest",
                        stype="keyword", queries=[q["pin"]], genre="devotion", category=god)
            added += a; skipped += s

    # other genres (one pair each)
    for genre, q in GENRES.items():
        if want and genre not in want:
            continue
        a, s = _add(db, name=f"{genre}-instagram", platform="instagram", stype="hashtag",
                    queries=q["ig"], genre=genre, filters=IG_FILTERS)
        added += a; skipped += s
        a, s = _add(db, name=f"{genre}-pinterest", platform="pinterest", stype="keyword",
                    queries=q["pin"], genre=genre)
        added += a; skipped += s

    print(f"\nDone: {added} added, {skipped} skipped. Total sources: {db.sources.count_documents({})}")


if __name__ == "__main__":
    main()
