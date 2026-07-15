#!/usr/bin/env python3
"""Fetch reels from DB-seeded sources via configurable Apify actors -> MongoDB.

Sources (what to fetch) live in the `sources` collection — seed them with
`python -m sourcing.seed`. Actors (how to fetch) live in config.json.

    python -m sourcing.fetch                       # every enabled source
    python -m sourcing.fetch --source shiv-creators
    python -m sourcing.fetch --platform pinterest  # only pinterest sources
    python -m sourcing.fetch --dry-run             # fetch + normalize, save nothing
    python -m sourcing.fetch --source X --debug    # dump raw actor fields
    python -m sourcing.fetch --source X --limit 20 # cap items per query (testing)

Daily supply: profile-type sources keep a per-author timestamp checkpoint, so a
daily run only saves posts newer than the newest already seen. Hashtag/keyword
sources rely on _id=shortcode dedup for novelty.
"""

import argparse
from datetime import datetime, timezone

from apify_client import ApifyClient
from pymongo.errors import DuplicateKeyError
from rich.console import Console
from rich.table import Table
from rich import box

from sourcing import actors
from sourcing import sources as src
from sourcing.config import load as load_config
from sourcing.db import get_db, ensure_indexes, log_run

console = Console()

# Default filters per source (a source/actor may override). require_fields keeps
# results to actual videos (non-video posts carry no video_url).
DEFAULT_FILTERS = {"min_views": 0, "require_fields": ["video_url"]}

OUTCOMES = ("saved", "duplicate", "no_shortcode", "filtered", "checkpoint_skipped", "error")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _save_reel(db, reel, *, source, source_value, store_raw, raw) -> str:
    shortcode = reel.get("shortcode")
    if not shortcode:
        return "no_shortcode"
    doc = {
        "_id":           shortcode,
        **reel,
        "platform":      source["platform"],
        "genre":         source.get("genre"),       # top-level theme
        "category":      source.get("category"),   # finer label (e.g. god) within genre
        "source_name":   source["name"],
        "source_type":   source["type"],
        "source_value":  source_value,
        "actor":         source["actor"],
        "status":        "NEW",
        "discovered_at": _now_iso(),
    }
    if store_raw:
        doc["raw"] = raw
    try:
        db.reels.insert_one(doc)
        return "saved"
    except DuplicateKeyError:
        return "duplicate"


def _process_items(db, items, *, source, field_map, filters, source_value,
                   is_profile, checkpoints, new_cp, dry_run, limit, store_raw, sample,
                   save_budget=None, source_value_field=None):
    """Normalize + checkpoint-filter + content-filter + save a batch of items.
    Mutates `new_cp` with advanced per-author watermarks. Returns an outcome tally."""
    tally = {o: 0 for o in OUTCOMES}
    if limit:
        items = items[:limit]

    for raw in items:
        reel = actors.normalize_item(raw, field_map)
        if not reel.get("shortcode"):
            tally["no_shortcode"] += 1
            continue

        author = reel.get("author") or ""
        ts = reel.get("post_timestamp")
        # Attribution precedence: a per-item field (e.g. apidojo's inputSource =
        # the keyword) > the single query > the reel's own author (batch fallback).
        item_sv = actors.resolve_path(raw, source_value_field) if source_value_field else None
        sv = item_sv or (source_value if source_value is not None else author)

        if is_profile:
            cp = checkpoints.get(author)
            if cp and not actors.is_after(ts, cp):
                tally["checkpoint_skipped"] += 1
                continue
            # Advance the watermark to the newest post SEEN (independent of whether
            # it survives content filters), so next run starts strictly after it.
            if ts and actors.is_after(ts, new_cp.get(author)):
                new_cp[author] = ts

        ok, _reason = actors.passes_filters(reel, filters)
        if not ok:
            tally["filtered"] += 1
            continue

        # Per-source save cap (e.g. 50 videos/god): stop once we've saved enough.
        if save_budget is not None and tally["saved"] >= save_budget:
            break

        if dry_run:
            tally["saved"] += 1
            if len(sample) < 3:
                sample.append({**reel, "source_value": sv})
            continue

        tally[_save_reel(db, reel, source=source, source_value=sv,
                         store_raw=store_raw, raw=raw)] += 1

    return tally


