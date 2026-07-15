#!/usr/bin/env python3
"""Seed the 5-god supply list for both Instagram and Pinterest (idempotent).

Each god gets two sources — one per platform — tagged with `category=<god>` and
capped at `max_save=50`, so the DB bifurcates by god + platform.

    python seed_gods.py            # add the god sources (skips any that exist)
    python seed_gods.py --reset    # delete ALL sources first, then seed fresh

Instagram uses devotional hashtags (the practical equivalent of "<god> background
videos"); Pinterest uses a "<god> background video" keyword search with
searchScope=videos (server-side video filtering).
"""

import argparse

from pymongo.errors import DuplicateKeyError

from sourcing import sources as src
from sourcing.config import load as load_config
from sourcing.db import get_db, ensure_indexes

# IG devotional hashtags are image-heavy; "...status" / "...reels" tags are the
# video-status content we actually want (short vertical devotional videos).
GODS = {
    "Shiva":    {"ig": ["mahadevstatus", "mahakalstatus", "shivareels"],       "pin": "shiva background video"},
    "Hanuman":  {"ig": ["hanumanstatus", "hanumanreels", "bajrangbalistatus"], "pin": "hanuman background video"},
    "Ganesha":  {"ig": ["ganeshstatus", "ganeshreels", "ganpatistatus"],       "pin": "ganesha background video"},
    "Lakshmi":  {"ig": ["mahalaxmistatus", "lakshmistatus", "lakshmireels"],   "pin": "lakshmi background video"},
    "Suryadev": {"ig": ["suryadevstatus", "chhathpujastatus", "suryastatus"],  "pin": "surya dev background video"},
}
MAX_SAVE = 50
IG_FILTERS = {"min_views": 0, "require_fields": ["video_url"]}  # relax view floor to hit 50/god


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reset", action="store_true", help="Delete all existing sources first")
    args = ap.parse_args()

    cfg = load_config()
    db = get_db(cfg["mongo_uri"], cfg["db_name"])
    ensure_indexes(db)

    if args.reset:
        for s in list(db.sources.find({}, {"_id": 1})):
            src.remove_source(db, s["_id"])
        print("reset: cleared all sources")

    added = skipped = 0
    for god, q in GODS.items():
        for name, kw in ((f"{god.lower()}-instagram",
                          dict(platform="instagram", stype="hashtag", queries=q["ig"], filters=IG_FILTERS)),
                         (f"{god.lower()}-pinterest",
                          dict(platform="pinterest", stype="keyword", queries=[q["pin"]]))):
            try:
                src.add_source(db, name=name, category=god, max_save=MAX_SAVE, **kw)
                added += 1
                print(f"  + {name:22} ({kw['platform']}/{kw['stype']}, cat={god}, cap={MAX_SAVE})")
            except DuplicateKeyError:
                skipped += 1
                print(f"  = {name:22} already exists")

    print(f"\nDone: {added} added, {skipped} skipped. Total sources: {db.sources.count_documents({})}")
    print("Next: python -m sourcing.fetch --platform instagram && "
          "python -m sourcing.fetch --platform pinterest && python -m sourcing.download")


if __name__ == "__main__":
    main()
