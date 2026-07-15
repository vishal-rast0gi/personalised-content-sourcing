"""Actor abstraction — the one piece that makes this project actor-agnostic.

Different Apify Instagram actors disagree on three things:
  1. the actor id                 -> config: actor["actor_id"]
  2. the shape of the run input   -> config: actor["input"]  (a template)
  3. the field names they return  -> config: actor["field_map"] (+ sensible defaults)

This module turns those three config blobs into (a) a concrete run input and
(b) a normalized reel dict, so the fetch loop never has to know which actor it
is talking to. Adding a new actor is therefore a config edit, not a code change.

Everything here except `run_actor` is a pure function (no network, no Mongo, no
apify_client import) so the normalization/templating logic is unit-testable in
isolation.

Input templating
----------------
A template is the actor's `input` dict with two placeholder tokens:

  "{query}"   -> replaced with a SINGLE query string. The actor runs once per
                 query (use for hashtag / keyword actors that take one term).
                 May appear inside a larger string, e.g. "https://x/{query}/".
  "{queries}" -> replaced with the WHOLE list of queries. The actor runs ONCE
                 for the batch (use for profile actors that accept a username
                 list, e.g. apify/instagram-reel-scraper {"username": [...]}).

A template is "batch mode" iff a "{queries}" token appears anywhere in it.
"""

# Built-in field candidates. Merged UNDER each actor's own field_map, so a new
# actor whose output uses any of these common keys needs no field_map at all;
# unusual actors override only the fields that differ.
DEFAULT_FIELD_MAP = {
    "shortcode":      ["shortcode", "shortCode", "code", "id"],
    "video_url":      ["video_url", "videoUrl"],
    "url":            ["url", "postUrl", "inputUrl"],
    "author":         ["author.username", "ownerUsername", "owner.username", "username"],
    "caption":        ["caption", "caption_text", "captionText"],
    "views":          ["play_count", "videoPlayCount", "videoViewCount", "ig_play_count", "views"],
    "likes":          ["like_count", "likesCount", "likes"],
    "duration_secs":  ["video_duration", "videoDuration", "duration_seconds", "duration"],
    "post_timestamp": ["taken_at_timestamp", "timestamp", "takenAt"],
}

# Normalized fields that should be coerced to a number / ISO timestamp.
_INT_FIELDS = ("views", "likes")
_FLOAT_FIELDS = ("duration_secs",)
_TS_FIELDS = ("post_timestamp",)


# ─── path resolution ──────────────────────────────────────────────────────────

def resolve_path(item, path):
    """Resolve a dot-separated path against nested dicts. Returns None if any
    segment is missing or a non-dict is encountered. e.g. "author.username"."""
    cur = item
    for seg in path.split("."):
        if not isinstance(cur, dict) or seg not in cur:
            return None
        cur = cur[seg]
    return cur


def first_present(item, paths):
    """First non-empty value among one path (str) or several candidates (list).
    'Empty' = None or "". 0 and False are considered present (real values)."""
    if paths is None:
        return None
    if isinstance(paths, str):
        paths = [paths]
    for p in paths:
        val = resolve_path(item, p)
        if val is not None and val != "":
            return val
    return None


# ─── input templating ───────────────────────────────────────────────────────

def _contains_token(value, token):
    if isinstance(value, str):
        return token in value
    if isinstance(value, list):
        return any(_contains_token(v, token) for v in value)
    if isinstance(value, dict):
        return any(_contains_token(v, token) for v in value.values())
    return False


def template_is_batch(template):
    """True if the template injects the whole query list ({queries}) -> one run
    for all queries. False -> one run per query ({query})."""
    return _contains_token(template, "{queries}")


def build_run_input(template, *, query=None, queries=None):
    """Substitute {query}/{queries} tokens throughout a template (recursing into
    nested dicts/lists) and return a concrete Apify run input.

    - "{queries}" as a whole value -> the queries list (verbatim).
    - "{query}" anywhere in a string -> str.replace with the single query.
    Non-placeholder values pass through unchanged (max_items, scrape_type, ...).
    """
    def sub(v):
        if isinstance(v, str):
            if v == "{queries}":
                return list(queries or [])
            if "{query}" in v and query is not None:
                return v.replace("{query}", query)
            return v
        if isinstance(v, list):
            return [sub(x) for x in v]
        if isinstance(v, dict):
            return {k: sub(x) for k, x in v.items()}
        return v

    return {k: sub(v) for k, v in template.items()}


# ─── normalization ────────────────────────────────────────────────────────────

def _to_int(val):
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return None


