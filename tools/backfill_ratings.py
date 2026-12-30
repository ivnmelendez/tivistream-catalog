#!/usr/bin/env python3
"""
Backfills Rotten Tomatoes (`rt_score`, `rt_audience`) and IMDb (`imdb_rating`)
scores from MDBList's batch API into `.cache/catalog_cache.sqlite` and patches
all `rows/*.json` files in place.

Uses Python stdlib only (no external dependencies).

Usage:
  MDBLIST_API_KEY=... python3 tools/backfill_ratings.py
  MDBLIST_API_KEY=... python3 tools/backfill_ratings.py --batch-size 100
  python3 tools/backfill_ratings.py --patch-only
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOLS_DIR.parent
CACHE_DIR = REPO_ROOT / ".cache"
NEGATIVE_RETRY_DAYS = 3
DB_PATH = CACHE_DIR / "catalog_cache.sqlite"
MDBLIST_KEY_PATH = CACHE_DIR / "mdblist_api_key"
MDBLIST_API = "https://api.mdblist.com"


def detect_default_mdblist_key() -> str:
    env_key = os.environ.get("MDBLIST_API_KEY", "").strip()
    if env_key:
        return env_key
    if MDBLIST_KEY_PATH.exists():
        return MDBLIST_KEY_PATH.read_text(encoding="utf-8", errors="ignore").strip()
    return ""


def save_mdblist_key(api_key: str) -> None:
    key = api_key.strip()
    if not key:
        return
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    MDBLIST_KEY_PATH.write_text(key + "\n", encoding="utf-8")


def count_cached_ratings(conn: sqlite3.Connection) -> int:
    init_ratings_table(conn)
    return int(conn.execute("SELECT COUNT(*) FROM mdblist_ratings").fetchone()[0])


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def init_ratings_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mdblist_ratings (
            media_type TEXT NOT NULL,
            tmdb_id INTEGER NOT NULL,
            rt_score INTEGER,
            rt_audience INTEGER,
            imdb_rating REAL,
            updated_at TEXT,
            PRIMARY KEY (media_type, tmdb_id)
        )
        """
    )
    conn.commit()


