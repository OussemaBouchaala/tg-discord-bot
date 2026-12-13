"""Config storage backed by a private GitHub Gist (file: config.json).

The container's disk is wiped on every restart, so all rules live in the Gist.
Reads are cached for 15 seconds; writes update the cache and the Gist.
"""
import copy
import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

import requests

GIST_FILENAME = "config.json"
CACHE_SECONDS = 15
API_URL = "https://api.github.com/gists/{gist_id}"

DEFAULT_CONFIG: Dict[str, Any] = {
    "global_paused_until": None,
    "link_relays": [],
    "file_relays": [],
    "daily_loops": [],
    "tg_last_ids": {}
}

_lock = threading.Lock()
_cache: Optional[Dict[str, Any]] = None
_cache_time = 0.0


def _headers() -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {os.getenv('GITHUB_TOKEN', '').strip()}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _url() -> str:
    return API_URL.format(gist_id=os.getenv("GIST_ID", "").strip())


def _with_defaults(data: Dict[str, Any]) -> Dict[str, Any]:
    for key, default_val in DEFAULT_CONFIG.items():
        if key not in data:
            data[key] = copy.deepcopy(default_val)
    return data


def load_config() -> Dict[str, Any]:
    """Return a private copy of the config. Raises if the Gist cannot be read
    and nothing is cached, so a network error never resets saved rules."""
    global _cache, _cache_time
    with _lock:
        if _cache is None or time.time() - _cache_time > CACHE_SECONDS:
            try:
                _cache = _fetch_from_gist()
                _cache_time = time.time()
            except Exception as e:
                if _cache is None:
                    raise
                print(f"[Config] Gist read failed, using cached copy: {e}")
        return copy.deepcopy(_cache)


def save_config(data: Dict[str, Any]) -> None:
    global _cache, _cache_time
    payload = {"files": {GIST_FILENAME: {"content": json.dumps(data, indent=2, ensure_ascii=False)}}}
    with _lock:
        resp = requests.patch(_url(), headers=_headers(), json=payload, timeout=15)
        resp.raise_for_status()
        _cache = copy.deepcopy(data)
        _cache_time = time.time()

def _fetch_from_gist() -> Dict[str, Any]:
    last_err = None
    for attempt in range(3):
        try:
            resp = requests.get(_url(), headers=_headers(), timeout=15)
            resp.raise_for_status()
            files = resp.json().get("files", {})
            if GIST_FILENAME not in files:
                raise RuntimeError(f"Gist has no file named {GIST_FILENAME}")
            content = (files[GIST_FILENAME].get("content") or "").strip()
            if not content or content == "{}":
                return copy.deepcopy(DEFAULT_CONFIG)
            return _with_defaults(json.loads(content))
        except Exception as e:
            last_err = e
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
    raise last_err


def update_config(fn) -> Dict[str, Any]:
    """Re-read the latest config, apply fn(cfg) to it, and save atomically."""
    global _cache, _cache_time
    with _lock:
        _cache = _fetch_from_gist()
        _cache_time = time.time()
        cfg = copy.deepcopy(_cache)
        fn(cfg)
        payload = {"files": {GIST_FILENAME: {"content": json.dumps(cfg, indent=2, ensure_ascii=False)}}}
        resp = requests.patch(_url(), headers=_headers(), json=payload, timeout=15)
        resp.raise_for_status()
        _cache = copy.deepcopy(cfg)
        _cache_time = time.time()
        return copy.deepcopy(cfg)

def is_timestamp_paused(iso_str: Optional[str]) -> bool:
    if not iso_str:
        return False
    try:
        until = datetime.fromisoformat(iso_str)
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) < until
    except ValueError:
        return False


def is_globally_paused(config: Optional[Dict[str, Any]] = None) -> bool:
    cfg = config if config is not None else load_config()
    return is_timestamp_paused(cfg.get("global_paused_until"))


def set_global_pause(days: int) -> Optional[str]:
    cfg = load_config()
    if days <= 0:
        cfg["global_paused_until"] = None
    else:
        resume_dt = datetime.now(timezone.utc) + timedelta(days=days)
        cfg["global_paused_until"] = resume_dt.isoformat()
    save_config(cfg)
    return cfg["global_paused_until"]
