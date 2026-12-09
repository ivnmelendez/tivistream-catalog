#!/usr/bin/env python3
"""
Builds:
1. normal/movies.json: Trending Movies + 7 MX streaming platforms (Netflix, Disney+, HBO Max,
   Prime Video, Apple TV+, Paramount+, ViX) via TMDB Discover (rolling 365 days, release date desc).
2. normal/series.json: Latest TV Shows + the same 7 MX streaming platforms via TMDB Discover.
All items hydrated with bilingual ES/EN metadata & cached in SQLite.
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

PLATFORMS = [
    ("netflix", "Netflix", "Netflix", "8", 10),
    ("disney-plus", "Disney+", "Disney+", "337", 10),
    ("hbo-max", "HBO Max", "HBO Max", "1899", 10),
    ("prime-video", "Prime Video", "Prime Video", "119", 10),
    ("apple-tv", "Apple TV+", "Apple TV+", "350", 10),
    ("paramount-plus", "Paramount+", "Paramount+", "531|582", 5),
    ("peacock", "Peacock", "Peacock", "386", 5),
    ("universal-plus", "Universal+", "Universal+", "1889", 2),
    ("vix", "ViX", "ViX", "457|1866", 1),
]


PLATFORMS_US = [
    ("netflix-us", "Netflix", "Netflix", "8", 15),
    ("disney-plus-us", "Disney+", "Disney+", "337", 15),
    ("hbo-max-us", "Max", "Max", "1899", 15),
    ("prime-video-us", "Prime Video", "Prime Video", "9", 15),
    ("apple-tv-us", "Apple TV+", "Apple TV+", "350", 10),
    ("paramount-plus-us", "Paramount+", "Paramount+", "531", 10),
    ("hulu-us", "Hulu", "Hulu", "15", 10),
    ("peacock-us", "Peacock", "Peacock", "386", 10),
]


def fetch_tmdb_provider(
    tmdb_key: str,
    media_type: str,
    provider_ids: str,
    min_votes: int = 10,
    max_items: int = 100,
    recent_days: int = 365,
    watch_region: str = "MX",
) -> list[dict]:
    """media_type: 'movie' or 'tv'."""
    today = datetime.now(timezone.utc).date()
    since = today - timedelta(days=recent_days)
    # Movies: released in the last 365 days; Series: aired a new episode/season in the last 365 days!
    date_field = "primary_release_date" if media_type == "movie" else "air_date"
    sort_by = "primary_release_date.desc" if media_type == "movie" else "first_air_date.desc"
    items = []
    seen = set()

    def _query(days: int, sort_override: str, max_pages: int):
        since = today - timedelta(days=days)
        for page in range(1, max_pages + 1):
            r = requests.get(
                f"{sc.TMDB_API}/discover/{media_type}",
                params={
                    "api_key": tmdb_key,
                    "with_watch_providers": provider_ids,
                    "watch_region": watch_region,
                    f"{date_field}.gte": since.isoformat(),
                    f"{date_field}.lte": today.isoformat(),
                    "sort_by": sort_override,
                    "vote_count.gte": min_votes,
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
                raw_title = (
                    it.get("title") or it.get("original_title")
                    if media_type == "movie"
                    else it.get("name") or it.get("original_name")
                )
                raw_date = it.get("release_date") if media_type == "movie" else it.get("first_air_date")
                items.append(
                    {
                        "tmdbId": tid,
                        "type": "movie" if media_type == "movie" else "tv",
                        "title": raw_title or str(tid),
                        "year": (raw_date or "")[:4],
                        "overview": it.get("overview") or "",
                        "rating": it.get("vote_average") or 0,
                        "posterUrl": f"https://image.tmdb.org/t/p/w500{it['poster_path']}" if it.get("poster_path") else None,
                        "backdropUrl": f"https://image.tmdb.org/t/p/w1280{it['backdrop_path']}" if it.get("backdrop_path") else None,
                        "originCountries": it.get("origin_country") or [],
                        "originalLanguage": it.get("original_language") or "",
                    }
                )
                if len(items) >= max_items:
                    return

    # 1. First pass: last 365 days
    _query(recent_days, sort_by, max_pages=5)
    # 2. If fewer than 50 items, widen by +365 days (730d) keeping the same sort order
    if len(items) < 50:
        _query(recent_days + 365, sort_by, max_pages=5)
    # 3. If still fewer than 50 items, widen another +365 days (1095d)
    if len(items) < 50:
        _query(recent_days + 730, sort_by, max_pages=5)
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

    home_path = REPO_ROOT / "normal" / "home.json"
    home_data = json.loads(home_path.read_text(encoding="utf-8"))

    # Fetch Trending TV Shows from TMDB (/trending/tv/week) for Home fixed row #4
    trending_tv_raw = []
    seen_ttv = set()
    for page in range(1, 5):
        r = requests.get(
            f"{sc.TMDB_API}/trending/tv/week",
            params={"api_key": tmdb_key, "page": page},
            timeout=15,
        )
        if not r.ok:
            break
        for it in (r.json().get("results") or []):
            tid = it.get("id")
            if not tid or tid in seen_ttv:
                continue
            seen_ttv.add(tid)
            trending_tv_raw.append(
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

    row_dumps = [({"id": "tmdb-trending-tv-shows", "title": "Trending TV Shows"}, trending_tv_raw)]
    movie_meta_defs = []
    series_meta_defs = []

    for slug_key, name_es, name_en, provider_ids, min_votes in PLATFORMS:
        region = "US" if slug_key == "peacock" else "MX"
        # Movies
        m_id = f"movies-{slug_key}"
        m_raw = fetch_tmdb_provider(tmdb_key, "movie", provider_ids, min_votes=min_votes, max_items=100, watch_region=region)
        row_dumps.append(({"id": m_id, "title": f"{name_en} Movies"}, m_raw))
        movie_meta_defs.append((m_id, f"Películas de {name_es}", f"{name_en} Movies"))

        # Series
        s_id = f"series-{slug_key}"
        s_raw = fetch_tmdb_provider(tmdb_key, "tv", provider_ids, min_votes=min_votes, max_items=100, watch_region=region)
        row_dumps.append(({"id": s_id, "title": f"{name_en} Shows"}, s_raw))
        series_meta_defs.append((s_id, f"Series de {name_es}", f"{name_en} Shows"))

    movie_meta_defs_us = []
    series_meta_defs_us = []
    for slug_key, name_es, name_en, provider_ids, min_votes in PLATFORMS_US:
        m_id = f"movies-{slug_key}"
        m_raw = fetch_tmdb_provider(tmdb_key, "movie", provider_ids, min_votes=min_votes, max_items=100, watch_region="US")
        row_dumps.append(({"id": m_id, "title": f"{name_en} Movies"}, m_raw))
        movie_meta_defs_us.append((m_id, f"Películas de {name_es}", f"{name_en} Movies"))

        s_id = f"series-{slug_key}"
        s_raw = fetch_tmdb_provider(tmdb_key, "tv", provider_ids, min_votes=min_votes, max_items=100, watch_region="US")
        row_dumps.append(({"id": s_id, "title": f"{name_en} Shows"}, s_raw))
        series_meta_defs_us.append((s_id, f"Series de {name_es}", f"{name_en} Shows"))

    hydrated = sc.hydrate_rows(conn, tmdb_key, row_dumps, pool_size=100, workers=10)

    def write_tab(out_path: Path, lead_row: dict | None, meta_defs: list[tuple[str, str, str]]):
        out_rows = []
        if lead_row:
            out_rows.append(lead_row)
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
            out_rows.append(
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
        out_path.write_text(
            json.dumps({"rows": out_rows}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"Wrote {out_path.relative_to(REPO_ROOT)}: {len(out_rows)} fixed rows")

    # Inject Trending TV Shows into Home fixed rows right after github-latest-tvshow
    ttv_items = hydrated.get("tmdb-trending-tv-shows", [])
    if ttv_items:
        ttv_rel = "rows/tmdb-trending-tv-shows.json"
        (REPO_ROOT / ttv_rel).write_text(
            json.dumps({"items": ttv_items}, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        ttv_entry = {
            "id": "tmdb-trending-tv-shows",
            "file": ttv_rel,
            "title": "Series en Tendencia",
            "titleEn": "Trending TV Shows",
            "limit": 50,
            "poolSize": len(ttv_items),
            "itemRotation": "none",
            "refresh": "daily",
            "updatedAt": sc.now_iso(),
        }
        conn.execute(
            "INSERT OR REPLACE INTO row_titles (row_id, title_en, title_es, updated_at) VALUES (?, ?, ?, ?)",
            ("tmdb-trending-tv-shows", "Trending TV Shows", "Series en Tendencia", sc.now_iso()),
        )
        fixed_home = [r for r in (home_data.get("rows") or []) if r.get("id") != "tmdb-trending-tv-shows"]
        insert_idx = next((i + 1 for i, r in enumerate(fixed_home) if r.get("id") == "github-latest-tvshow"), len(fixed_home))
        fixed_home.insert(insert_idx, ttv_entry)
        home_data["rows"] = fixed_home
        home_path.write_text(json.dumps(home_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"Updated normal/home.json: added Series en Tendencia ({len(ttv_items)} items) after Últimas Series")

    write_tab(REPO_ROOT / "normal" / "movies.json", None, movie_meta_defs)
    write_tab(REPO_ROOT / "normal" / "series.json", None, series_meta_defs)
    write_tab(REPO_ROOT / "normal" / "movies_us.json", None, movie_meta_defs_us)
    write_tab(REPO_ROOT / "normal" / "series_us.json", None, series_meta_defs_us)

    # Also ensure kids/home.json has a rich rotating pool from kids/categories/*.json
    kids_home_path = REPO_ROOT / "kids" / "home.json"
    kids_cats_dir = REPO_ROOT / "kids" / "categories"
    if kids_home_path.exists() and kids_cats_dir.exists():
        kh = json.loads(kids_home_path.read_text(encoding="utf-8"))
        kh_fixed = kh.get("rows") or []
        seen_kids = {r.get("id") for r in kh_fixed}
        kids_pool = []
        for cf in sorted(kids_cats_dir.glob("*.json")):
            if cf.name == "index.json":
                continue
            cdata = json.loads(cf.read_text(encoding="utf-8"))
            for r in (cdata.get("rows") or []) + ((cdata.get("pool") or {}).get("rows") or []):
                rid = r.get("id")
                if rid and rid not in seen_kids:
                    seen_kids.add(rid)
                    kids_pool.append(r)
        if kids_pool:
            kh["pool"] = {"slots": min(14, len(kids_pool)), "periodHours": 24, "rows": kids_pool}
            kids_home_path.write_text(json.dumps(kh, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(f"Updated kids/home.json: {len(kh_fixed)} fixed + {len(kids_pool)} pool (slots={min(14, len(kids_pool))})")
    conn.commit()


if __name__ == "__main__":
    main()
