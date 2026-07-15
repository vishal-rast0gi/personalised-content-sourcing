#!/usr/bin/env python3
"""ShareChat upload step — push Spaces videos to ShareChat's media-upload-service.

Picks reels that have a `cdn_url` (already on DO Spaces) but no `sc_url` yet,
streams the video from Spaces into the internal fileUpload endpoint, and writes
the returned ShareChat CDN URLs back onto the reel (status -> SC_UPLOADED).

    POST http://media-upload-service.sharechat.internal/media-upload-service/v1.0.0/fileUpload
    header  x-sharechat-caller: <registered caller>   (no auth token; caller must
            exist in the service's CALLER_FOLDER_MAP — 'partners-dashboard-service'
            is registered AND whitelisted for the 10MB video size cap)
    form    userfile=<file>, thumbNotRequired="false"
    -> {"fileUrl": ..., "thumbUrl": ..., "thumbByte": ...}

Requires the ShareChat VPN / internal network (host is *.sharechat.internal).

    python -m sourcing.sc_upload                     # all pending
    python -m sourcing.sc_upload --category Shiva --limit 10
    python -m sourcing.sc_upload --dry-run
"""

import argparse
import io
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from threading import Lock

import requests
from rich.console import Console

from sourcing.config import load as load_config
from sourcing.db import get_db, ensure_indexes, log_run

console = Console()

MAX_RETRIES = 3
DEFAULT_WORKERS = 8
DEFAULT_RATE = 8.0          # max fileUpload requests/sec across all workers
SIZE_CAP_MB = 10            # media-upload caller cap; skip larger to avoid guaranteed failures


class RateLimiter:
    """Thread-safe leaky-bucket: paces request starts to `rps` per second across
    all workers, so a big backfill can't burst the media-upload-service and get
    us throttled/blocked. rps<=0 disables it."""

    def __init__(self, rps: float):
        self.interval = 1.0 / rps if rps and rps > 0 else 0.0
        self._lock = Lock()
        self._next = 0.0

    def wait(self):
        if not self.interval:
            return
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next)
            self._next = start + self.interval
        delay = start - now
        if delay > 0:
            time.sleep(delay)
UPLOAD_URL = "http://media-upload-service.sharechat.internal/media-upload-service/v1.0.0/fileUpload"
# Our own service caller (owned); registered in media-upload-service CALLER_FOLDER_MAP
# ("creation" folder) and whitelisted for the 10MB mp4 size cap.
CALLER = "partners-dashboard-service"


def upload_to_sharechat(cdn_url: str, shortcode: str, caller: str = CALLER,
                        url: str = UPLOAD_URL, want_thumb: bool = True):
    """Stream Spaces -> fileUpload. Returns ({sc_url, sc_thumb_url}, err)."""
    try:
        resp = requests.get(cdn_url, stream=True, timeout=120)
        if resp.status_code != 200:
            return None, f"Spaces returned HTTP {resp.status_code}"
        buf = io.BytesIO(resp.content)
        if buf.getbuffer().nbytes == 0:
            return None, "Downloaded file is empty"

        r = requests.post(
            url,
            headers={"x-sharechat-caller": caller},
            files={"userfile": (f"{shortcode}.mp4", buf, "video/mp4")},
            data={"thumbNotRequired": "false" if want_thumb else "true"},
            timeout=300,
        )
        if r.status_code != 200:
            return None, f"fileUpload HTTP {r.status_code}: {r.text[:200]}"
        body = r.json()
        if not body.get("fileUrl"):
            return None, f"fileUpload error: {str(body)[:200]}"
        return {"sc_url": body["fileUrl"], "sc_thumb_url": body.get("thumbUrl")}, None
    except Exception as e:  # noqa: BLE001
        return None, str(e)[:300]


def process_one(reel, db, lock, caller, url, limiter) -> dict:
    limiter.wait()  # pace the upload rate across all workers
    result, err = upload_to_sharechat(reel["cdn_url"], reel["_id"], caller, url)
    with lock:
        if err:
            db.reels.update_one({"_id": reel["_id"]},
                                {"$set": {"sc_error_reason": err},
                                 "$inc": {"sc_retry_count": 1}})
            return {"id": reel["_id"], "ok": False, "error": err}
        db.reels.update_one({"_id": reel["_id"]},
                            {"$set": {"status": "SC_UPLOADED", **result,
                                      "sc_error_reason": None,
                                      "sc_uploaded_at": datetime.now(timezone.utc).isoformat()}})
    return {"id": reel["_id"], "ok": True, **result}


