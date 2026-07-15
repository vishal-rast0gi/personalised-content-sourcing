"""Content Sourcing dashboard — a read-only gallery of fetched videos.

Browse everything fetched, filtered by god (category) and platform, with live
counts and inline video playback (from the DO Spaces `cdn_url`, falling back to
the source `video_url`). Read-only — it never mutates reels.

Run:
    uvicorn dashboard.app:app --host 0.0.0.0 --port 8080
"""

from pathlib import Path

from fastapi import FastAPI, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from sourcing.config import load as load_config
from sourcing.db import get_db

app = FastAPI(title="Content Sourcing Dashboard")

_db = None
STATIC = Path(__file__).parent / "static"


def db():
    global _db
    if _db is None:
        cfg = load_config()
        _db = get_db(cfg["mongo_uri"], cfg["db_name"])
    return _db


def _err(e):
    return JSONResponse({"error": f"DB unreachable: {str(e)[:160]}"}, status_code=503)


@app.get("/api/stats")
def stats(genre: str | None = None, platform: str | None = None,
          actor: str | None = None, category: str | None = None):
    """Faceted counts: each dropdown's breakdown reflects the OTHER active filters,
    so selecting platform=pinterest makes the genre counts pinterest-only. `total`
    reflects ALL active filters (the current matching count)."""
    try:
        d = db()
        sel = {"genre": genre, "platform": platform, "actor": actor, "category": category}

        def match(exclude):
            return {k: v for k, v in sel.items() if v and k != exclude}

        def facet(field, exclude_null=False):
            m = match(field)
            if exclude_null:
                m[field] = {"$nin": [None, ""]}
            rows = d.reels.aggregate([
                {"$match": m},
                {"$group": {"_id": f"${field}", "n": {"$sum": 1}}},
                {"$sort": {"n": -1}},
            ])
            return [(r["_id"] or "—", r["n"]) for r in rows]

        full = match(None)
        total = d.reels.count_documents(full)
        downloaded = d.reels.count_documents({**full, "cdn_url": {"$nin": [None, ""]}})
        profiles = d.profiles.count_documents({})
        return {
            "total": total, "downloaded": downloaded, "profiles": profiles,
            "genres": facet("genre"), "platforms": facet("platform"),
            "actors": facet("actor"), "gods": facet("category", exclude_null=True),
        }
    except Exception as e:  # noqa: BLE001
        return _err(e)


@app.get("/api/profiles")
def profiles(genre: str | None = None, platform: str | None = None, limit: int = Query(100, le=500)):
    """The genre-wise prolific-creator dataset (from shortlist.py)."""
    try:
        d = db()
        q: dict = {}
        if genre:
            q["genre"] = genre
        if platform:
            q["platform"] = platform
        docs = list(d.profiles.find(q).sort("post_count", -1).limit(limit))
        return {"count": len(docs), "profiles": docs}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@app.get("/api/reels")
def reels(genre: str | None = None, category: str | None = None, platform: str | None = None,
          actor: str | None = None, status: str | None = None, downloaded: bool | None = None,
          limit: int = Query(60, le=200), skip: int = 0):
    try:
        d = db()
        q: dict = {}
        if genre:
            q["genre"] = genre
        if category:
            q["category"] = category
        if platform:
            q["platform"] = platform
        if actor:
            q["actor"] = actor
        if status:
            q["status"] = status
        if downloaded is True:
            q["cdn_url"] = {"$nin": [None, ""]}
        elif downloaded is False:
            q["cdn_url"] = {"$in": [None, ""]}
        proj = {"genre": 1, "category": 1, "platform": 1, "actor": 1, "source_name": 1, "source_value": 1,
                "author": 1, "caption": 1, "views": 1, "likes": 1, "duration_secs": 1,
                "cdn_url": 1, "video_url": 1, "url": 1, "status": 1, "post_timestamp": 1,
                "file_size_mb": 1, "width": 1, "height": 1}
        total = d.reels.count_documents(q)
        docs = list(d.reels.find(q, proj).sort("discovered_at", -1).skip(skip).limit(limit))
        for x in docs:
            x["shortcode"] = x.pop("_id")
        return {"total": total, "count": len(docs), "reels": docs}
    except Exception as e:  # noqa: BLE001
        return _err(e)


app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")
