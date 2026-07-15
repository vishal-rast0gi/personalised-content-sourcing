#!/usr/bin/env python3
"""Download step — push fetched videos to DigitalOcean Spaces, record the URL.

Picks reels that have a `video_url` but no `cdn_url` yet, streams the video
straight from the source CDN into the DO Spaces bucket (no local disk), and
writes the public Spaces URL back onto the reel as `cdn_url` (status -> DOWNLOADED).

Objects are keyed by platform/category/shortcode so the bucket mirrors the DB
bifurcation, e.g.  pinterest/Shiva/60798663714780982.mp4

    python -m sourcing.download                     # all pending, all sources
    python -m sourcing.download --category Shiva     # one god
    python -m sourcing.download --platform pinterest
    python -m sourcing.download --limit 100 --workers 16
    python -m sourcing.download --dry-run            # list what would upload

Requires config.json -> s3 (region_name, bucket, endpoint, spaces_key, spaces_secret).
"""

import argparse
import io
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from threading import Lock

import boto3
import requests
from rich.console import Console
from rich.table import Table
from rich import box

from sourcing.config import load as load_config
from sourcing.db import get_db, ensure_indexes, log_run

console = Console()

MAX_RETRIES = 3
DEFAULT_WORKERS = 12
_SAFE = re.compile(r"[^A-Za-z0-9_.-]")


def make_s3_client(s3):
    return boto3.session.Session().client(
        "s3",
        region_name=s3["region_name"],
        endpoint_url=f"https://{s3['region_name']}.{s3['endpoint']}",
        aws_access_key_id=s3["spaces_key"],
        aws_secret_access_key=s3["spaces_secret"],
    )


def _slug(v: str) -> str:
    return _SAFE.sub("_", str(v or "")).strip("_") or "unknown"


def object_key(reel: dict) -> str:
    """<platform>/<genre>/[<category>/]<shortcode>.mp4 — mirrors the DB bifurcation."""
    platform = _slug(reel.get("platform", "unknown"))
    genre = _slug(reel.get("genre") or "ungrouped")
    sc = _slug(reel["_id"])
    cat = reel.get("category")
    return f"{platform}/{genre}/{_slug(cat)}/{sc}.mp4" if cat else f"{platform}/{genre}/{sc}.mp4"


def stream_to_spaces(video_url: str, key: str, s3: dict):
    """Stream source CDN -> Spaces with no disk write. Returns (cdn_url, mb, err)."""
    try:
        resp = requests.get(video_url, stream=True, timeout=120,
                            headers={"User-Agent": "Mozilla/5.0"})
        if resp.status_code != 200:
            return None, 0, f"CDN returned HTTP {resp.status_code}"
        buf = io.BytesIO()
        for chunk in resp.iter_content(chunk_size=8 * 1024 * 1024):
            buf.write(chunk)
        size = buf.tell()
        if size == 0:
            return None, 0, "Downloaded file is empty"
        buf.seek(0)
        make_s3_client(s3).upload_fileobj(
            buf, s3["bucket"], key,
            ExtraArgs={"ACL": "public-read", "ContentType": "video/mp4"})
        cdn_url = f"https://{s3['bucket']}.{s3['region_name']}.{s3['endpoint']}/{key}"
        return cdn_url, round(size / 1024 / 1024, 2), None
    except Exception as e:  # noqa: BLE001
        return None, 0, str(e)[:300]


def process_one(reel, s3, db, lock) -> dict:
    video_url = reel.get("video_url") or ""
    if not video_url:
        with lock:
            db.reels.update_one({"_id": reel["_id"]}, {"$set": {"error_reason": "missing video_url"}})
        return {"id": reel["_id"], "ok": False, "error": "missing video_url"}

    with lock:
        db.reels.update_one({"_id": reel["_id"]}, {"$set": {"status": "DOWNLOADING"}})

    key = object_key(reel)
    cdn_url, mb, err = stream_to_spaces(video_url, key, s3)

    with lock:
        if err:
            db.reels.update_one({"_id": reel["_id"]},
                                {"$set": {"status": "NEW", "error_reason": err},
                                 "$inc": {"retry_count": 1}})
            return {"id": reel["_id"], "ok": False, "error": err}
        db.reels.update_one({"_id": reel["_id"]},
                            {"$set": {"status": "DOWNLOADED", "cdn_url": cdn_url,
                                      "file_size_mb": mb, "error_reason": None,
                                      "downloaded_at": datetime.now(timezone.utc).isoformat()}})
    return {"id": reel["_id"], "ok": True, "cdn_url": cdn_url, "mb": mb}