def main():
    ap = argparse.ArgumentParser(description="Push Spaces videos -> ShareChat media-upload-service")
    ap.add_argument("--category", help="Only this category (god)")
    ap.add_argument("--genre", help="Only this genre")
    ap.add_argument("--platform", help="Only this platform")
    ap.add_argument("--limit", type=int, help="Max reels this run")
    ap.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    ap.add_argument("--rate", type=float, default=DEFAULT_RATE,
                    help=f"max fileUpload requests/sec (default {DEFAULT_RATE}); 0 disables")
    ap.add_argument("--max-mb", type=float, default=SIZE_CAP_MB,
                    help=f"skip reels larger than this (default {SIZE_CAP_MB}, the caller cap)")
    ap.add_argument("--caller", default=CALLER, help="x-sharechat-caller value")
    ap.add_argument("--url", default=UPLOAD_URL, help="fileUpload endpoint")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cfg = load_config()
    db = get_db(cfg["mongo_uri"], cfg["db_name"])
    ensure_indexes(db)

    query = {"cdn_url": {"$exists": True, "$nin": [None, ""]},
             "sc_url": {"$in": [None, ""]},
             "sc_retry_count": {"$not": {"$gte": MAX_RETRIES}}}
    # Skip oversized reels — they'd fail the caller's size cap and waste a request.
    if args.max_mb:
        query["file_size_mb"] = {"$lte": args.max_mb}
    if args.category:
        query["category"] = args.category
    if args.genre:
        query["genre"] = args.genre
    if args.platform:
        query["platform"] = args.platform

    # Sort only when limiting (bounded top-K stays under Mongo's 32MB sort cap);
    # a full backfill doesn't need ordering and sorting 45k+ docs would blow it.
    cur = db.reels.find(query)
    if args.limit:
        cur = cur.sort("discovered_at", 1).limit(args.limit)
    pending = list(cur)

    if not pending:
        console.print("[yellow]No pending reels to upload to ShareChat.[/yellow]")
        return

    console.print(f"\n[bold]Uploading {len(pending)} video(s) → ShareChat "
                  f"(caller: {args.caller}, {args.workers} workers, "
                  f"{'rate '+str(args.rate)+'/s' if args.rate else 'no rate limit'})[/bold]\n")

    if args.dry_run:
        for r in pending[:20]:
            console.print(f"  [dim]{r.get('platform')}/{r.get('category')}/{r['_id']} ← {r['cdn_url'][:70]}[/dim]")
        console.print(f"[dim]…and {max(0, len(pending)-20)} more[/dim]")
        return

    limiter = RateLimiter(args.rate)
    started_at = datetime.now(timezone.utc)
    ok = fail = 0
    lock = Lock()
    status, error = "ok", None
    try:
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures = [pool.submit(process_one, r, db, lock, args.caller, args.url, limiter) for r in pending]
            for i, fut in enumerate(as_completed(futures), 1):
                res = fut.result()
                if res["ok"]:
                    ok += 1
                    console.print(f"  [green]✓[/green] {res['id']} → {res['sc_url']}")
                else:
                    fail += 1
                    console.print(f"  [red]✗[/red] {res['id']} — {res['error'][:70]}")
                if i % 500 == 0:
                    console.print(f"[dim]  …{i}/{len(pending)} ({ok} ok, {fail} fail)[/dim]")
    except Exception as e:  # noqa: BLE001
        status, error = "failed", str(e)[:500]
        raise
    finally:
        if status != "failed":
            status = "ok" if fail == 0 else ("partial" if ok else "failed")
        log_run(db, started_at=started_at, status=status, error=error, step="sc_upload",
                totals={"processed": len(pending), "uploaded": ok, "failed": fail})

    console.print(f"\n[bold green]{ok} uploaded[/bold green], {fail} failed.")


if __name__ == "__main__":
    main()