def _run_source(db, client, source, actor_def, *, dry_run, limit, debug, store_raw):
    """Fetch one source end to end. Returns (tally, items_fetched, new_checkpoints)."""
    template = actor_def["input"]
    field_map = actors.merge_field_map(actor_def)
    filters = {**DEFAULT_FILTERS, **(actor_def.get("filters") or {}), **(source.get("filters") or {})}
    actor_id = actor_def["actor_id"]
    queries = source["queries"]
    is_profile = source["type"] == "profile"
    checkpoints = source.get("checkpoints") or {}
    new_cp = dict(checkpoints)
    max_save = source.get("max_save")

    tally = {o: 0 for o in OUTCOMES}
    items_fetched = 0
    sample: list = []

    def _merge(t):
        for k, v in t.items():
            tally[k] += v

    def _remaining_budget():
        return None if max_save is None else max(0, max_save - tally["saved"])

    svf = actor_def.get("source_value_field")

    def _process(items, source_value):
        return _process_items(db, items, source=source, field_map=field_map, filters=filters,
                              source_value=source_value, is_profile=is_profile,
                              checkpoints=checkpoints, new_cp=new_cp, dry_run=dry_run,
                              limit=limit, store_raw=store_raw, sample=sample,
                              save_budget=_remaining_budget(), source_value_field=svf)

    if actors.template_is_batch(template):
        # One run for the whole list. With a single query every item provably came
        # from it; otherwise attribute per-item by author (source_value=None).
        batch_sv = queries[0] if len(queries) == 1 else None
        run_input = actors.build_run_input(template, queries=queries)
        console.print(f"  [cyan]{source['name']}[/cyan] — batch run over {len(queries)} queries")
        try:
            items = actors.run_actor(client, actor_id, run_input)
        except Exception as e:  # noqa: BLE001
            console.print(f"    [red]Apify error: {e}[/red]")
            tally["error"] += 1
            return tally, items_fetched, new_cp
        if debug:
            return _debug_dump(items), len(items), new_cp
        items_fetched += len(items)
        _merge(_process(items, batch_sv))
    else:
        for q in queries:
            if _remaining_budget() == 0:  # cap reached — skip remaining queries (saves Apify cost)
                break
            run_input = actors.build_run_input(template, query=q)
            console.print(f"  [cyan]{source['name']}[/cyan] — {source['type']} '{q}'")
            try:
                items = actors.run_actor(client, actor_id, run_input)
            except Exception as e:  # noqa: BLE001
                console.print(f"    [red]Apify error for '{q}': {e}[/red]")
                tally["error"] += 1
                continue
            if debug:
                return _debug_dump(items), len(items), new_cp
            items_fetched += len(items)
            t = _process(items, q)
            _merge(t)
            console.print(
                f"    [dim]{len(items)} fetched -> [green]{t['saved']} {'would save' if dry_run else 'saved'}[/green],"
                f" {t['duplicate']} dup, {t['checkpoint_skipped']} old, {t['filtered']} filtered[/dim]"
            )

    if dry_run and sample:
        _print_sample(sample)
    return tally, items_fetched, new_cp


def _debug_dump(items):
    if not items:
        console.print("    [yellow]No items returned.[/yellow]")
        return {o: 0 for o in OUTCOMES}
    console.print("\n[bold]Raw fields from first actor result:[/bold]")
    for k, v in items[0].items():
        console.print(f"  [cyan]{k}[/cyan]: {repr(v)[:120]}")
    return {o: 0 for o in OUTCOMES}


def _print_sample(sample):
    console.print("\n  [bold]Sample normalized reels (dry run):[/bold]")
    for r in sample:
        console.print(
            f"    [green]{r.get('shortcode')}[/green] | @{r.get('author')} | "
            f"views={r.get('views')} | {(r.get('video_url') or '')[:60]}"
        )


