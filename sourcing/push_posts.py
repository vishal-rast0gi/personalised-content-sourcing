#!/usr/bin/env python3
"""Push downloaded reels to personalised-content-service /content-source.

Registers each usable reel as a content source, then marks it in Mongo so we
never push the same one twice (resumable, like every other step).

    POST https://apis.sharechat.com/personalised-content-service/v1/content-source
    header  Authorization: Bearer <token>       (env PCS_TOKEN, or --token)
    body    {cdnUrl, genre, deity, shortcode, platform}
    -> 200 on create

Marking: on success the reel gets  content_source_status="ADDED",
content_source_at=<ts>, and content_source_id (if the API returns one). Pending
= usable reel (DOWNLOADED, size>0, genre+category set) not yet ADDED. We use a
DEDICATED field, NOT `status`, so this doesn't disturb the download / sc_upload
state machine.

    python -m sourcing.push_posts --count 100
    python -m sourcing.push_posts --count 100 --category Shiva
    python -m sourcing.push_posts --dry-run --count 5

  NOTE: apis.sharechat.com is behind Cloudflare bot-management, which blocks
  automated clients (this script) unless the caller is whitelisted. Until the
  running host is whitelisted this will get an HTML 403 wall. Use
  --prepare / --mark (below) to drive the POSTs from a browser meanwhile.

Browser-assisted flow (works today, since browsers pass Cloudflare):
    python -m sourcing.push_posts --prepare payloads.json --count 100
    # paste payloads into the console snippet, collect succeeded shortcodes -> ok.json
    python -m sourcing.push_posts --mark ok.json
"""

import argparse
import json
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from threading import Lock

import requests
from rich.console import Console

from sourcing.config import load as load_config
from sourcing.db import get_db, ensure_indexes, log_run
from sourcing.sc_upload import RateLimiter   # reuse the leaky-bucket limiter

console = Console()

API_URL = "https://apis.sharechat.com/personalised-content-service/v1/content-source"
# WAF bypass header — Cloudflare has an allow rule keyed on this; without it the
# request is blocked as a bot before reaching the app. Override via env if rotated.
SUPPLY_HEADER = os.getenv("SUPPLY_REQ_HEADER", "IBIHgI6ebhx/So5QYwPSDw==")
DEFAULT_WORKERS = 8
# content-supply API limit: 150 calls / 5 min = 0.5 req/s. Steady pacing at this
# rate never exceeds 150 in any 5-min window. This is the enforced default.
DEFAULT_RATE = 150 / 300     # = 0.5 req/s
MAX_RETRIES = 3

# The content-source API's cdnUrl expects a ShareChat-CDN URL, so a reel is
# pushable only once sc_upload has set sc_url, and not already pushed.
# PENDING additionally requires a deity (category) — used by --count / --per-deity.
# PUSHABLE drops that, for --per-genre where a --deity-default supplies deity.
PUSHABLE = {
    "sc_url": {"$nin": [None, ""]},
    "genre": {"$nin": [None, ""]},
    "content_source_status": {"$ne": "ADDED"},
}
PENDING = {**PUSHABLE, "category": {"$nin": [None, ""]}}


def payload(reel: dict, deity_default: str | None = None) -> dict | None:
    deity = reel.get("category") or deity_default
    if not deity:
        return None            # API requires deity; skip reels we can't supply one for
    return {
        "cdnUrl": reel["sc_url"],          # ShareChat CDN url from sc_upload
        "genre": reel["genre"],
        "deity": deity,
        "shortcode": reel["_id"],
        "platform": reel["platform"],
    }


def mark_added(db, shortcode, source_id=None):
    db.reels.update_one({"_id": shortcode}, {"$set": {
        "content_source_status": "ADDED",
        "content_source_id": source_id,
        "content_source_at": datetime.now(timezone.utc).isoformat(),
        "content_source_error": None,
    }})


def push_one(reel, token, db, lock, deity_default=None, limiter=None) -> dict:
    sc = reel["_id"]
    body_payload = payload(reel, deity_default)
    if body_payload is None:
        return {"id": sc, "ok": False, "error": "no deity (category null and no --deity-default)"}
    if limiter:
        limiter.wait()
    try:
        r = requests.post(API_URL, headers={"Authorization": f"Bearer {token}",
                                            "Content-Type": "application/json",
                                            "x-supply-req": SUPPLY_HEADER},
                          json=body_payload, timeout=60)
        if r.status_code not in (200, 201):
            with lock:
                db.reels.update_one({"_id": sc}, {"$set": {"content_source_error": r.text[:200]},
                                                 "$inc": {"content_source_retry": 1}})
            return {"id": sc, "ok": False, "error": f"HTTP {r.status_code}: {r.text[:120]}"}
        body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        source_id = (body.get("data") or {}).get("id") if isinstance(body.get("data"), dict) else None
        with lock:
            mark_added(db, sc, source_id)
        return {"id": sc, "ok": True, "source_id": source_id}
    except Exception as e:  # noqa: BLE001
        return {"id": sc, "ok": False, "error": str(e)[:200]}


