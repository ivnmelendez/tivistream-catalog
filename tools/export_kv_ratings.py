#!/usr/bin/env python3
"""
Exports cached Rotten Tomatoes & IMDb ratings from `.cache/catalog_cache.sqlite`
(`mdblist_ratings`) into a compact `ratings_index.json` at the repo root.

The Cloudflare Worker loads `ratings_index.json` from GitHub + edge cache with
ZERO KV reads and ZERO KV writes, reserving `RATINGS_KV` strictly for brand-new
on-demand titles searched by users.

Format: {"m:<tmdb_id>":[rt,aud,imdb], "s:<tmdb_id>":[rt,aud,imdb], ...}

Usage:
  python3 tools/export_kv_ratings.py
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOLS_DIR.parent
DEFAULT_DB = REPO_ROOT / ".cache" / "catalog_cache.sqlite"
DEFAULT_OUT = REPO_ROOT / "ratings_index.json"


def main() -> None:
    parser = argparse.ArgumentParser(description="Export SQLite mdblist_ratings to compact ratings_index.json.")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="Path to catalog_cache.sqlite")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="Output JSON path (default: ratings_index.json)")
    args = parser.parse_args()

    if not args.db.exists():
        print(f"ERROR: SQLite DB not found at {args.db}", file=sys.stderr)
        sys.exit(1)

    conn = sqlite3.connect(args.db)
    try:
        rows = conn.execute(
            "SELECT media_type, tmdb_id, rt_score, rt_audience, imdb_rating FROM mdblist_ratings"
        ).fetchall()
    except sqlite3.OperationalError as e:
        print(f"ERROR: Could not read mdblist_ratings table: {e}", file=sys.stderr)
        sys.exit(1)
    finally:
        conn.close()

    index: dict[str, list[object]] = {}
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

    args.out.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(index, separators=(",", ":"))
    args.out.write_text(raw, encoding="utf-8")
    size_kb = len(raw.encode("utf-8")) / 1024.0
    print(f"Exported {len(index)} ratings to {args.out} ({size_kb:.1f} KiB)")


if __name__ == "__main__":
    main()
