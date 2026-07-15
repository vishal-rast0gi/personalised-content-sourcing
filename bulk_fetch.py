#!/usr/bin/env python3
"""Deep, keyword-level bulk fetch toward a target pool size (one category).

Pinterest has no pagination, and batching all keywords in one run splits maxItems
across them. So this runs EACH keyword as its own deep run (searchQueries=[kw],
maxItems=--per-keyword), dedup-saving toward --target. Stops when the category
pool reaches --target or the keywords are exhausted.

Incremental + resumable: every clip is committed immediately and dedup (_id=
shortcode) makes re-runs safe — kill and re-run any time; it picks up where the
pool count left off.

    python bulk_fetch.py --source shiva-pinterest --target 5000 --per-keyword 300
"""

import argparse
from datetime import datetime, timezone

from apify_client import ApifyClient
from pymongo.errors import DuplicateKeyError

from sourcing import actors
from sourcing.config import load as load_config
from sourcing.db import get_db, ensure_indexes, log_run


def _now():
    return datetime.now(timezone.utc).isoformat()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", required=True)
    ap.add_argument("--target", type=int, default=5000)
    ap.add_argument("--per-keyword", type=int, default=300)
    args = ap.parse_args()

    cfg = load_config()
    db = get_db(cfg["mongo_uri"], cfg["db_name"]); ensure_indexes(db)
    s = db.sources.find_one({"_id": args.source})
    if not s:
        print(f"no source {args.source}"); return
    actor = cfg["actors"][s["actor"]]
    fm = actors.merge_field_map(actor)
    filters = {"require_fields": ["video_url"], **(actor.get("filters") or {}), **(s.get("filters") or {})}
    actor_id = actor["actor_id"]
    svf = actor.get("source_value_field")          # e.g. apidojo inputSource → per-keyword attribution
    template = actor["input"]                        # actor-agnostic: build input from its own template
    client = ApifyClient(cfg["apify_token"])
    started = datetime.now(timezone.utc)

    pool_q = {"category": s.get("category"), "platform": s["platform"]}
    pool = db.reels.count_documents(pool_q)          # in-memory running count
    start_pool = pool
    print(f"[bulk] {args.source} target={args.target} per_keyword={args.per_keyword} "
          f"keywords={len(s['queries'])} start_pool={start_pool}", flush=True)

    per_kw = {}
    saved_total = 0
    for i, kw in enumerate(s["queries"], 1):
        if pool >= args.target:
            print(f"[bulk] target {args.target} reached (pool={pool}); stopping.", flush=True)
            break
        # actor-agnostic: {query} (hashtag actor) and {queries} (pinterest/ig-keyword) both resolve
        run_input = actors.build_run_input(template, query=kw, queries=[kw])
        for cap in ("maxItems", "max_items"):   # apidojo/memo23 use maxItems; hashtag actor uses max_items
            if cap in run_input:
                run_input[cap] = args.per_keyword
        try:
            items = actors.run_actor(client, actor_id, run_input)
        except Exception as e:  # noqa: BLE001
            print(f"[bulk] {i}/{len(s['queries'])} {kw!r} ERROR {str(e)[:80]}", flush=True)
            per_kw[kw] = {"error": str(e)[:80]}
            continue
        saved = dup = filt = 0
        for raw in items:
            reel = actors.normalize_item(raw, fm)
            sc = reel.get("shortcode")
            if not sc:
                continue
            ok, _r = actors.passes_filters(reel, filters)
            if not ok:
                filt += 1; continue
            sv = (actors.resolve_path(raw, svf) if svf else None) or kw   # inputSource → keyword
            doc = {"_id": sc, **reel, "platform": s["platform"], "genre": s.get("genre"),
                   "category": s.get("category"), "source_name": s["name"], "source_type": s["type"],
                   "source_value": sv, "actor": s["actor"], "status": "NEW", "discovered_at": _now()}
            try:
                db.reels.insert_one(doc); saved += 1; pool += 1
            except DuplicateKeyError:
                dup += 1
            if pool >= args.target:
                break
        saved_total += saved
        per_kw[kw] = {"fetched": len(items), "saved": saved, "dup": dup, "filtered": filt}
        print(f"[bulk] {i}/{len(s['queries'])} {kw!r}: {len(items)} fetched -> {saved} new, "
              f"{dup} dup, {filt} filtered | pool={pool}", flush=True)

    final_pool = db.reels.count_documents(pool_q)
    db.sources.update_one({"_id": args.source},
                          {"$set": {"last_run": _now()}, "$inc": {"saved_total": saved_total}})
    log_run(db, started_at=started, status="ok", step="bulk_fetch",
            totals={"saved": saved_total, "target": args.target, "pool": final_pool}, per_keyword=per_kw)
    print(f"[bulk] DONE. new={saved_total} | {s.get('category')}/{s['platform']} pool={final_pool}", flush=True)


if __name__ == "__main__":
    main()