def fetch_pending(db, count, category=None, genre=None, base=PENDING):
    q = dict(base)
    if category:
        q["category"] = category
    if genre:
        q["genre"] = genre
    cur = db.reels.find(q)
    # count>0: bounded top-K (safe to sort). count==0: push ALL, and skip the sort
    # so a full 29k+ backlog doesn't blow Mongo's 32MB in-memory sort cap.
    if count:
        cur = cur.sort("discovered_at", 1).limit(count)
    return list(cur)


def main():
    ap = argparse.ArgumentParser(description="Push reels -> personalised-content-service")
    ap.add_argument("--count", type=int, default=100)
    ap.add_argument("--per-deity", type=int, metavar="N",
                    help="push up to N per deity instead of --count total")
    ap.add_argument("--per-genre", type=int, metavar="N",
                    help="push up to N per genre (deity from category, or --deity-default)")
    ap.add_argument("--deity-default", metavar="D",
                    help="deity to send when a reel has no category (e.g. 'none' for non-devotion)")
    ap.add_argument("--exclude-genre", action="append", default=[],
                    help="genre(s) to skip in --per-genre (repeatable)")
    ap.add_argument("--category", help="only this deity")
    ap.add_argument("--rate", type=float, default=DEFAULT_RATE,
                    help=f"max requests/sec (default {DEFAULT_RATE:.3g} = 150/5min API limit; 0 = unlimited)")
    ap.add_argument("--token", default=os.getenv("PCS_TOKEN"), help="bearer token (or env PCS_TOKEN)")
    ap.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--prepare", metavar="FILE", help="write N pending payloads to FILE, don't POST (for browser)")
    ap.add_argument("--mark", metavar="FILE", help="mark shortcodes in FILE (json list) as ADDED, then exit")
    args = ap.parse_args()

    cfg = load_config()
    db = get_db(cfg["mongo_uri"], cfg["db_name"])
    ensure_indexes(db)

    # --mark: reconcile DB from a browser run's succeeded shortcodes
    if args.mark:
        codes = json.load(open(args.mark))
        for sc in codes:
            mark_added(db, sc)
        console.print(f"[green]marked {len(codes)} reels ADDED[/green]")
        return

    if args.per_genre:
        genres = sorted(x for x in db.reels.distinct("genre", PUSHABLE)
                        if x and x not in args.exclude_genre)
        pending = []
        for g in genres:
            got = fetch_pending(db, args.per_genre, genre=g, base=PUSHABLE)
            pending += got
            console.print(f"[dim]  {g}: {len(got)} pending[/dim]")
    elif args.per_deity:
        deities = sorted(x for x in db.reels.distinct("category", PENDING) if x)
        pending = []
        for d in deities:
            got = fetch_pending(db, args.per_deity, category=d)
            pending += got
            console.print(f"[dim]  {d}: {len(got)} pending[/dim]")
    else:
        # With a deity-default, --count can span all genres (non-devotion included);
        # otherwise it's devotion-only (deity required).
        base = PUSHABLE if args.deity_default else PENDING
        pending = fetch_pending(db, args.count, args.category, base=base)
    if not pending:
        console.print("[yellow]No pending reels to push.[/yellow]")
        return

    # --prepare: dump payloads for the browser snippet, mark nothing
    if args.prepare:
        rows = [p for r in pending if (p := payload(r, args.deity_default))]
        json.dump(rows, open(args.prepare, "w"), indent=0)
        console.print(f"[bold]{len(rows)} payloads -> {args.prepare}[/bold] "
                      "(paste into the browser console snippet; then --mark the succeeded list)")
        return

    if args.dry_run:
        for r in pending[:10]:
            console.print(f"  [dim]{json.dumps(payload(r, args.deity_default))}[/dim]")
        console.print(f"[dim]…and {max(0, len(pending)-10)} more[/dim]")
        return

    if not args.token:
        console.print("[red]No token. Set PCS_TOKEN or pass --token.[/red]")
        return

    console.print(f"\n[bold]Pushing {len(pending)} reels → content-source "
                  f"({args.workers} workers, {'rate '+str(args.rate)+'/s' if args.rate else 'no rate limit'})[/bold]\n")
    limiter = RateLimiter(args.rate)
    started_at = datetime.now(timezone.utc)
    ok = fail = 0
    lock = Lock()
    status, error = "ok", None
    try:
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            for fut in as_completed([pool.submit(push_one, r, args.token, db, lock, args.deity_default, limiter) for r in pending]):
                res = fut.result()
                if res["ok"]:
                    ok += 1
                    console.print(f"  [green]✓[/green] {res['id']}")
                else:
                    fail += 1
                    console.print(f"  [red]✗[/red] {res['id']} — {res['error']}")
    except Exception as e:  # noqa: BLE001
        status, error = "failed", str(e)[:500]
        raise
    finally:
        if status != "failed":
            status = "ok" if fail == 0 else ("partial" if ok else "failed")
        log_run(db, started_at=started_at, status=status, error=error, step="push_posts",
                totals={"processed": len(pending), "pushed": ok, "failed": fail})
    console.print(f"\n[bold green]{ok} pushed[/bold green], {fail} failed.")


if __name__ == "__main__":
    main()
