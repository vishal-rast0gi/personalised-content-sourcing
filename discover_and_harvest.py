#!/usr/bin/env python3
"""Cinematic hashtag DISCOVERY + deep HARVEST for devotion gods (Instagram).

Per god:
  1) DISCOVERY — sample a few curated cinematic seed tags, mine the co-occurring
     `hashtags` on those posts, and keep the ones that carry a cinematic signal
     (art/4k/3d/cinematic/aesthetic/wallpaper/aiart/animation/artwork/hd) AND the
     god's name stem. This surfaces real tags we'd never guess (#mahadevedits, …).
  2) HARVEST — deep-fetch every tag (seeds + discovered) via breathtaking_anthem
     scrape_type=top at --per-tag maxItems, video-only, dedup-saving to Mongo.

No max_save cap (bulk-style). Hashtag actor returns no dimensions, so 9:16/res is
NOT filtered here — do that post-download via ffprobe.

    python discover_and_harvest.py --per-tag 300 --discover-sample 40 --max-discovered 8
"""

import argparse
from collections import Counter
from datetime import datetime, timezone

from apify_client import ApifyClient
from pymongo.errors import DuplicateKeyError

from sourcing import actors
from sourcing.config import load as load_config
from sourcing.db import get_db, ensure_indexes

ACTOR = "breathtaking_anthem/instagram-hashtag-posts-scraper"
SIGNAL = ("art", "4k", "3d", "cinematic", "aesthetic", "wallpaper", "aiart",
          "animation", "artwork", "hd", "digitalart")

SEEDS = {
    "Shiva":       (["mahadev4k","mahadevart","mahadevcinematic","adiyogi","nataraja","mahakalart","shivaaiart","mahadevwallpaper"],
                    ("mahadev","mahakal","shiv","bholenath","shambhu","adiyogi","nataraj","rudra","kailash")),
    "Hanuman":     (["hanuman4k","hanumanart","hanumancinematic","bajrangbaliart","hanumanaiart","hanumanwallpaper"],
                    ("hanuman","bajrangbali","balaji","sankatmochan","panchmukhi")),
    "Krishna":     (["krishna4k","krishnaart","krishnacinematic","radhakrishnaart","kanhaart","krishnaaiart","krishnawallpaper"],
                    ("krishna","radha","kanha","banke","madhav","gopal","vrindavan")),
    "Ganesha":     (["ganesha4k","ganeshart","ganeshacinematic","ganpatiart","ganeshaaiart","ganeshawallpaper"],
                    ("ganesh","ganpati","bappa","vinayak")),
    "Lakshmi":     (["lakshmi4k","lakshmiart","mahalakshmiart","lakshmiaiart","maalakshmiart"],
                    ("lakshmi","laxmi")),
    "Suryadev":    (["surya4k","suryaart","suryadevart","suryaaiart","suryawallpaper"],
                    ("surya","suryadev")),
    "Khatu Shyam": (["khatushyam4k","khatushyamart","shyambabaart","khatushyamaiart","khatushyamwallpaper"],
                    ("khatushyam","shyam","khatu")),
    "Vishnu":      (["vishnu4k","vishnuart","vishnucinematic","narayanart","vishnuaiart","vishnuwallpaper"],
                    ("vishnu","narayan","hari")),
}


def _now():
    return datetime.now(timezone.utc).isoformat()


def fetch_tag(client, tag, mx):
    run = client.actor(ACTOR).call(run_input={"hashtag": tag, "scrape_type": "top", "max_items": mx})
    return list(client.dataset(run.default_dataset_id).iterate_items())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-tag", type=int, default=300, help="maxItems per harvest tag")
    ap.add_argument("--discover-sample", type=int, default=40, help="maxItems per seed during discovery")
    ap.add_argument("--max-discovered", type=int, default=8, help="max discovered tags to add per god")
    ap.add_argument("--only", nargs="+", help="limit to these gods")
    args = ap.parse_args()

    cfg = load_config()
    db = get_db(cfg["mongo_uri"], cfg["db_name"]); ensure_indexes(db)
    client = ApifyClient(cfg["apify_token"])
    slug = lambda g: g.lower().replace(" ", "")

    gods = args.only or list(SEEDS)
    for god in gods:
        seeds, stems = SEEDS[god]
        print(f"\n########## {god} ##########", flush=True)

        # 1) DISCOVERY
        co = Counter()
        for seed in seeds[:3]:
            try:
                items = fetch_tag(client, seed, args.discover_sample)
            except Exception as e:  # noqa: BLE001
                print(f"[disc] {seed!r} err {str(e)[:60]}", flush=True); continue
            for it in items:
                for h in (it.get("hashtags") or []):
                    hl = str(h).lower().lstrip("#")
                    if any(w in hl for w in SIGNAL) and any(st in hl for st in stems) and hl not in seeds:
                        co[hl] += 1
        discovered = [t for t, _ in co.most_common(args.max_discovered)]
        tags = list(dict.fromkeys(seeds + discovered))
        print(f"[disc] seeds={len(seeds)} discovered={discovered}", flush=True)

        # persist the tag set on the source
        name = f"{slug(god)}-instagram"
        db.sources.update_one({"_id": name}, {"$set": {
            "name": name, "platform": "instagram", "type": "hashtag", "actor": "instagram-hashtag",
            "queries": tags, "genre": "devotion", "category": god, "enabled": True,
            "max_save": None, "filters": {"min_views": 0, "require_fields": ["video_url"]}},
            "$setOnInsert": {"checkpoints": {}, "last_run": None, "saved_total": 0, "added_at": _now()}},
            upsert=True)

        # 2) HARVEST (deep, video-only, dedup)
        saved = 0
        for i, tag in enumerate(tags, 1):
            try:
                items = fetch_tag(client, tag, args.per_tag)
            except Exception as e:  # noqa: BLE001
                print(f"[harv] {i}/{len(tags)} {tag!r} err {str(e)[:60]}", flush=True); continue
            s = d = f = 0
            for raw in items:
                if raw.get("media_type") != 2 and not raw.get("video_url"):
                    f += 1; continue
                reel = actors.normalize_item(raw, actors.merge_field_map(cfg["actors"]["instagram-hashtag"]))
                sc = reel.get("shortcode")
                if not sc or not reel.get("video_url"):
                    f += 1; continue
                doc = {"_id": sc, **reel, "platform": "instagram", "genre": "devotion", "category": god,
                       "source_name": name, "source_type": "hashtag", "source_value": tag,
                       "actor": "instagram-hashtag", "status": "NEW", "discovered_at": _now()}
                try:
                    db.reels.insert_one(doc); s += 1
                except DuplicateKeyError:
                    d += 1
            saved += s
            print(f"[harv] {i}/{len(tags)} #{tag}: {len(items)} fetched -> {s} new, {d} dup, {f} non-video | god_total {saved}", flush=True)
        db.sources.update_one({"_id": name}, {"$set": {"last_run": _now()}, "$inc": {"saved_total": saved}})
        print(f"[done] {god}: +{saved} new (tags={len(tags)})", flush=True)


if __name__ == "__main__":
    main()
