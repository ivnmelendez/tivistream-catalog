#!/usr/bin/env python3
"""
Backfills full `description` (Spanish: es-MX -> es-ES fallback) and
`description_en` (English: en-US) from TMDB for any catalog titles whose
synopsis was hard-truncated to 320 characters.

Updates `.cache/catalog_cache.sqlite` and patches all `rows/*.json` in place.
Uses Python stdlib only (no external dependencies).

Usage:
  python3 tools/backfill_descriptions.py
  TMDB_API_KEY=... python3 tools/backfill_descriptions.py --workers 16
"""
from __future__ import annotations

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
TRUNCATED_LEN = 320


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


def fetch_overview(tmdb_key: str, tmdb_type: str, tmdb_id: int, language: str) -> str:
    qs = urllib.parse.urlencode({"api_key": tmdb_key, "language": language})
    url = f"{TMDB_API}/{tmdb_type}/{tmdb_id}?{qs}"
    req = urllib.request.Request(url, headers={"User-Agent": "TiviStream-Catalog-Backfill/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status != 200:
                return ""
            data = json.loads(resp.read().decode("utf-8"))
        return (data.get("overview") or "").strip()
    except Exception:
        return ""


def fetch_full_descriptions(
    tmdb_key: str,
    media_type: str,
    tmdb_id: int,
    need_es: bool,
    need_en: bool,
) -> dict[str, str]:
    tmdb_type = "movie" if media_type == "movie" else "tv"
    out: dict[str, str] = {}
    if need_es:
        ov = fetch_overview(tmdb_key, tmdb_type, tmdb_id, "es-MX")
        if not ov:
            ov = fetch_overview(tmdb_key, tmdb_type, tmdb_id, "es-ES")
        if ov:
            out["description"] = ov
    if need_en:
        ov_en = fetch_overview(tmdb_key, tmdb_type, tmdb_id, "en-US")
        if ov_en:
            out["description_en"] = ov_en
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill full TMDB descriptions for 320-char truncated titles.")
    parser.add_argument("--workers", type=int, default=16, help="Concurrent TMDB workers (default: 16)")
    args = parser.parse_args()

    tmdb_key = resolve_tmdb_key()
    if not tmdb_key:
        print("ERROR: TMDB_API_KEY not found in env or Nuvio-Echo/local.properties.")
        sys.exit(1)

    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    rows = conn.execute("SELECT media_type, tmdb_id, imdb_id, meta_json FROM tmdb_cache").fetchall()

    cached: dict[tuple[str, int], tuple[str | None, dict[str, Any]]] = {}
    to_fetch: list[tuple[str, int, bool, bool]] = []

    for media_type, tmdb_id, imdb_id, meta_json in rows:
        meta = json.loads(meta_json) if meta_json else {}
        norm_type = "series" if media_type in ("series", "tv", "show") else "movie"
        key = (norm_type, int(tmdb_id))
        cached[key] = (imdb_id, meta)
        need_es = len(meta.get("description") or "") == TRUNCATED_LEN
        need_en = len(meta.get("description_en") or "") == TRUNCATED_LEN
        if need_es or need_en:
            to_fetch.append((norm_type, int(tmdb_id), need_es, need_en))

    print(f"Total cached items: {len(cached)} | Truncated descriptions to fix: {len(to_fetch)}", flush=True)

    fixed_es = 0
    fixed_en = 0
    if to_fetch:
        lock = threading.Lock()
        done = 0
        batch = []

        def work(task: tuple[str, int, bool, bool]):
            mtype, tid, need_es, need_en = task
            updates = fetch_full_descriptions(tmdb_key, mtype, tid, need_es, need_en)
            return mtype, tid, updates

        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            futures = [ex.submit(work, t) for t in to_fetch]
            for fut in as_completed(futures):
                mtype, tid, updates = fut.result()
                imdb_id, meta = cached[(mtype, tid)]
                if "description" in updates:
                    meta["description"] = updates["description"]
                    fixed_es += 1
                if "description_en" in updates:
                    meta["description_en"] = updates["description_en"]
                    fixed_en += 1
                cached[(mtype, tid)] = (imdb_id, meta)
                batch.append((mtype, tid, imdb_id, json.dumps(meta, ensure_ascii=False), now_iso()))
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
                        print(f"  Backfilled TMDB descriptions: {done}/{len(to_fetch)}", flush=True)

    print(f"Updated descriptions in SQLite: ES={fixed_es}, EN={fixed_en}", flush=True)

    # Patch all rows/*.json in place
    by_tmdb: dict[tuple[str, int], dict[str, Any]] = {}
    by_imdb: dict[str, dict[str, Any]] = {}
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
            for field in ("description", "description_en"):
                val = meta.get(field)
                cur = item.get(field) or ""
                if val and len(cur) == TRUNCATED_LEN and val != cur:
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
