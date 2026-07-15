"""Config loading + validation.

config.json holds three things:
  - credentials      (apify_token, mongo_uri, optional db_name)
  - actors           a registry: name -> {actor_id, input, field_map?, filters?}
  - sources          a list: {name, type, actor, queries, enabled?, filters?}

Secrets can be supplied via env vars instead of editing config.json on a server:
  APIFY_TOKEN, MONGO_URI, DB_NAME.
"""

import json
import os
from pathlib import Path

DEFAULT_DB_NAME = "personalized_content"


def load(path: str = "config.json") -> dict:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(
            f"{path} not found — copy config.example.json to config.json and fill it in"
        )
    cfg = json.loads(p.read_text())

    # Env overrides (server-friendly; never commit real secrets to config.json).
    for key, env in (("apify_token", "APIFY_TOKEN"),
                     ("mongo_uri", "MONGO_URI"),
                     ("db_name", "DB_NAME")):
        if os.getenv(env):
            cfg[key] = os.getenv(env)

    cfg.setdefault("db_name", DEFAULT_DB_NAME)
    validate(cfg)
    return cfg


def validate(cfg: dict) -> None:
    """Fail loudly and specifically on a malformed config, before any Apify call."""
    missing = [k for k in ("apify_token", "mongo_uri") if not cfg.get(k)]
    if missing:
        raise ValueError(f"Missing required config keys: {missing} (set in config.json or env)")

    actors = cfg.get("actors")
    if not isinstance(actors, dict) or not actors:
        raise ValueError("config.actors must be a non-empty object (name -> actor definition)")
    for name, a in actors.items():
        if not isinstance(a, dict) or not a.get("actor_id"):
            raise ValueError(f"actor '{name}' is missing actor_id")
        if not isinstance(a.get("input"), dict) or not a["input"]:
            raise ValueError(f"actor '{name}' is missing a non-empty input template")

    # Sources now live in the DB (seed them via `python -m sourcing.seed`); the
    # config `sources` list is optional and used only for the one-time import.
    sources = cfg.get("sources") or []
    if not isinstance(sources, list):
        raise ValueError("config.sources must be a list")
    seen = set()
    for i, s in enumerate(sources):
        if not isinstance(s, dict):
            raise ValueError(f"sources[{i}] must be an object")
        name = s.get("name")
        if not name:
            raise ValueError(f"sources[{i}] is missing a name")
        if name in seen:
            raise ValueError(f"duplicate source name '{name}'")
        seen.add(name)
        if s.get("actor") not in actors:
            raise ValueError(
                f"source '{name}' references unknown actor '{s.get('actor')}' "
                f"(known: {sorted(actors)})"
            )
        if not isinstance(s.get("queries"), list) or not s["queries"]:
            raise ValueError(f"source '{name}' must have a non-empty queries list")