def collect_all_titles(conn: sqlite3.Connection) -> dict[tuple[str, int], str | None]:
    """Collects every unique (media_type, tmdb_id) from tmdb_cache AND rows/*.json."""
    titles: dict[tuple[str, int], str | None] = {}

    cur = conn.execute("SELECT media_type, tmdb_id, imdb_id FROM tmdb_cache")
    for mtype, tid, imdb_id in cur.fetchall():
        norm_type = "series" if mtype in ("series", "tv", "show") else "movie"
        if tid:
            titles[(norm_type, int(tid))] = imdb_id

    rows_dir = REPO_ROOT / "rows"
    if rows_dir.exists():
        for row_file in sorted(rows_dir.glob("*.json")):
            try:
                data = json.loads(row_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            for item in data.get("items") or []:
                tid = item.get("tmdb_id")
                if not tid:
                    continue
                norm_type = "series" if item.get("type") in ("series", "tv", "show") else "movie"
                key = (norm_type, int(tid))
                if key not in titles:
                    titles[key] = item.get("id")

    return titles


def parse_mdblist_ratings(entry: dict[str, Any]) -> tuple[int | None, int | None, float | None]:
    rt_score: int | None = None
    rt_audience: int | None = None
    imdb_rating: float | None = None

    for r in entry.get("ratings") or []:
        if not isinstance(r, dict):
            continue
        src = (r.get("source") or "").lower()
        val = r.get("value")
        if val is None or isinstance(val, (dict, list)):
            continue
        try:
            if src == "tomatoes":
                v = int(round(float(val)))
                if 0 <= v <= 100:
                    rt_score = v
            elif src in ("popcorn", "tomatoesaudience"):
                v = int(round(float(val)))
                if 0 <= v <= 100:
                    rt_audience = v
            elif src == "imdb":
                v = round(float(val), 1)
                if 0 < v <= 10.0:
                    imdb_rating = v
        except (TypeError, ValueError):
            continue

    return rt_score, rt_audience, imdb_rating


def fetch_mdblist_batch(
    api_key: str,
    media_type: str,
    tmdb_ids: list[int],
) -> tuple[int, dict[int, tuple[int | None, int | None, float | None]], str | None]:
    """
    Calls POST https://api.mdblist.com/tmdb/{movie|show}?apikey=... with {"ids": [...]}.
    Returns (http_status, {tmdb_id: (rt_score, rt_audience, imdb_rating)}, rate_remaining).
    """
    endpoint_type = "show" if media_type == "series" else "movie"
    url = f"{MDBLIST_API}/tmdb/{endpoint_type}?apikey={api_key}"
    payload = json.dumps({"ids": [str(tid) for tid in tmdb_ids]}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "TiviStream-Catalog-Ratings/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status = resp.status
            remaining = resp.headers.get("x-ratelimit-remaining")
            raw = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        remaining = e.headers.get("x-ratelimit-remaining") if e.headers else None
        return e.code, {}, remaining
    except Exception as e:
        print(f"  Network error on {endpoint_type} batch: {e}", flush=True)
        return 0, {}, None

    results: dict[int, tuple[int | None, int | None, float | None]] = {}
    if isinstance(raw, list):
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            ids_obj = entry.get("ids") or {}
            tid_val = ids_obj.get("tmdb") or entry.get("tmdbid")
            if tid_val is None:
                continue
            try:
                tid_int = int(tid_val)
            except (TypeError, ValueError):
                continue
            results[tid_int] = parse_mdblist_ratings(entry)

    return status, results, remaining


def sync_to_tmdb_cache(conn: sqlite3.Connection, ratings_map: dict[tuple[str, int], tuple[int | None, int | None, float | None]]) -> int:
    """Merges rt_score, rt_audience, imdb_rating into tmdb_cache.meta_json so future seeds keep them."""
    rows = conn.execute("SELECT media_type, tmdb_id, imdb_id, meta_json FROM tmdb_cache").fetchall()
    updates = []
    ts = now_iso()
    for mtype, tid, imdb_id, meta_json in rows:
        norm_type = "series" if mtype in ("series", "tv", "show") else "movie"
        vals = ratings_map.get((norm_type, int(tid)))
        if not vals:
            continue
        rt_score, rt_audience, imdb_rating = vals
        meta = json.loads(meta_json) if meta_json else {}
        changed = False
        for k, v in (("rt_score", rt_score), ("rt_audience", rt_audience), ("imdb_rating", imdb_rating)):
            if v is not None and meta.get(k) != v:
                meta[k] = v
                changed = True
        if changed:
            updates.append((mtype, int(tid), imdb_id, json.dumps(meta, ensure_ascii=False), ts))

    if updates:
        conn.executemany(
            "INSERT OR REPLACE INTO tmdb_cache (media_type, tmdb_id, imdb_id, meta_json, updated_at) VALUES (?, ?, ?, ?, ?)",
            updates,
        )
        conn.commit()
    return len(updates)


def patch_row_files(ratings_map: dict[tuple[str, int], tuple[int | None, int | None, float | None]]) -> tuple[int, int]:
    """Patches all rows/*.json in place with rt_score, rt_audience, and imdb_rating."""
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
            tid = item.get("tmdb_id")
            if not tid:
                continue
            norm_type = "series" if item.get("type") in ("series", "tv", "show") else "movie"
            vals = ratings_map.get((norm_type, int(tid)))
            if not vals:
                continue
            rt_score, rt_audience, imdb_rating = vals
            item_changed = False
            for k, v in (("rt_score", rt_score), ("rt_audience", rt_audience), ("imdb_rating", imdb_rating)):
                if v is not None and item.get(k) != v:
                    item[k] = v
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

    return patched_files, patched_items


def export_ratings_index(
    conn: sqlite3.Connection,
    out_path: Path = REPO_ROOT / "ratings_index.json",
    log_fn=print,
) -> int:
    """Exports mdblist_ratings from SQLite to compact ratings_index.json for the Cloudflare Worker."""
    init_ratings_table(conn)
    rows = conn.execute(
        "SELECT media_type, tmdb_id, rt_score, rt_audience, imdb_rating FROM mdblist_ratings"
    ).fetchall()
    index: dict[str, list[Any]] = {}
    for media_type, tmdb_id, rt_score, rt_audience, imdb_rating in rows:
        if not tmdb_id:
            continue
        prefix = "s" if str(media_type).lower() in ("series", "tv", "show") else "m"
        rt = int(rt_score) if rt_score is not None and 1 <= int(rt_score) <= 100 else None
        aud = int(rt_audience) if rt_audience is not None and 1 <= int(rt_audience) <= 100 else None
        imdb = round(float(imdb_rating), 1) if imdb_rating is not None and 0 < float(imdb_rating) <= 10.0 else None
        if rt is None and aud is None and imdb is None:
            continue
        index[f"{prefix}:{int(tmdb_id)}"] = [rt, aud, imdb]

    raw = json.dumps(index, separators=(",", ":"))
    out_path.write_text(raw, encoding="utf-8")
    size_kb = len(raw.encode("utf-8")) / 1024.0
    if log_fn:
        log_fn(f"Exportado ratings_index.json ({len(index):,} títulos, {size_kb:.1f} KiB) para el Worker /ratings.")
    return len(index)


def _is_older_than(updated_at: str | None, cutoff_dt: datetime) -> bool:
    if not updated_at:
        return True
    try:
        parsed = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed < cutoff_dt
    except Exception:
        return True


def sync_missing_ratings(
    conn: sqlite3.Connection,
    api_key: str,
    batch_size: int = 100,
    delay: float = 0.35,
    patch_only: bool = False,
    force: bool = False,
    log_fn=print,
) -> tuple[int, int]:
    """
    Fetches MDBList ratings (rt_score, rt_audience, imdb_rating) for titles not yet
    present in `mdblist_ratings` or with all-NULL ratings older than NEGATIVE_RETRY_DAYS,
    caches them in SQLite (`mdblist_ratings` and `tmdb_cache.meta_json`), and patches `rows/*.json`.
    Returns (fetched_count, patched_items).
    """
    init_ratings_table(conn)

    all_titles = collect_all_titles(conn)
    existing: dict[tuple[str, int], tuple[int | None, int | None, float | None]] = {}
    stale_empty: set[tuple[str, int]] = set()
    cutoff_dt = datetime.now(timezone.utc) - timedelta(days=NEGATIVE_RETRY_DAYS)
    for mtype, tid, rt_s, rt_a, imdb_r, updated_at in conn.execute(
        "SELECT media_type, tmdb_id, rt_score, rt_audience, imdb_rating, updated_at FROM mdblist_ratings"
    ).fetchall():
        key = (mtype, int(tid))
        existing[key] = (rt_s, rt_a, imdb_r)
        if rt_s is None and rt_a is None and imdb_r is None and _is_older_than(updated_at, cutoff_dt):
            stale_empty.add(key)

    if force:
        missing_movies = sorted(tid for (mtype, tid) in all_titles if mtype == "movie")
        missing_series = sorted(tid for (mtype, tid) in all_titles if mtype == "series")
        retry_count = 0
    else:
        retry_keys = {k for k in all_titles if k in stale_empty}
        retry_count = len(retry_keys)
        missing_movies = sorted(
            tid for (mtype, tid) in all_titles
            if mtype == "movie" and ((mtype, tid) not in existing or (mtype, tid) in stale_empty)
        )
        missing_series = sorted(
            tid for (mtype, tid) in all_titles
            if mtype == "series" and ((mtype, tid) not in existing or (mtype, tid) in stale_empty)
        )

    if retry_count > 0:
        log_fn(f"Reintentando {retry_count} títulos sin ratings (>{NEGATIVE_RETRY_DAYS} días)")
    log_fn(
        f"Ratings MDBList -> Únicos: {len(all_titles)} | En caché: {len(existing)} | "
        f"Por consultar: {len(missing_movies)} películas + {len(missing_series)} series"
    )

    fetched_count = 0
    if not patch_only and (missing_movies or missing_series):
        rate_limited = False
        bsize = max(1, min(batch_size, 200))
        total_batches = (len(missing_movies) + bsize - 1) // bsize + (
            len(missing_series) + bsize - 1
        ) // bsize
        batch_num = 0

        for media_type, id_list in (("movie", missing_movies), ("series", missing_series)):
            if rate_limited:
                break
            for i in range(0, len(id_list), bsize):
                chunk = id_list[i : i + bsize]
                batch_num += 1
                status, fetched, remaining = fetch_mdblist_batch(api_key, media_type, chunk)

                if status == 429:
                    log_fn(f"  Límite diario (HTTP 429) en lote {batch_num}/{total_batches}. Guardando avance.")
                    rate_limited = True
                    break
                if status != 200:
                    log_fn(f"  Lote {batch_num}/{total_batches} ({media_type}) falló con HTTP {status}; omitiendo.")
                    time.sleep(1.0)
                    continue

                ts = now_iso()
                rows_to_save = []
                for tid in chunk:
                    vals = fetched.get(tid, (None, None, None))
                    existing[(media_type, tid)] = vals
                    rows_to_save.append((media_type, tid, vals[0], vals[1], vals[2], ts))
                fetched_count += len(chunk)

                conn.executemany(
                    """
                    INSERT OR REPLACE INTO mdblist_ratings
                    (media_type, tmdb_id, rt_score, rt_audience, imdb_rating, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    rows_to_save,
                )
                conn.commit()

                if batch_num % 10 == 0 or batch_num == total_batches:
                    log_fn(
                        f"  Lote {batch_num}/{total_batches} ({media_type}): "
                        f"{len(fetched)}/{len(chunk)} recibidos | cuota restante: {remaining}"
                    )
                if delay > 0 and batch_num < total_batches:
                    time.sleep(delay)

    total_cached = len(existing)
    with_rt = sum(1 for v in existing.values() if v[0] is not None)
    with_aud = sum(1 for v in existing.values() if v[1] is not None)
    with_imdb = sum(1 for v in existing.values() if v[2] is not None)
    log_fn(
        f"Cobertura SQLite ({total_cached} títulos): "
        f"rt_score={with_rt} ({with_rt*100/max(total_cached,1):.1f}%) | "
        f"rt_audience={with_aud} ({with_aud*100/max(total_cached,1):.1f}%) | "
        f"imdb_rating={with_imdb} ({with_imdb*100/max(total_cached,1):.1f}%)"
    )

    synced = sync_to_tmdb_cache(conn, existing)
    if synced:
        log_fn(f"Sincronizados {synced} registros en tmdb_cache.")

    patched_files, patched_items = patch_row_files(existing)
    log_fn(f"Actualizados {patched_items} ítems en {patched_files} archivos de rows/.")
    export_ratings_index(conn, log_fn=log_fn)
    return fetched_count, patched_items


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill Rotten Tomatoes and IMDb ratings via MDBList batch API.")
    parser.add_argument("--api-key", default="", help="MDBList API key (defaults to MDBLIST_API_KEY env or .cache/mdblist_api_key)")
    parser.add_argument("--batch-size", type=int, default=100, help="IDs per MDBList POST batch (default: 100)")
    parser.add_argument("--delay", type=float, default=0.35, help="Delay in seconds between batches (default: 0.35)")
    parser.add_argument("--patch-only", action="store_true", help="Skip API calls and only patch rows/*.json from SQLite")
    parser.add_argument("--force", action="store_true", help="Re-fetch even titles already present in mdblist_ratings")
    args = parser.parse_args()

    api_key = (args.api_key or detect_default_mdblist_key()).strip()
    if not args.patch_only and not api_key:
        print("ERROR: Provide MDBLIST_API_KEY env var, .cache/mdblist_api_key, or --api-key (or use --patch-only).")
        sys.exit(1)

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    sync_missing_ratings(
        conn=conn,
        api_key=api_key,
        batch_size=args.batch_size,
        delay=args.delay,
        patch_only=args.patch_only,
        force=args.force,
        log_fn=lambda m: print(m, flush=True),
    )


if __name__ == "__main__":
    main()
