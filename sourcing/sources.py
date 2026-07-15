"""DB-backed source store — the seedable supply list.

A *source* says WHAT to fetch (a list of profiles, hashtags, or keywords on a
platform); the *actor* (in config.json) says HOW. Sources live in the `sources`
collection so the supply list grows via `python -m sourcing.seed`, never a code
or config edit.

Source document shape:
    {
      "_id":         "shiv-creators",          # == name, unique
      "name":        "shiv-creators",
      "platform":    "instagram" | "pinterest",
      "type":        "profile" | "hashtag" | "keyword",
      "actor":       "pinterest-profile",       # key in config.actors
      "queries":     ["ainandmaharaj", ...],    # usernames / hashtags / keywords
      "enabled":     true,
      "checkpoints": {"<author>": "<iso ts>"},  # daily-supply watermark (profile only)
      "last_run":    "<iso>" | null,
      "saved_total": 0,
      "added_at":    "<iso>"
    }

Profile-type sources use `checkpoints` (keyed by the post author) so a daily run
only pulls posts newer than the newest one already seen. Hashtag/keyword sources
leave it empty and rely on _id=shortcode dedup for novelty.
"""

from datetime import datetime, timezone

from pymongo import ASCENDING

VALID_PLATFORMS = ("instagram", "pinterest")
VALID_TYPES = ("profile", "hashtag", "keyword")

# platform+type -> default actor name (so --actor is optional when seeding).
DEFAULT_ACTORS = {
    ("instagram", "hashtag"): "instagram-hashtag",
    ("instagram", "profile"): "instagram-profile-reels",
    ("instagram", "keyword"): "instagram-keyword-search",
    ("pinterest", "keyword"): "pinterest-video-search",
    ("pinterest", "profile"): "pinterest-profile",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_indexes(db) -> None:
    db.sources.create_index([("platform", ASCENDING), ("enabled", ASCENDING)])


def default_actor(platform: str, stype: str) -> str | None:
    return DEFAULT_ACTORS.get((platform, stype))


def add_source(db, *, name, platform, stype, actor=None, queries, enabled=True,
               genre=None, category=None, max_save=None, filters=None):
    """Create a source. Raises ValueError on bad enums / empty queries, and
    pymongo.errors.DuplicateKeyError if `name` already exists.

    genre     — top-level theme (devotion, horoscope, shayari, good_morning,
                good_evening, good_night, quotes) stamped on every saved reel.
    category  — finer label within a genre (e.g. a god name for devotion),
                so the DB bifurcates by genre + category + platform.
    max_save  — cap on reels saved per run for this source (None = no cap).
    """
    if platform not in VALID_PLATFORMS:
        raise ValueError(f"platform must be one of {VALID_PLATFORMS}")
    if stype not in VALID_TYPES:
        raise ValueError(f"type must be one of {VALID_TYPES}")
    queries = [q.strip().lstrip("#") for q in queries if q and q.strip()]
    if not queries:
        raise ValueError("at least one query is required")
    actor = actor or default_actor(platform, stype)
    if not actor:
        raise ValueError(f"no default actor for {platform}/{stype}; pass --actor")
    doc = {
        "_id": name, "name": name, "platform": platform, "type": stype,
        "actor": actor, "queries": queries, "enabled": enabled,
        "genre": genre, "category": category, "max_save": max_save, "filters": filters or {},
        "checkpoints": {}, "last_run": None, "saved_total": 0, "added_at": _now(),
    }
    db.sources.insert_one(doc)
    return doc


def add_queries(db, name, queries):
    """Add hashtags/keywords to a source's list, deduped ($addToSet)."""
    queries = [q.strip().lstrip("#") for q in queries if q and q.strip()]
    res = db.sources.update_one({"_id": name}, {"$addToSet": {"queries": {"$each": queries}}})
    if res.matched_count == 0:
        raise KeyError(name)


def remove_queries(db, name, queries):
    """Remove hashtags/keywords from a source's list."""
    queries = [q.strip().lstrip("#") for q in queries if q and q.strip()]
    res = db.sources.update_one({"_id": name}, {"$pull": {"queries": {"$in": queries}}})
    if res.matched_count == 0:
        raise KeyError(name)


def set_enabled(db, name, enabled: bool):
    res = db.sources.update_one({"_id": name}, {"$set": {"enabled": enabled}})
    if res.matched_count == 0:
        raise KeyError(name)


def remove_source(db, name):
    return db.sources.delete_one({"_id": name}).deleted_count


def list_sources(db, *, platform=None, genre=None, only=None, enabled_only=False):
    q = {}
    if only:
        q["_id"] = only
    if platform:
        q["platform"] = platform
    if genre:
        q["genre"] = genre
    if enabled_only:
        q["enabled"] = True
    return list(db.sources.find(q).sort("_id", ASCENDING))


def record_run(db, name, *, saved: int, checkpoints: dict):
    """After a run: advance last_run, accumulate saved_total, persist checkpoints."""
    db.sources.update_one(
        {"_id": name},
        {"$set": {"last_run": _now(), "checkpoints": checkpoints},
         "$inc": {"saved_total": saved}},
    )


def import_from_config(db, cfg) -> tuple[int, int]:
    """One-time migration: copy config.json `sources` into the DB. Infers
    platform from the actor id. Returns (added, skipped_existing)."""
    added = skipped = 0
    for s in cfg.get("sources", []):
        actor_def = cfg["actors"].get(s["actor"], {})
        actor_id = actor_def.get("actor_id", "")
        platform = "pinterest" if "pinterest" in actor_id else "instagram"
        try:
            add_source(db, name=s["name"], platform=platform,
                       stype=s.get("type", "keyword"), actor=s["actor"],
                       queries=s.get("queries", []), enabled=s.get("enabled", True))
            added += 1
        except Exception:
            skipped += 1
    return added, skipped
