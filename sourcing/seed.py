#!/usr/bin/env python3
"""Seed and manage the supply list (sources) — profiles, hashtags, keywords —
for both Instagram and Pinterest. Sources live in MongoDB, so no config edit.

    # Add a profile source (daily-supply via checkpoint). Actor is inferred.
    python -m sourcing.seed add shiv-creators --platform pinterest --type profile \
        --queries ainandmaharaj harikishore1610 shahdilipkumar

    python -m sourcing.seed add bolly-tags --platform instagram --type hashtag \
        --queries bollywood shahrukhkhan

    python -m sourcing.seed add shiv-kw --platform pinterest --type keyword --queries "shiv video"

    python -m sourcing.seed list [--platform pinterest]
    python -m sourcing.seed queries shiv-creators --add maxhrkkn         # add more queries
    python -m sourcing.seed enable shiv-creators
    python -m sourcing.seed disable shiv-creators
    python -m sourcing.seed rm shiv-creators
    python -m sourcing.seed import          # one-time: pull config.json sources into the DB

Actor is auto-selected from platform+type (see sources.DEFAULT_ACTORS); override
with --actor. The chosen actor must exist in config.json -> actors.
"""

import argparse

from pymongo.errors import DuplicateKeyError
from rich.console import Console
from rich.table import Table
from rich import box

from sourcing import sources as src
from sourcing.config import load as load_config
from sourcing.db import get_db, ensure_indexes

console = Console()


def _db(cfg=None):
    cfg = cfg or load_config()
    db = get_db(cfg["mongo_uri"], cfg["db_name"])
    ensure_indexes(db)
    return db, cfg


def _print_sources(rows):
    if not rows:
        console.print("[yellow]No sources. Add one with: python -m sourcing.seed add ...[/yellow]")
        return
    t = Table("Name", "Platform", "Type", "Actor", "On", "#Q", "Saved", "Last run", box=box.SIMPLE)
    for s in rows:
        t.add_row(s["name"], s["platform"], s["type"], s["actor"],
                  "✓" if s.get("enabled", True) else "✗",
                  str(len(s.get("queries", []))), str(s.get("saved_total", 0)),
                  (s.get("last_run") or "never")[:16].replace("T", " "))
    console.print(t)


def cmd_add(args):
    db, cfg = _db()
    # Warn (don't block) if the resolved actor isn't configured yet.
    actor = args.actor or src.default_actor(args.platform, args.type)
    if actor and actor not in cfg.get("actors", {}):
        console.print(f"[yellow]Note: actor '{actor}' is not in config.json yet — "
                      f"add it before fetching this source.[/yellow]")
    try:
        s = src.add_source(db, name=args.name, platform=args.platform, stype=args.type,
                           actor=args.actor, queries=args.queries, enabled=not args.disabled,
                           genre=args.genre, category=args.category, max_save=args.max_save)
    except DuplicateKeyError:
        console.print(f"[red]Source '{args.name}' already exists (use 'queries {args.name} --add').[/red]")
        return
    except ValueError as e:
        console.print(f"[red]{e}[/red]")
        return
    console.print(f"[green]Added[/green] {s['name']} ({s['platform']}/{s['type']}, actor={s['actor']}) "
                  f"with {len(s['queries'])} queries.")


def cmd_list(args):
    db, _ = _db()
    _print_sources(src.list_sources(db, platform=args.platform, genre=args.genre))


def cmd_queries(args):
    db, _ = _db()
    try:
        if args.add:
            src.add_queries(db, args.name, args.add)
        if args.remove:
            src.remove_queries(db, args.name, args.remove)
    except KeyError:
        console.print(f"[red]No such source '{args.name}'.[/red]")
        return
    _print_sources(src.list_sources(db, only=args.name))


def cmd_toggle(args, enabled):
    db, _ = _db()
    try:
        src.set_enabled(db, args.name, enabled)
        console.print(f"[green]{'Enabled' if enabled else 'Disabled'}[/green] {args.name}")
    except KeyError:
        console.print(f"[red]No such source '{args.name}'.[/red]")


def cmd_rm(args):
    db, _ = _db()
    n = src.remove_source(db, args.name)
    console.print(f"[green]Removed {n} source(s).[/green]" if n else f"[yellow]No such source '{args.name}'.[/yellow]")


def cmd_import(args):
    db, cfg = _db()
    added, skipped = src.import_from_config(db, cfg)
    console.print(f"[green]Imported {added}[/green] config source(s); {skipped} already existed.")
    _print_sources(src.list_sources(db))


def main():
    ap = argparse.ArgumentParser(description="Seed/manage sources (profiles, hashtags, keywords)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("add", help="Add a source")
    a.add_argument("name")
    a.add_argument("--platform", required=True, choices=src.VALID_PLATFORMS)
    a.add_argument("--type", required=True, choices=src.VALID_TYPES)
    a.add_argument("--actor", help="Override the auto-selected actor (must exist in config)")
    a.add_argument("--queries", nargs="+", required=True, metavar="Q",
                   help="usernames / hashtags / keywords")
    a.add_argument("--genre", help="Top-level theme (devotion, horoscope, shayari, ...)")
    a.add_argument("--category", help="Finer label within genre (e.g. a god name)")
    a.add_argument("--max-save", type=int, dest="max_save",
                   help="Cap reels saved per run for this source")
    a.add_argument("--disabled", action="store_true", help="Add but leave disabled")
    a.set_defaults(func=cmd_add)

    l = sub.add_parser("list", help="List sources")
    l.add_argument("--platform", choices=src.VALID_PLATFORMS)
    l.add_argument("--genre")
    l.set_defaults(func=cmd_list)

    q = sub.add_parser("queries", help="Add/remove hashtags or keywords on a source")
    q.add_argument("name")
    q.add_argument("--add", nargs="+", metavar="Q", help="Hashtags/keywords to add (deduped)")
    q.add_argument("--remove", nargs="+", metavar="Q", help="Hashtags/keywords to remove")
    q.set_defaults(func=cmd_queries)

    en = sub.add_parser("enable", help="Enable a source")
    en.add_argument("name")
    en.set_defaults(func=lambda args: cmd_toggle(args, True))

    di = sub.add_parser("disable", help="Disable a source")
    di.add_argument("name")
    di.set_defaults(func=lambda args: cmd_toggle(args, False))

    rm = sub.add_parser("rm", help="Remove a source")
    rm.add_argument("name")
    rm.set_defaults(func=cmd_rm)

    im = sub.add_parser("import", help="Import config.json sources into the DB (one-time)")
    im.set_defaults(func=cmd_import)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