def main():
    ap = argparse.ArgumentParser(description="Stream fetched videos -> DO Spaces")
    ap.add_argument("--category", help="Only this category (god)")
    ap.add_argument("--platform", help="Only this platform")
    ap.add_argument("--limit", type=int, help="Max reels this run")
    ap.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cfg = load_config()
    s3 = cfg.get("s3") or {}
    missing = [k for k in ("region_name", "bucket", "endpoint", "spaces_key", "spaces_secret") if not s3.get(k)]
    if missing:
        console.print(f"[red]config.s3 missing keys: {missing}[/red]")
        return

    db = get_db(cfg["mongo_uri"], cfg["db_name"])
    ensure_indexes(db)

    # $not/$gte matches docs where retry_count is < MAX_RETRIES OR absent (fresh reels
    # have no retry_count field yet — a plain $lt would exclude them).
    query = {"status": "NEW", "retry_count": {"$not": {"$gte": MAX_RETRIES}},
             "video_url": {"$exists": True, "$nin": [None, ""]},
             "cdn_url": {"$in": [None, ""]}}
    if args.category:
        query["category"] = args.category
    if args.platform:
        query["platform"] = args.platform

    cur = db.reels.find(query).sort("discovered_at", 1)
    if args.limit:
        cur = cur.limit(args.limit)
    pending = list(cur)

    if not pending:
        console.print("[yellow]No pending reels to download.[/yellow]")
        return

    console.print(f"\n[bold]Downloading {len(pending)} video(s) → Spaces bucket "
                  f"'{s3['bucket']}' ({args.workers} workers)[/bold]\n")

    if args.dry_run:
        for r in pending[:20]:
            console.print(f"  [dim]{r.get('platform')}/{r.get('category')}/{r['_id']} ← {(r.get('video_url') or '')[:60]}[/dim]")
        console.print(f"[dim]…and {max(0, len(pending)-20)} more[/dim]")
        return

    started_at = datetime.now(timezone.utc)
    ok = fail = 0
    per_cat: dict[str, dict] = {}
    lock = Lock()
    status, error = "ok", None
    try:
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures = {pool.submit(process_one, r, s3, db, lock): r for r in pending}
            for fut in as_completed(futures):
                r = futures[fut]
                grp = r.get("genre") or "ungrouped"
                bucket = per_cat.setdefault(grp, {"ok": 0, "fail": 0})
                res = fut.result()
                if res["ok"]:
                    ok += 1; bucket["ok"] += 1
                    console.print(f"  [green]✓[/green] {res['id']} ({res['mb']} MB)")
                else:
                    fail += 1; bucket["fail"] += 1
                    console.print(f"  [red]✗[/red] {res['id']} — {res['error'][:70]}")
    except Exception as e:  # noqa: BLE001
        status, error = "failed", str(e)[:500]
        raise
    finally:
        if status != "failed":
            status = "ok" if fail == 0 else ("partial" if ok else "failed")
        log_run(db, started_at=started_at, status=status, error=error, step="download",
                totals={"processed": len(pending), "uploaded": ok, "failed": fail}, per_category=per_cat)

    t = Table(title="Download Summary", box=box.ROUNDED)
    t.add_column("Genre"); t.add_column("Uploaded", justify="right"); t.add_column("Failed", justify="right")
    for cat, b in sorted(per_cat.items()):
        t.add_row(cat, str(b["ok"]), str(b["fail"]))
    console.print(t)
    console.print(f"\n[bold green]{ok} uploaded[/bold green], {fail} failed.")


if __name__ == "__main__":
    main()
