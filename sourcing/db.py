"""MongoDB access for the new (separate) sourcing database.

Dedup is free: each reel's `_id` IS its Instagram shortcode, so re-saving the
same reel raises DuplicateKeyError on insert — no separate unique index needed.
(This is the storage-efficient pattern the parent project arrived at the hard
way; we start with it here.)
"""

from datetime import datetime, timezone

import certifi
from pymongo import MongoClient, ASCENDING, DESCENDING

_client = None


def get_client(mongo_uri: str) -> MongoClient:
    global _client
    if _client is None:
        # Fail fast (6s) rather than the 30s default, so the dashboard surfaces a
        # "DB unreachable" banner quickly instead of hanging a request.
        _client = MongoClient(mongo_uri, tlsCAFile=certifi.where(),
                              serverSelectionTimeoutMS=6000, connectTimeoutMS=6000)
    return _client


def get_db(mongo_uri: str, db_name: str):
    return get_client(mongo_uri)[db_name]


def ensure_indexes(db) -> None:
    # No shortcode index: _id == shortcode already gives unique + dedup for free.
    db.reels.create_index([("source_type", ASCENDING), ("source_value", ASCENDING)])
    db.reels.create_index([("status", ASCENDING), ("discovered_at", ASCENDING)])
    db.reels.create_index([("author", ASCENDING)])
    db.reels.create_index([("platform", ASCENDING), ("source_name", ASCENDING)])
    db.reels.create_index([("genre", ASCENDING), ("platform", ASCENDING)])
    db.reels.create_index([("genre", ASCENDING), ("author", ASCENDING)])   # profile shortlisting
    db.runs.create_index([("started_at", ASCENDING)])
    # Seedable source list (profiles / hashtags / keywords) for the daily supply.
    db.sources.create_index([("platform", ASCENDING), ("enabled", ASCENDING)])
    # Genre-wise prolific-creator dataset (built by shortlist.py).
    db.profiles.create_index([("genre", ASCENDING), ("platform", ASCENDING), ("post_count", DESCENDING)])


def log_run(db, *, started_at: datetime, status: str, error: str | None = None, **kwargs) -> None:
    """One small doc per fetch run, so 'did it run / what did it pull' is answerable.
    Always-fire: call from a finally block so crashed runs record status='failed'."""
    finished_at = datetime.now(timezone.utc)
    db.runs.insert_one({
        "started_at":    started_at.isoformat(),
        "finished_at":   finished_at.isoformat(),
        "date":          started_at.strftime("%Y-%m-%d"),
        "duration_secs": round((finished_at - started_at).total_seconds(), 1),
        "status":        status,
        "error":         error,
        **kwargs,
    })
