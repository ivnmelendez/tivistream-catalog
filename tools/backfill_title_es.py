#!/usr/bin/env python3
"""
Backfills official Spanish (Mexico) titles (`title_es`, strictly from TMDB `es-MX`)
into `.cache/catalog_cache.sqlite`, patches all existing `rows/*.json` files in place,
and rebuilds `normal/home-head.json`, `kids/home-head.json`, and `index.json`.
Uses Python stdlib only.

Usage:
  python3 tools/backfill_title_es.py
  TMDB_API_KEY=... python3 tools/backfill_title_es.py --workers 16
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


def _fetch_tmdb_title(tmdb_key: str, tmdb_type: str, tmdb_id: int, lang: str) -> str:
    qs = urllib.parse.urlencode({"api_key": tmdb_key, "language": lang})
    url = f"{TMDB_API}/{tmdb_type}/{tmdb_id}?{qs}"
    req = urllib.request.Request(url, headers={"User-Agent": "TiviStream-Catalog-Backfill/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status != 200:
                return ""
            data = json.loads(resp.read().decode("utf-8"))
        raw = (data.get("title") if tmdb_type == "movie" else data.get("name") or "").strip()
        original = (data.get("original_title") if tmdb_type == "movie" else data.get("original_name") or "").strip()
        orig_lang = (data.get("original_language") or "").strip().lower()
        # Reject untranslated foreign original_title/original_name (e.g. Polish "Wśród nocnej ciszy")
        if raw and original and raw.lower() == original.lower() and orig_lang and orig_lang != "es":
            return ""
        return raw
    except Exception:
        return ""


def fetch_title_es(tmdb_key: str, tmdb_type: str, tmdb_id: int) -> str:
    # Strictly Mexico Spanish (es-MX) only — no es-ES fallback.
    # If es-MX has no localized title, leave empty so apps fall back to English title.
    return _fetch_tmdb_title(tmdb_key, tmdb_type, tmdb_id, "es-MX")


def main():
    parser = argparse.ArgumentParser(description="Backfill official Spanish title_es into SQLite cache and rows/*.json.")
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
        if "title_es" not in meta:
            to_fetch.append(key)

    print(f"Total cached items: {len(cached)} | Missing title_es: {len(to_fetch)}", flush=True)

    if to_fetch:
        lock = threading.Lock()
        done = 0
        batch = []

        def work(key: tuple[str, int]):
            mtype, tid = key
            tmdb_type = "movie" if mtype == "movie" else "tv"
            return key, fetch_title_es(tmdb_key, tmdb_type, tid)

        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            futures = [ex.submit(work, k) for k in to_fetch]
            for fut in as_completed(futures):
                key, title_es = fut.result()
                imdb_id, meta = cached[key]
                # Store empty string if missing so re-runs skip already-checked items
                meta["title_es"] = title_es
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
                        print(f"  Backfilled title_es: {done}/{len(to_fetch)}", flush=True)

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
            title_es = (meta.get("title_es") or "").strip()
            en_title = (item.get("title") or "").strip()
            if title_es and title_es.lower() != en_title.lower():
                if item.get("title_es") != title_es:
                    item["title_es"] = title_es
                    file_changed = True
                    patched_items += 1
            elif "title_es" in item:
                del item["title_es"]
                file_changed = True
                patched_items += 1
        if file_changed:
            row_file.write_text(
                json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
            patched_files += 1

    print(f"Patched {patched_items} items across {patched_files} row JSON files.", flush=True)

    sys.path.insert(0, str(TOOLS_DIR))
    import build_home_head
    for out in build_home_head.build_all():
        size_kb = out.stat().st_size / 1024.0
        print(f"Rebuilt {out.relative_to(REPO_ROOT)} ({size_kb:.1f} KB)", flush=True)


if __name__ == "__main__":
    main()
