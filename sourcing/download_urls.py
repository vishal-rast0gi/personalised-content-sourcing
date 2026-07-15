#!/usr/bin/env python3
"""Bulk download step — ingest a flat list of video URLs and push them to Spaces.

Companion to `sourcing.download`. That module streams reels already in Mongo
(via `requests`) — but it can't handle Pinterest idea-pin videos, which are
served as HLS `.m3u8` manifests, not single files. This module downloads with
**yt-dlp** (which assembles HLS + remuxes to mp4 via ffmpeg), then uploads the
finished mp4 to the same Spaces bucket with the same key convention, and upserts
a reel doc so the video flows through the rest of the pipeline (dashboard,
sc_upload) exactly like a fetched one.

Input is one or more .txt files of URLs, one per line (the format the Tampermonkey
"Pinterest Video URL Collector" exports). Handles thousands of URLs: dedups,
skips anything already DOWNLOADED (resumable), runs N in parallel, and writes
failures to <input>.failed.txt so a retry is just re-running on that file.

    python -m sourcing.download_urls urls.txt --category Ganesha
    python -m sourcing.download_urls collected/*.txt --genre gods --workers 12
    python -m sourcing.download_urls urls.txt --local ./videos   # to disk, no Spaces/DB
    python -m sourcing.download_urls urls.txt --dry-run

Requires: yt-dlp + ffmpeg on PATH; config.json -> s3 (unless --local).
"""

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from threading import Lock

from rich.console import Console
from rich.table import Table
from rich import box

from sourcing.config import load as load_config
from sourcing.db import get_db, ensure_indexes, log_run
from sourcing.download import make_s3_client, object_key, _slug

console = Console()

DEFAULT_WORKERS = 8
YT_RETRIES = 3
MAX_DURATION_SECS = 40          # reject anything longer; not added to the collection
REJECTED = "__too_long__"       # sentinel: yt-dlp skipped it for exceeding max duration
# Pinterest CDN paths end in <32-hex-hash>.<ext>; that hash is a stable, unique
# id for the video, so we use it as the reel _id (free dedup, matching db.py).
_HASH = re.compile(r"([0-9a-f]{16,})\.[a-z0-9]+$", re.I)


def shortcode(url: str) -> str:
    """Stable id for a URL: the CDN filename hash, else a sha1 of the URL."""
    m = _HASH.search(url.split("?")[0])
    return m.group(1) if m else hashlib.sha1(url.encode()).hexdigest()[:24]


def read_urls(paths: list[str]) -> list[str]:
    """Merge all input files, drop blanks/dupes, preserve first-seen order."""
    seen, out = set(), []
    for p in paths:
        with open(p) as f:
            for line in f:
                u = line.strip()
                if u and not u.startswith("#") and u not in seen:
                    seen.add(u)
                    out.append(u)
    return out


def yt_dlp_download(url: str, dst_dir: str, sc: str,
                    max_duration: int) -> tuple[str | None, float | None, str | None]:
    """Download (and remux HLS->mp4) into dst_dir/<sc>.mp4. Returns (path, duration_secs, err).

    `--match-filter duration<=N` makes yt-dlp reject over-length videos during
    metadata extraction — BEFORE pulling any segments — so long clips cost no
    bandwidth. On rejection err == REJECTED and no file is written.
    `--print after_move:` emits the duration yt-dlp already extracted, in the same
    run as the download (no separate probe/simulate pass)."""
    out_tmpl = os.path.join(dst_dir, f"{sc}.%(ext)s")
    cmd = ["yt-dlp", "-q", "--no-warnings", "--no-playlist", "-R", str(YT_RETRIES),
           "--match-filter", f"duration <= {max_duration}",
           "--remux-video", "mp4", "--print", "after_move:DUR=%(duration)s",
           "-o", out_tmpl, url]
    proc = subprocess.run(cmd, capture_output=True, text=True)

    duration = None
    for line in proc.stdout.splitlines():
        if line.startswith("DUR="):
            raw = line[4:].strip()
            try:
                duration = round(float(raw), 1)
            except ValueError:  # yt-dlp prints "NA" when unknown
                duration = None

    final = os.path.join(dst_dir, f"{sc}.mp4")
    if proc.returncode == 0 and os.path.exists(final) and os.path.getsize(final) > 0:
        return final, duration, None
    # yt-dlp may have produced a non-mp4 container if remux was skipped — take it.
    for f in os.listdir(dst_dir):
        if f.startswith(sc + ".") and os.path.getsize(os.path.join(dst_dir, f)) > 0:
            return os.path.join(dst_dir, f), duration, None
    # rc 0 but no file => match-filter skipped it (over max duration), not an error.
    if proc.returncode == 0:
        return None, duration, REJECTED
    return None, None, (proc.stderr.strip() or "yt-dlp produced no file")[:300]


