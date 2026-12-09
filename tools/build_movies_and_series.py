#!/usr/bin/env python3
"""
Builds:
1. normal/movies.json: 1 fixed row (Trending Movies) + pool of all movie rows (slots: 19, periodHours: 24)
   so Android/iOS automatically exclude rows already shown on Home!
2. normal/series.json: Latest TV Shows + 5 streaming platform rows via TMDB Discover
   (Netflix, Disney+, HBO Max, Prime Video, Apple TV+), hydrated & cached in SQLite.
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

TOOLS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOLS_DIR.parent
sys.path.insert(0, str(TOOLS_DIR))
import seed_catalog as sc

SERIES_PROVIDERS = [
    ("series-netflix", "Series de Netflix", "Netflix Shows", 8),
    ("series-disney-plus", "Series de Disney+", "Disney+ Shows", 337),
    ("series-hbo-max", "Series de HBO Max", "HBO Max Shows", 1899),
    ("series-prime-video", "Series de Prime Video", "Prime Video Shows", 9),
    ("series-apple-tv", "Series de Apple TV+", "Apple TV+ Shows", 350),
]


def fetch_tmdb_provider_series(tmdb_key: str, provider_id: int, max_items: int = 100, recent_days: int = 365) -> list[dict]:
    today = datetime.now(timezone.utc).date()
    since = today - timedelta(days=recent_days)
    items = []
    seen = set()
    for page in range(1, 7):
        r = requests.get(
            f"{sc.TMDB_API}/discover/tv",
            params={
                "api_key": tmdb_key,
                "with_watch_providers": str(provider_id),
                "watch_region": "MX",
                "first_air_date.gte": since.isoformat(),
                "first_air_date.lte": today.isoformat(),
                "sort_by": "first_air_date.desc",
                "vote_count.gte": 10,
                "page": page,
            },
            timeout=15,
        )
        if not r.ok:
            break
        results = r.json().get("results") or []
        if not results:
            break
        for it in results:
            tid = it.get("id")
            if not tid or tid in seen:
                continue
            seen.add(tid)
            items.append(
                {
                    "tmdbId": tid,
                    "type": "tv",
                    "title": it.get("name") or it.get("original_name") or str(tid),
                    "year": (it.get("first_air_date") or "")[:4],
                    "overview": it.get("overview") or "",
                    "rating": it.get("vote_average") or 0,
                    "posterUrl": f"https://image.tmdb.org/t/p/w500{it['poster_path']}" if it.get("poster_path") else None,
                    "backdropUrl": f"https://image.tmdb.org/t/p/w1280{it['backdrop_path']}" if it.get("backdrop_path") else None,
                    "originCountries": it.get("origin_country") or [],
                    "originalLanguage": it.get("original_language") or "",
                }
            )
            if len(items) >= max_items:
                return items
    return items


def main():
    tmdb_key = os.environ.get("TMDB_API_KEY", "").strip()
    if not tmdb_key:
        local_props = Path("/Users/ivn/Developer/Nuvio-Echo/local.properties")
        if local_props.exists():
            for line in local_props.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.strip().startswith("TMDB_API_KEY="):
                    tmdb_key = line.split("=", 1)[1].strip()
                    break

    conn = sc.init_db()

    # 1. Build normal/movies.json (1 fixed + pool of all movie rows from home.json)
    home_data = json.loads((REPO_ROOT / "normal" / "home.json").read_text(encoding="utf-8"))
    all_home_rows = (home_data.get("rows") or []) + ((home_data.get("pool") or {}).get("rows") or [])

    movies_fixed = []
    movies_pool = []
    latest_tv_row = None

    for r in all_home_rows:
        rid = r.get("id")
        if rid == "github-latest-tvshow":
            latest_tv_row = r
            continue
        row_file = REPO_ROOT / r["file"]
        if not row_file.exists():
            continue
        items = json.loads(row_file.read_text(encoding="utf-8")).get("items", [])
        if not items:
            continue
        tv_count = sum(1 for x in items if x.get("type") == "series")
        if tv_count > len(items) / 2:
            continue
        if rid == "trakt-s-trending-movies":
            movies_fixed.append(r)
        else:
            movies_pool.append(r)

    movies_payload = {
        "rows": movies_fixed,
        "pool": {
            "slots": min(19, len(movies_pool)),
            "periodHours": 24,
            "rows": movies_pool,
        },
    }
    (REPO_ROOT / "normal" / "movies.json").write_text(
        json.dumps(movies_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Wrote normal/movies.json: {len(movies_fixed)} fixed + {len(movies_pool)} pool (slots=19)")

    # 2. Build normal/series.json (Latest TV Shows + 5 streaming platforms via TMDB Discover)
    row_dumps = []
    meta_defs = []
    for rid, title_es, title_en, provider_id in SERIES_PROVIDERS:
        raw_items = fetch_tmdb_provider_series(tmdb_key, provider_id, max_items=100)
        row_def = {"id": rid, "title": title_en}
        row_dumps.append((row_def, raw_items))
        meta_defs.append((rid, title_es, title_en))

    hydrated = sc.hydrate_rows(conn, tmdb_key, row_dumps, pool_size=100, workers=10)

    series_rows = []
    if latest_tv_row:
        series_rows.append(latest_tv_row)

    for rid, title_es, title_en in meta_defs:
        slug = sc.slugify(rid)
        items = hydrated.get(slug, [])
        if not items:
            continue
        rel = f"rows/{slug}.json"
        (REPO_ROOT / rel).write_text(
            json.dumps({"items": items}, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        conn.execute(
            "INSERT OR REPLACE INTO row_titles (row_id, title_en, title_es, updated_at) VALUES (?, ?, ?, ?)",
            (rid, title_en, title_es, sc.now_iso()),
        )
        series_rows.append(
            {
                "id": rid,
                "file": rel,
                "title": title_es,
                "titleEn": title_en,
                "limit": 40,
                "poolSize": len(items),
                "itemRotation": "none",
                "refresh": "daily",
                "updatedAt": sc.now_iso(),
            }
        )
    conn.commit()

    (REPO_ROOT / "normal" / "series.json").write_text(
        json.dumps({"rows": series_rows}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Wrote normal/series.json: {len(series_rows)} fixed rows (Latest TV + 5 platforms)")


if __name__ == "__main__":
    main()
