#!/usr/bin/env python3
"""Merge keywords.json into the live keyword sources (Pinterest keyword-search).

Multi-word phrases go to keyword-type Pinterest sources (searchScope=videos).
Existing sources are extended (deduped $addToSet); new gods get new sources.
Re-runnable and idempotent.

    python integrate_keywords.py            # merge + print final per-genre/god lists
    python integrate_keywords.py --dry-run  # show what would change, write nothing
"""

import argparse
import json
from pathlib import Path

from sourcing import sources as src
from sourcing.config import load as load_config
from sourcing.db import get_db, ensure_indexes


def slug(s):
    return s.lower().replace(" ", "").replace("_", "")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    kw = json.loads(Path("keywords.json").read_text())
    cfg = load_config()
    db = get_db(cfg["mongo_uri"], cfg["db_name"]); ensure_indexes(db)

    def upsert_kw_source(name, phrases, genre, category):
        existing = db.sources.find_one({"_id": name})
        if args.dry_run:
            have = set(existing["queries"]) if existing else set()
            new = [p for p in phrases if p not in have]
            print(f"  {name}: {'+'+str(len(new)) if existing else 'CREATE '+str(len(phrases))} "
                  f"({'new: '+', '.join(new[:3])+'…' if new else 'no change'})")
            return
        if existing:
            src.add_queries(db, name, phrases)              # dedup append
        else:
            src.add_source(db, name=name, platform="pinterest", stype="keyword",
                           queries=phrases, genre=genre, category=category, max_save=50)

    print("Devotion (per god → Pinterest keyword source):")
    for god, phrases in kw["devotion"].items():
        upsert_kw_source(f"{slug(god)}-pinterest", phrases, "devotion", god)

    print("Genres (→ Pinterest keyword source):")
    for genre, phrases in kw["genres"].items():
        upsert_kw_source(f"{genre}-pinterest", phrases, genre, None)

    if args.dry_run:
        return

    # ---- final review dump ----
    print("\n" + "=" * 70)
    print("FINAL keyword/hashtag lists per genre  (review)")
    print("=" * 70)
    for s in db.sources.find({"type": {"$in": ["hashtag", "keyword"]}}).sort(
            [("genre", 1), ("category", 1), ("platform", 1)]):
        kind = "IG hashtags " if s["type"] == "hashtag" else "PIN keywords"
        cat = f" / {s['category']}" if s.get("category") else ""
        print(f"\n[{s.get('genre')}{cat}] {kind} ({len(s['queries'])}):")
        for q in s["queries"]:
            print(f"    - {q}")


if __name__ == "__main__":
    main()