def process_one(url, args, s3, db, lock) -> dict:
    sc = shortcode(url)
    reel = {"_id": sc, "platform": "pinterest",
            "genre": args.genre, "category": args.category}

    with tempfile.TemporaryDirectory() as tmp:
        path, duration, err = yt_dlp_download(url, tmp, sc, args.max_duration)

        # Over-length: yt-dlp skipped it before download. Reject — add nothing.
        # (duration is None here: the filter fires before the after_move print.)
        if err == REJECTED:
            return {"id": sc, "genre": args.genre, "ok": False, "rejected": True,
                    "duration": duration,
                    "error": f"exceeds {args.max_duration}s limit"}

        if err:
            if db is not None:
                with lock:
                    db.reels.update_one(
                        {"_id": sc},
                        {"$set": {"video_url": url, "platform": "pinterest",
                                  "genre": args.genre, "category": args.category,
                                  "status": "NEW", "error_reason": err},
                         "$inc": {"retry_count": 1},
                         "$setOnInsert": {"discovered_at": datetime.now(timezone.utc).isoformat()}},
                        upsert=True)
            return {"id": sc, "genre": args.genre, "ok": False, "error": err}

        mb = round(os.path.getsize(path) / 1024 / 1024, 2)

        if args.local:
            shutil.move(path, os.path.join(args.local, os.path.basename(path)))
            return {"id": sc, "genre": args.genre, "ok": True, "mb": mb,
                    "duration": duration, "cdn_url": None}

        key = object_key(reel)
        try:
            make_s3_client(s3).upload_file(
                path, s3["bucket"], key,
                ExtraArgs={"ACL": "public-read", "ContentType": "video/mp4"})
        except Exception as e:  # noqa: BLE001
            return {"id": sc, "genre": args.genre, "ok": False, "error": str(e)[:300]}
        cdn_url = f"https://{s3['bucket']}.{s3['region_name']}.{s3['endpoint']}/{key}"

    with lock:
        db.reels.update_one(
            {"_id": sc},
            {"$set": {"video_url": url, "platform": "pinterest",
                      "genre": args.genre, "category": args.category,
                      "status": "DOWNLOADED", "cdn_url": cdn_url, "file_size_mb": mb,
                      "duration_secs": duration, "error_reason": None,
                      "downloaded_at": datetime.now(timezone.utc).isoformat()},
             "$setOnInsert": {"discovered_at": datetime.now(timezone.utc).isoformat()}},
            upsert=True)
    return {"id": sc, "genre": args.genre, "ok": True, "mb": mb,
            "duration": duration, "cdn_url": cdn_url}


