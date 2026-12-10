#!/usr/bin/env python3
"""
Backfills lightweight `cast` (top 3), `director` (1-2 directors/creators), and
`seasons` (for series) into `.cache/catalog_cache.sqlite` and patches all
existing `rows/*.json` files in place without re-seeding from scratch.
Uses Python stdlib only (no external dependencies).

Usage:
  python3 tools/backfill_credits_seasons.py
  TMDB_API_KEY=... python3 tools/backfill_credits_seasons.py --workers 12
"""
import argparse
import json
import os
import sqlite3
import sys
import threading
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOLS_DIR.parent
CACHE_DIR = REPO_ROOT / ".cache"
DB_PATH = CACHE_DIR / "catalog_cache.sqlite"
TMDB_API = "https://api.themoviedb.org/3"


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_tmdb_key() -> str:
    key = os.environ.get("TMDB_API_KEY", "").strip()
    if key:
        return key
    local_props = Path("/Users/ivn/Developer/Nuvio-Echo/local.properties")
    if local_props.exists():
        for line in local_props.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.strip().startswith("TMDB_API_KEY="):
                return line.split("=", 1)[1].strip()
    return ""


def fetch_tmdb_credits_and_seasons(tmdb_key: str, tmdb_type: str, tmdb_id: int) -> dict[str, Any]:
    """Fetches top 3 cast names, 1-2 directors/creators, and (for TV) number_of_seasons in 1 TMDB call."""
    out: dict[str, Any] = {}
    if not tmdb_key:
        return out
    qs = urllib.parse.urlencode({"api_key": tmdb_key, "append_to_response": "credits"})
    url = f"{TMDB_API}/{tmdb_type}/{tmdb_id}?{qs}"
    req = urllib.request.Request(url, headers={"User-Agent": "TiviStream-Catalog-Backfill/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status != 200:
                return out
            data = json.loads(resp.read().decode("utf-8"))
        credits = data.get("credits") or {}
        cast_names: list[str] = []
        for c in (credits.get("cast") or []):
            name = (c.get("name") or "").strip()
            if name and name not in cast_names:
                cast_names.append(name)
                if len(cast_names) >= 3:
                    break
        if cast_names:
            out["cast"] = cast_names

        directors: list[str] = []
        if tmdb_type == "tv":
            for creator in (data.get("created_by") or []):
                name = (creator.get("name") or "").strip()
                if name and name not in directors:
                    directors.append(name)
                    if len(directors) >= 2:
                        break
        if not directors:
            for crew in (credits.get("crew") or []):
                if crew.get("job") == "Director":
                    name = (crew.get("name") or "").strip()
                    if name and name not in directors:
                        directors.append(name)
                        if len(directors) >= 2:
                            break
        if directors:
            out["director"] = directors

        if tmdb_type == "tv":
            seasons = data.get("number_of_seasons")
            if isinstance(seasons, int) and seasons > 0:
                out["seasons"] = seasons
    except Exception:
        pass
    return out


def main():
    parser = argparse.ArgumentParser(description="Backfill cast, director, and seasons into SQLite cache and rows/*.json.")
    parser.add_argument("--workers", type=int, default=16, help="Concurrent TMDB workers (default: 16)")
    args = parser.parse_args()

    tmdb_key = resolve_tmdb_key()
    if not tmdb_key:
        print("ERROR: TMDB_API_KEY not found in env or Nuvio-Echo/local.properties.")
        sys.exit(1)

    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    rows = conn.execute("SELECT media_type, tmdb_id, imdb_id, meta_json FROM tmdb_cache").fetchall()

    cached: dict[tuple[str, int], tuple[str | None, dict]] = {}
    to_fetch: list[tuple[str, int]] = []
    for media_type, tmdb_id, imdb_id, meta_json in rows:
        meta = json.loads(meta_json) if meta_json else {}
        key = (media_type, int(tmdb_id))
        cached[key] = (imdb_id, meta)
        needs_cast = "cast" not in meta
        needs_seasons = media_type == "series" and "seasons" not in meta
        if needs_cast or needs_seasons:
            to_fetch.append(key)

    print(f"Total cached items: {len(cached)} | Missing credits/seasons: {len(to_fetch)}", flush=True)

    if to_fetch:
        lock = threading.Lock()
        done = 0
        batch = []

        def work(key: tuple[str, int]):
            mtype, tid = key
            tmdb_type = "movie" if mtype == "movie" else "tv"
            extra = fetch_tmdb_credits_and_seasons(tmdb_key, tmdb_type, tid)
            return key, extra

        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            futures = [ex.submit(work, k) for k in to_fetch]
            for fut in as_completed(futures):
                key, extra = fut.result()
                imdb_id, meta = cached[key]
                # Mark as checked even if TMDB had no cast so re-runs skip it
                if "cast" not in extra:
                    extra.setdefault("cast", [])
                meta.update(extra)
                cached[key] = (imdb_id, meta)
                batch.append((key[0], key[1], imdb_id, json.dumps(meta, ensure_ascii=False), now_iso()))
                done += 1
                if len(batch) >= 100 or done == len(to_fetch):
                    with lock:
                        conn.executemany(
                            "INSERT OR REPLACE INTO tmdb_cache (media_type, tmdb_id, imdb_id, meta_json, updated_at) VALUES (?, ?, ?, ?, ?)",
                            batch,
                        )
                        conn.commit()
                        batch.clear()
                    if done % 500 == 0 or done == len(to_fetch):
                        print(f"  Backfilled TMDB: {done}/{len(to_fetch)}", flush=True)

    # Build lookup by (type, tmdb_id) and by imdb_id for patching rows/*.json
    by_tmdb: dict[tuple[str, int], dict] = {}
    by_imdb: dict[str, dict] = {}
    for (mtype, tid), (imdb_id, meta) in cached.items():
        by_tmdb[(mtype, tid)] = meta
        if imdb_id:
            by_imdb[imdb_id] = meta

    rows_dir = REPO_ROOT / "rows"
    patched_files = 0
    patched_items = 0
    for row_file in sorted(rows_dir.glob("*.json")):
        try:
            data = json.loads(row_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        items = data.get("items")
        if not isinstance(items, list):
            continue
        file_changed = False
        for item in items:
            mtype = "series" if item.get("type") in ("series", "tv", "show") else "movie"
            tid = item.get("tmdb_id")
            meta = by_tmdb.get((mtype, int(tid))) if tid else None
            if meta is None and item.get("id"):
                meta = by_imdb.get(item["id"])
            if not meta:
                continue
            item_changed = False
            for field in ("cast", "director", "seasons"):
                val = meta.get(field)
                if val and item.get(field) != val:
                    item[field] = val
                    item_changed = True
            if item_changed:
                file_changed = True
                patched_items += 1
        if file_changed:
            row_file.write_text(
                json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
            patched_files += 1

    print(f"Patched {patched_items} items across {patched_files} row JSON files.", flush=True)


if __name__ == "__main__":
    main()