def _to_float(val):
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def normalize_timestamp(val):
    """Coerce an actor timestamp (epoch int/float, numeric string, or ISO 8601)
    into an ISO 8601 UTC string. Returns "" when it can't be parsed."""
    from datetime import datetime, timezone

    if val is None or val == "":
        return ""
    # Epoch seconds (int/float or numeric string)
    if isinstance(val, (int, float)) or (isinstance(val, str) and val.strip().isdigit()):
        try:
            return datetime.fromtimestamp(int(float(val)), tz=timezone.utc).isoformat()
        except (ValueError, OSError, OverflowError):
            return ""
    if isinstance(val, str):
        # ISO 8601 (accept a trailing Z)
        try:
            return datetime.fromisoformat(val.replace("Z", "+00:00")).isoformat()
        except ValueError:
            pass
        # RFC 2822 (e.g. Pinterest: "Sun, 14 Jun 2026 23:39:05 +0000")
        try:
            from email.utils import parsedate_to_datetime
            return parsedate_to_datetime(val).isoformat()
        except (ValueError, TypeError):
            pass
        return val  # keep whatever the actor gave us rather than dropping it
    return ""


def merge_field_map(actor):
    """Actor's own field_map layered on top of DEFAULT_FIELD_MAP."""
    return {**DEFAULT_FIELD_MAP, **(actor.get("field_map") or {})}


def normalize_item(item, field_map):
    """Map one raw actor result to the canonical reel dict using `field_map`.
    Does not attach status/provenance/timestamps — the caller (fetch) adds those.
    `shortcode` may be None here; the caller is responsible for rejecting those.
    """
    out = {}
    for field, paths in field_map.items():
        out[field] = first_present(item, paths)

    for f in _INT_FIELDS:
        if f in out:
            out[f] = _to_int(out[f])
    for f in _FLOAT_FIELDS:
        if f in out:
            out[f] = _to_float(out[f])
    for f in _TS_FIELDS:
        if f in out:
            out[f] = normalize_timestamp(out[f])

    # Derive a canonical reel URL from the shortcode when the actor omits one.
    if not out.get("url") and out.get("shortcode"):
        out["url"] = f"https://www.instagram.com/reel/{out['shortcode']}/"

    return out


def is_after(ts, checkpoint):
    """True if ISO timestamp `ts` is strictly newer than ISO `checkpoint`.

    The daily-supply watermark comparison for profile-type sources. If either
    value is missing or unparseable, returns True — we never skip a post on the
    basis of bad/absent timestamp data (dedup is the safety net). Tolerates a
    naive/aware mismatch by falling back to a naive comparison.
    """
    from datetime import datetime

    def p(x):
        try:
            return datetime.fromisoformat(x) if x else None
        except (ValueError, TypeError):
            return None

    a, b = p(ts), p(checkpoint)
    if a is None or b is None:
        return True
    try:
        return a > b
    except TypeError:  # one tz-aware, one naive
        return a.replace(tzinfo=None) > b.replace(tzinfo=None)


def passes_filters(reel, filters):
    """Apply optional, actor-agnostic filters to a normalized reel.
    Returns (ok: bool, reason: str). `reason` is "" when ok.

    filters keys (all optional):
      min_views        int  -> drop reels below this view count (None views fail
                               only when a positive threshold is set)
      require_fields   list -> normalized fields that must be present & non-empty
                               (default applied by the caller, e.g. ["video_url"])
    """
    require_fields = filters.get("require_fields", [])
    for f in require_fields:
        val = reel.get(f)
        if val is None or val == "":
            return False, f"missing:{f}"

    min_views = filters.get("min_views") or 0
    if min_views:
        views = reel.get("views")
        if views is None or views < min_views:
            return False, "low_views"

    # Resolution / aspect filters (only meaningful when the actor provides
    # width+height, e.g. ig-keyword). min_width = premium floor; min_aspect =
    # height/width, so 1.6+ keeps true vertical 9:16 (≈1.78) and drops
    # landscape/square/4:5. Missing dimensions fail these checks (can't verify).
    def _dim(k):
        try:
            return int(reel.get(k))
        except (TypeError, ValueError):
            return None

    w, h = _dim("width"), _dim("height")
    min_width = filters.get("min_width")
    if min_width:
        if not w or w < min_width:
            return False, "low_res"
    min_aspect = filters.get("min_aspect")
    if min_aspect:
        if not w or not h or (h / w) < min_aspect:
            return False, "not_vertical"

    return True, ""


# ─── actor execution (the only impure part) ───────────────────────────────────

def run_actor(client, actor_id, run_input):
    """Call an Apify actor and return its dataset items as a list of dicts.
    `client` is an apify_client.ApifyClient (passed in, never imported here, so
    this module stays import-light for tests)."""
    run = client.actor(actor_id).call(run_input=run_input)
    if run is None:
        raise RuntimeError(f"actor {actor_id} failed to start (call returned None)")
    # apify-client returns a dict (older) or a Run model (3.x); support both.
    dataset_id = run["defaultDatasetId"] if isinstance(run, dict) else run.default_dataset_id
    return list(client.dataset(dataset_id).iterate_items())