def main():
    ap = argparse.ArgumentParser(description="Bulk-download a URL list via yt-dlp -> Spaces")
    ap.add_argument("inputs", nargs="+", help="one or more .txt files of video URLs")
    ap.add_argument("--category", help="god/category to tag these with (e.g. Ganesha)")
    ap.add_argument("--genre", default="ungrouped", help="genre bucket (default: ungrouped)")
    ap.add_argument("--local", metavar="DIR", help="save to this dir instead of Spaces (no DB)")
    ap.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    ap.add_argument("--limit", type=int, help="cap URLs this run")
    ap.add_argument("--max-duration", type=int, default=MAX_DURATION_SECS,
                    help=f"reject videos longer than this many seconds (default: {MAX_DURATION_SECS})")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    urls = read_urls(args.inputs)
    if args.limit:
        urls = urls[:args.limit]
    if not urls:
        console.print("[yellow]No URLs found in input.[/yellow]")
        return
    console.print(f"[bold]{len(urls)} unique URL(s) from {len(args.inputs)} file(s)[/bold]")

    s3 = db = None
    lock = Lock()
    if args.local:
        os.makedirs(args.local, exist_ok=True)
    else:
        cfg = load_config()
        s3 = cfg.get("s3") or {}
        missing = [k for k in ("region_name", "bucket", "endpoint", "spaces_key", "spaces_secret") if not s3.get(k)]
        if missing:
            console.print(f"[red]config.s3 missing keys: {missing}[/red]")
            return
        db = get_db(cfg["mongo_uri"], cfg["db_name"])
        ensure_indexes(db)
        # Resume: skip URLs whose reel is already DOWNLOADED.
        done = {d["_id"] for d in db.reels.find(
            {"_id": {"$in": [shortcode(u) for u in urls]}, "status": "DOWNLOADED"}, {"_id": 1})}
        before = len(urls)
        urls = [u for u in urls if shortcode(u) not in done]
        if before != len(urls):
            console.print(f"[dim]skipping {before - len(urls)} already downloaded[/dim]")

    if args.dry_run:
        for u in urls[:20]:
            console.print(f"  [dim]{shortcode(u)} ← {u[:70]}[/dim]")
        console.print(f"[dim]…and {max(0, len(urls)-20)} more[/dim]")
        return

    console.print(f"[bold]Downloading {len(urls)} video(s) "
                  f"({'local:'+args.local if args.local else 'Spaces:'+s3['bucket']}, "
                  f"{args.workers} workers)[/bold]\n")

    started_at = datetime.now(timezone.utc)
    ok = fail = rejected = 0
    per_cat: dict[str, dict] = {}
    failed_urls: list[str] = []
    status, error = "ok", None
    try:
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures = {pool.submit(process_one, u, args, s3, db, lock): u for u in urls}
            for i, fut in enumerate(as_completed(futures), 1):
                u = futures[fut]
                res = fut.result()
                bucket = per_cat.setdefault(res["genre"] or "ungrouped", {"ok": 0, "fail": 0, "rejected": 0})
                if res["ok"]:
                    ok += 1; bucket["ok"] += 1
                    console.print(f"  [green]✓[/green] {res['id']} ({res['mb']} MB, {res.get('duration')}s)")
                elif res.get("rejected"):
                    # Over max duration — deliberately not added, not a failure to retry.
                    rejected += 1; bucket["rejected"] += 1
                    console.print(f"  [yellow]⊘[/yellow] {res['id']} — {res['error']}")
                else:
                    fail += 1; bucket["fail"] += 1; failed_urls.append(u)
                    console.print(f"  [red]✗[/red] {res['id']} — {res['error'][:70]}")
                if i % 100 == 0:
                    console.print(f"[dim]  …{i}/{len(urls)} ({ok} ok, {rejected} too-long, {fail} fail)[/dim]")
    except Exception as e:  # noqa: BLE001
        status, error = "failed", str(e)[:500]
        raise
    finally:
        if status != "failed":
            status = "ok" if fail == 0 else ("partial" if ok else "failed")
        if failed_urls:
            fpath = args.inputs[0] + ".failed.txt"
            with open(fpath, "w") as f:
                f.write("\n".join(failed_urls) + "\n")
            console.print(f"[yellow]{len(failed_urls)} failed → {fpath} (re-run on this file to retry)[/yellow]")
        if db is not None:
            log_run(db, started_at=started_at, status=status, error=error, step="download_urls",
                    totals={"processed": len(urls), "uploaded": ok, "rejected_too_long": rejected,
                            "failed": fail}, per_category=per_cat)

    t = Table(title="Bulk Download Summary", box=box.ROUNDED)
    t.add_column("Genre"); t.add_column("OK", justify="right")
    t.add_column("Too long", justify="right"); t.add_column("Failed", justify="right")
    for cat, b in sorted(per_cat.items()):
        t.add_row(cat, str(b["ok"]), str(b.get("rejected", 0)), str(b["fail"]))
    console.print(t)
    console.print(f"\n[bold green]{ok} downloaded[/bold green], "
                  f"{rejected} rejected (> {args.max_duration}s), {fail} failed.")


if __name__ == "__main__":
    main()
