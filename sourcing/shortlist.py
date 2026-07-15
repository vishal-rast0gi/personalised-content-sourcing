#!/usr/bin/env python3
"""Mine fetched reels to build a genre-wise dataset of prolific creators.

Authors who show up repeatedly in a genre's fetched content are the accounts
that *constantly post that domain* — exactly the profiles worth scraping directly
for daily supply. This aggregates `reels` by (genre, platform, author), keeps the
ones at/above a post-count threshold, and upserts them into the `profiles`
collection tagged by genre.

    python -m sourcing.shortlist                      # build/update profiles (min 2 posts)
    python -m sourcing.shortlist --min-count 3        # stricter "constant poster" bar
    python -m sourcing.shortlist --seed-sources       # ALSO create profile-type sources
                                                       #   (disabled) per genre+platform for
                                                       #   checkpoint daily-supply
    python -m sourcing.shortlist --top 15             # cap profiles seeded per genre+platform

`profiles` doc: _id=<platform>:<genre>:<username>, with post_count, categories,
sample shortcodes, first/last seen. Re-runnable — counts refresh each time.
"""

import argparse
from datetime import datetime, timezone

from rich.console import Console
from rich.table import Table
from rich import box

from sourcing import sources as src
from sourcing.config import load as load_config
from sourcing.db import get_db, ensure_indexes

console = Console()


def build(db, min_count: int):
    """Aggregate reels -> prolific (genre, platform, author) rows."""
    rows = list(db.reels.aggregate([
        {"$match": {"author": {"$nin": [None, ""]}, "genre": {"$nin": [None, ""]}}},
        {"$group": {
            "_id": {"genre": "$genre", "platform": "$platform", "author": "$author"},
            "post_count": {"$sum": 1},
            "categories": {"$addToSet": "$category"},
            "samples": {"$push": "$_id"},
            "first_seen": {"$min": "$discovered_at"},
            "last_seen": {"$max": "$discovered_at"},
        }},
        {"$match": {"post_count": {"$gte": min_count}}},
        {"$sort": {"post_count": -1}},
    ]))
    now = datetime.now(timezone.utc).isoformat()
    for r in rows:
        g, p, a = r["_id"]["genre"], r["_id"]["platform"], r["_id"]["author"]
        cats = [c for c in r.get("categories", []) if c]
        db.profiles.update_one(
            {"_id": f"{p}:{g}:{a}"},
            {"$set": {
                "username": a, "platform": p, "genre": g,
                "post_count": r["post_count"], "categories": cats,
                "sample_shortcodes": r["samples"][:5],
                "last_seen": r["last_seen"], "updated_at": now,
            }, "$setOnInsert": {"first_seen": r["first_seen"]}},
            upsert=True,
        )
    return rows


def seed_profile_sources(db, top: int):
    """Create one profile-type source per (genre, platform) from the top creators,
    so they can feed the checkpoint daily-supply. Created DISABLED — enable when
    you're ready to spend Apify budget scraping profiles directly."""
    made = 0
    genres = db.profiles.distinct("genre")
    for g in genres:
        for p in ("instagram", "pinterest"):
            top_users = [d["username"] for d in
                         db.profiles.find({"genre": g, "platform": p})
                           .sort("post_count", -1).limit(top)]
            if not top_users:
                continue
            name = f"{g}-{p}-creators"
            db.sources.update_one(
                {"_id": name},
                {"$set": {"name": name, "platform": p, "type": "profile",
                          "actor": src.default_actor(p, "profile"), "queries": top_users,
                          "genre": g, "category": None, "enabled": False,
                          "max_save": None, "filters": {}, "checkpoints": {}},
                 "$setOnInsert": {"last_run": None, "saved_total": 0,
                                  "added_at": datetime.now(timezone.utc).isoformat()}},
                upsert=True,
            )
            made += 1
    return made


def main():
    ap = argparse.ArgumentParser(description="Build genre-wise prolific-creator dataset from reels")
    ap.add_argument("--min-count", type=int, default=2, help="Min posts in a genre to shortlist (default 2)")
    ap.add_argument("--seed-sources", action="store_true", help="Also create (disabled) profile sources per genre+platform")
    ap.add_argument("--top", type=int, default=20, help="Max creators per genre+platform when seeding sources")
    args = ap.parse_args()

    cfg = load_config()
    db = get_db(cfg["mongo_uri"], cfg["db_name"]); ensure_indexes(db)

    rows = build(db, args.min_count)
    total = db.profiles.count_documents({})
    console.print(f"\n[bold]Shortlisted {len(rows)} creators[/bold] (>= {args.min_count} posts). "
                  f"Profiles collection now: {total}\n")

    # per-genre summary + top creators
    t = Table("Genre", "Platform", "Creators", "Top creator (posts)", box=box.SIMPLE)
    seen = {}
    for r in rows:
        key = (r["_id"]["genre"], r["_id"]["platform"])
        seen.setdefault(key, []).append(r)
    for (g, p), rs in sorted(seen.items()):
        top = rs[0]
        t.add_row(g, p, str(len(rs)), f"@{top['_id']['author']} ({top['post_count']})")
    console.print(t)

    if args.seed_sources:
        n = seed_profile_sources(db, args.top)
        console.print(f"\n[green]Seeded/updated {n} profile-type source(s)[/green] "
                      f"(disabled — enable + fetch for checkpoint daily-supply).")


if __name__ == "__main__":
    main()