def _list(db, cfg):
    at = Table("Actor", "Apify actor_id", "Mode", box=box.SIMPLE)
    for name, a in cfg.get("actors", {}).items():
        at.add_row(name, a["actor_id"], "batch" if actors.template_is_batch(a["input"]) else "per-query")
    console.print("[bold]Actors (config.json)[/bold]")
    console.print(at)

    rows = src.list_sources(db)
    console.print("[bold]Sources (DB)[/bold]")
    if not rows:
        console.print("[yellow]No sources seeded. Use: python -m sourcing.seed add ...[/yellow]")
        return
    st = Table("Name", "Platform", "Type", "Actor", "On", "#Q", "Saved", box=box.SIMPLE)
    for s in rows:
        st.add_row(s["name"], s["platform"], s["type"], s["actor"],
                   "✓" if s.get("enabled", True) else "✗",
                   str(len(s.get("queries", []))), str(s.get("saved_total", 0)))
    console.print(st)


def main():
    ap = argparse.ArgumentParser(description="Fetch reels from seeded sources via Apify -> MongoDB")
    ap.add_argument("--source", help="Run only this source (by name)")
    ap.add_argument("--platform", choices=src.VALID_PLATFORMS, help="Only sources on this platform")
    ap.add_argument("--genre", help="Only sources in this genre")
    ap.add_argument("--list", action="store_true", help="List actors and seeded sources")
    ap.add_argument("--dry-run", action="store_true", help="Fetch + normalize but save nothing")
    ap.add_argument("--debug", action="store_true", help="Print raw actor fields for the first item")
    ap.add_argument("--limit", type=int, metavar="N", help="Cap items processed per query (testing)")
    ap.add_argument("--store-raw", action="store_true", help="Also store the raw actor item under reel.raw")
    args = ap.parse_args()

    cfg = load_config()
    db = get_db(cfg["mongo_uri"], cfg["db_name"])
    ensure_indexes(db)

    if args.list:
        _list(db, cfg)
        return

    sources = src.list_sources(db, platform=args.platform, genre=args.genre, only=args.source,
                               enabled_only=not args.source)
    if not sources:
        console.print("[yellow]No sources to run. Seed with: python -m sourcing.seed add ... "
                      "(or import config: python -m sourcing.seed import)[/yellow]")
        return

    client = ApifyClient(cfg["apify_token"])
    mode = "DRY RUN — " if args.dry_run else ""
    console.print(f"\n[bold]{mode}Fetching {len(sources)} source(s)[/bold]\n")

    started_at = datetime.now(timezone.utc)
    totals = {o: 0 for o in OUTCOMES}
    per_source: dict[str, dict] = {}
    items_fetched_total = 0
    status, error = "ok", None

    try:
        for s in sources:
            actor_def = cfg.get("actors", {}).get(s["actor"])
            if not actor_def:
                console.print(f"  [red]{s['name']}: actor '{s['actor']}' not in config — skipping[/red]")
                totals["error"] += 1
                continue
            tally, fetched, new_cp = _run_source(
                db, client, s, actor_def,
                dry_run=args.dry_run, limit=args.limit, debug=args.debug, store_raw=args.store_raw,
            )
            if args.debug:
                return
            per_source[s["name"]] = {**tally, "items_fetched": fetched}
            items_fetched_total += fetched
            for k, v in tally.items():
                totals[k] += v
            if not args.dry_run:
                src.record_run(db, s["name"], saved=tally["saved"], checkpoints=new_cp)
    except Exception as e:  # noqa: BLE001
        status, error = "failed", str(e)[:500]
        console.print(f"\n[bold red]Run crashed: {e}[/bold red]")
        raise
    finally:
        if not args.dry_run:
            if status != "failed" and totals["error"]:
                status = "partial" if totals["saved"] else "failed"
            log_run(db, started_at=started_at, status=status, error=error,
                    items_fetched=items_fetched_total, totals=totals, per_source=per_source)

    t = Table(title="Fetch Summary", box=box.ROUNDED)
    t.add_column("Source")
    for col in ("Fetched", "Saved", "Dup", "Old", "Filtered", "Err"):
        t.add_column(col, justify="right")
    for name, p in per_source.items():
        t.add_row(name, str(p["items_fetched"]), str(p["saved"]), str(p["duplicate"]),
                  str(p["checkpoint_skipped"]), str(p["filtered"]), str(p["error"]))
    console.print(t)
    verb = "would save" if args.dry_run else "saved"
    console.print(f"\n[bold green]{totals['saved']} reels {verb}.[/bold green]")


if __name__ == "__main__":
    main()
