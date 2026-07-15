#!/usr/bin/env python3
"""Purpose-tuned Pinterest harvest — background/loop/wallpaper intent per god.

memo23 caps per keyword (~100-150) but NOT across keywords, and each distinct
phrasing surfaces a different ranked set. So we "exploit" that by crossing each
god's aliases with BACKGROUND-specific intent phrasings (live wallpaper, motion
background, animated wallpaper, loop, 4k, 3d) — content we actually want, not
generic god posts. Deduped against the existing pool, so it only adds net-new.

    python pinterest_tuned_harvest.py --per-keyword 150 [--only Shiva Krishna]
"""

import argparse
from datetime import datetime, timezone

from apify_client import ApifyClient
from pymongo.errors import DuplicateKeyError

from sourcing import actors
from sourcing.config import load as load_config
from sourcing.db import get_db, ensure_indexes

INTENT = ["live wallpaper", "4k live wallpaper", "animated wallpaper", "motion background",
          "background video 4k", "cinematic video status", "3d animation video", "aesthetic loop video"]

ALIASES = {
    "Shiva":       ["mahadev", "shiva", "mahakal"],
    "Hanuman":     ["hanuman", "bajrangbali"],
    "Krishna":     ["krishna", "radha krishna"],
    "Ganesha":     ["ganesh", "ganpati bappa"],
    "Lakshmi":     ["mahalakshmi", "lakshmi"],
    "Suryadev":    ["surya dev", "surya bhagwan"],
    "Khatu Shyam": ["khatu shyam", "shyam baba"],
    "Vishnu":      ["vishnu", "narayan"],
}


def _now():
    return datetime.now(timezone.utc).isoformat()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-keyword", type=int, default=150)
    ap.add_argument("--only", nargs="+")
    args = ap.parse_args()

    cfg = load_config()
    db = get_db(cfg["mongo_uri"], cfg["db_name"]); ensure_indexes(db)
    client = ApifyClient(cfg["apify_token"])
    actor = cfg["actors"]["pinterest-video-search"]
    fm = actors.merge_field_map(actor)
    slug = lambda g: g.lower().replace(" ", "")

    gods = args.only or list(ALIASES)
    for god in gods:
        kws = [f"{a} {suf}" for a in ALIASES[god] for suf in INTENT]
        name = f"{slug(god)}-pinterest"
        print(f"\n########## {god} ({len(kws)} tuned keywords) ##########", flush=True)
        saved = 0
        for i, kw in enumerate(kws, 1):
            try:
                run = client.actor(actor["actor_id"]).call(
                    run_input={"searchQueries": [kw], "searchScope": "videos", "maxItems": args.per_keyword})
                items = list(client.dataset(run.default_dataset_id).iterate_items())
            except Exception as e:  # noqa: BLE001
                print(f"[harv] {i}/{len(kws)} {kw!r} err {str(e)[:60]}", flush=True); continue
            s = d = f = 0
            for raw in items:
                reel = actors.normalize_item(raw, fm)
                sc = reel.get("shortcode")
                if not sc or not reel.get("video_url"):
                    f += 1; continue
                doc = {"_id": sc, **reel, "platform": "pinterest", "genre": "devotion", "category": god,
                       "source_name": name, "source_type": "keyword", "source_value": kw,
                       "actor": "pinterest-video-search", "status": "NEW", "discovered_at": _now()}
                try:
                    db.reels.insert_one(doc); s += 1
                except DuplicateKeyError:
                    d += 1
            saved += s
            print(f"[harv] {i}/{len(kws)} {kw!r}: {len(items)} fetched -> {s} new, {d} dup | god_total {saved}", flush=True)
        # union tuned keywords into the source record
        db.sources.update_one({"_id": name},
                              {"$addToSet": {"queries": {"$each": kws}},
                               "$set": {"last_run": _now()}, "$inc": {"saved_total": saved}}, upsert=False)
        print(f"[done] {god}: +{saved} net-new pinterest", flush=True)


if __name__ == "__main__":
    main()
