#!/usr/bin/env python3
"""
TiviStream Catalog v2 Seeder (SQLite-cached).

Fetches DebridStream public layouts & dumps, deduplicates unique (type, tmdb_id),
resolves tmdb_id -> imdb_id + bilingual ES/EN metadata via TMDB (reusing
mdblist-importer's library_filter.py), caches everything in a local SQLite DB,
and writes clean v2 layout + row JSON files in Nuvio-Echo's schema.

Usage:
  TMDB_API_KEY=... python3 tools/seed_catalog.py --pilot
  TMDB_API_KEY=... python3 tools/seed_catalog.py --all
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

REPO_ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = REPO_ROOT / ".cache"
DB_PATH = CACHE_DIR / "catalog_cache.sqlite"
IMPORTER_DIR = Path(os.environ.get("MDBLIST_IMPORTER_DIR", "/Users/ivn/Documents/mdblist-importer"))

if IMPORTER_DIR.exists() and str(IMPORTER_DIR) not in sys.path:
    sys.path.insert(0, str(IMPORTER_DIR))

try:
    import library_filter as lf
except ImportError:
    lf = None

DS_PUB_BASE = "https://raw.githubusercontent.com/lawdev-cmd/pub/refs/heads/main"
TMDB_API = "https://api.themoviedb.org/3"

# Initial Spanish translations for common DebridStream Home & Category titles.
# Editable later in SQLite (row_titles table) or from the Mac app.
DEFAULT_ES_TITLES = {
    "Latest Releases": "Últimos Estrenos",
    "Trending Movies": "Películas en Tendencia",
    "Latest TV Shows": "Últimas Series",
    "Survival": "Supervivencia",
    "Visually Pleasing": "Visualmente Impactantes",
    "Bingeworthy TV": "Series para Maratonear",
    "Action Sci-Fi & Fantasy": "Acción, Ciencia Ficción y Fantasía",
    "Movies from Europe": "Cine Europeo",
    "Oscar Winners: Best Picture": "Ganadoras del Óscar: Mejor Película",
    "Oscar Winners: Best Cinematography": "Ganadoras del Óscar: Mejor Fotografía",
    "Quirky Indies": "Cine Independiente",
    "Survival Thrillers": "Suspenso de Supervivencia",
    "Zero Gravity Watchlist": "Viajes Espaciales",
    "Dark Films": "Cine Oscuro",
    "Nostalgia": "Nostalgia 90s y 2000s",
    "Top Rated Crime Films": "Mejor Cine de Crimen",
    "Mystery Thrillers": "Thrillers de Misterio",
    "Laughs & Laughter": "Para Morirse de Risa",
    "Family Favorites": "Favoritas en Familia",
    "Old But Fresh": "Clásicos de los 2000",
    "90s Classics": "Clásicos de los 90",
    "Cult Classics": "Clásicos de Culto",
    "Crazy Plot Twists": "Giros Inesperados",
    "Survival Movies": "Películas de Supervivencia",
    "Comfort Movies": "Para Ver y Relajarse",
    "Revenge Movies": "Historias de Venganza",
    "Conspiracy Theories": "Teorías de Conspiración",
    "Top Bank Robbery": "Robos y Atracos",
    "Vacations Gone Wrong": "Vacaciones que Salieron Mal",
    "Watch More Than Once": "Para Ver Más de Una Vez",
    "Romantic Comedies": "Comedias Románticas",
    "Need a Good Laugh?": "¿Necesitas Reírte?",
    "Action": "Acción",
    "Comedy": "Comedia",
    "Drama": "Drama",
    "Horror": "Terror",
    "Thriller": "Suspenso",
    "Sci-Fi": "Ciencia Ficción",
    "Romance": "Romance",
    "Animation": "Animación",
    "Crime": "Crimen",
    "Documentary": "Documentales",
    "Family": "Familia",
    "Fantasy": "Fantasía",
    "Adventure": "Aventura",
    "Mystery": "Misterio",
    "War": "Bélicas",
    "Western": "Western",
    "History": "Historia",
    "Music": "Música",
}

LIVE_ROW_IDS = {
    "trakt-latest-movie-releases",
    "trakt-s-trending-movies",
    "github-latest-tvshow",
}

# Re-query TMDB for cached titles missing artwork/Spanish metadata after a cooldown
LOGO_RETRY_HOURS = 24
RECENT_ES_RETRY_HOURS = 72


def _parse_iso_utc(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except Exception:
        return None


def _needs_metadata_refresh(meta: dict, updated_at: str | None, raw: dict, now_dt: datetime) -> bool:
    """Returns True if a cached TMDB entry should be re-fetched for newly added logos or ES metadata."""
    has_logo = bool(meta.get("logo") or meta.get("logo_en"))
    has_es_desc = bool(meta.get("description"))
    only_en_logo = bool(meta.get("logo") and meta.get("logo") == meta.get("logo_en"))

    checked_dt = _parse_iso_utc(meta.get("_tmdb_checked_at") or updated_at)
    elapsed_hours = ((now_dt - checked_dt).total_seconds() / 3600.0) if checked_dt else 9999.0

    # 1. Missing any logo at all -> retry every 24h
    if not has_logo:
        return elapsed_hours >= LOGO_RETRY_HOURS

    # 2. Recent releases missing Spanish logo (still using EN fallback) or Spanish synopsis -> retry every 72h
    if not has_es_desc or only_en_logo:
        year_val = raw.get("year")
        try:
            year_int = int(str(year_val)[:4]) if year_val else None
        except Exception:
            year_int = None
        if year_int and year_int >= now_dt.year - 1:
            return elapsed_hours >= RECENT_ES_RETRY_HOURS

    return False


def slugify(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "row"


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def init_db() -> sqlite3.Connection:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS tmdb_cache (
            media_type TEXT NOT NULL,
            tmdb_id INTEGER NOT NULL,
            imdb_id TEXT,
            meta_json TEXT,
            updated_at TEXT,
            PRIMARY KEY (media_type, tmdb_id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS row_titles (
            row_id TEXT PRIMARY KEY,
            title_en TEXT NOT NULL,
            title_es TEXT NOT NULL,
            updated_at TEXT
        )
        """
    )
    # One-time cleanup: evict any cached series that missed ES metadata (had "description": null from old 'series' vs 'tv' bug)
    conn.execute(
        "DELETE FROM tmdb_cache WHERE media_type = 'series' "
        "AND (meta_json IS NULL OR meta_json LIKE '%\"description\": null%' OR meta_json NOT LIKE '%\"description\"%')"
    )
    conn.commit()
    return conn


def get_or_save_title_es(conn: sqlite3.Connection, row_id: str, title_en: str) -> str:
    cur = conn.execute("SELECT title_es FROM row_titles WHERE row_id = ?", (row_id,))
    row = cur.fetchone()
    if row and row[0]:
        return row[0]
    title_es = DEFAULT_ES_TITLES.get(title_en, title_en)
    conn.execute(
        "INSERT OR REPLACE INTO row_titles (row_id, title_en, title_es, updated_at) VALUES (?, ?, ?, ?)",
        (row_id, title_en, title_es, now_iso()),
    )
    conn.commit()
    return title_es


def fetch_json(session: requests.Session, url: str, timeout: int = 20) -> Any:
    resp = session.get(url, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def fetch_tmdb_credits_and_seasons(tmdb_key: str, tmdb_type: str, tmdb_id: int) -> dict[str, Any]:
    """Fetches top 3 cast names, 1-2 directors/creators, and (for TV) number_of_seasons in 1 TMDB call."""
    out: dict[str, Any] = {}
    if not tmdb_key:
        return out
    try:
        r = requests.get(
            f"{TMDB_API}/{tmdb_type}/{tmdb_id}",
            params={"api_key": tmdb_key, "append_to_response": "credits"},
            timeout=15,
        )
        if not r.ok:
            return out
        data = r.json()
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


def resolve_tmdb_item(
    tmdb_key: str,
    media_type: str,
    tmdb_id: int,
    fallback_title: str,
    fallback_imdb: str | None,
    origin_countries: list[str] | None,
    original_language: str | None,
) -> tuple[str | None, dict]:
    """Resolves imdb_id via TMDB external_ids and bilingual metadata via library_filter."""
    tmdb_type = "movie" if media_type == "movie" else "tv"
    imdb_id = fallback_imdb if (fallback_imdb and str(fallback_imdb).startswith("tt")) else None

    if not imdb_id:
        try:
            r = requests.get(
                f"{TMDB_API}/{tmdb_type}/{tmdb_id}/external_ids",
                params={"api_key": tmdb_key},
                timeout=15,
            )
            if r.ok:
                ext = r.json()
                cand = ext.get("imdb_id")
                if cand and str(cand).startswith("tt"):
                    imdb_id = str(cand)
        except Exception:
            pass

    meta: dict[str, Any] = {}
    if lf is not None:
        try:
            cache: dict = {}
            raw_meta = lf._tmdb_es_metadata(tmdb_key, tmdb_id, tmdb_type, cache, fallback_title)
            if isinstance(raw_meta, dict):
                meta.update(raw_meta)
        except Exception:
            pass

    # Fetch official Spanish (Mexico) title & full non-truncated overviews (avoiding 320-char cutoffs)
    if tmdb_key:
        need_title_es = not meta.get("title_es")
        need_desc_es = not meta.get("description") or len(meta.get("description") or "") == 320
        need_desc_en = not meta.get("description_en") or len(meta.get("description_en") or "") == 320

        if need_title_es or need_desc_es:
            try:
                r_mx = requests.get(
                    f"{TMDB_API}/{tmdb_type}/{tmdb_id}",
                    params={"api_key": tmdb_key, "language": "es-MX"},
                    timeout=12,
                )
                if r_mx.ok:
                    d_mx = r_mx.json()
                    if need_title_es:
                        t_mx = (d_mx.get("title") if tmdb_type == "movie" else d_mx.get("name") or "").strip()
                        orig_mx = (d_mx.get("original_title") if tmdb_type == "movie" else d_mx.get("original_name") or "").strip()
                        orig_lang_mx = (d_mx.get("original_language") or "").strip().lower()
                        if t_mx and not (orig_mx and t_mx.lower() == orig_mx.lower() and orig_lang_mx and orig_lang_mx != "es"):
                            meta["title_es"] = t_mx
                    if need_desc_es:
                        ov_mx = (d_mx.get("overview") or "").strip()
                        if ov_mx:
                            meta["description"] = ov_mx
                            need_desc_es = False
            except Exception:
                pass

        if need_desc_es:
            try:
                r_es = requests.get(
                    f"{TMDB_API}/{tmdb_type}/{tmdb_id}",
                    params={"api_key": tmdb_key, "language": "es-ES"},
                    timeout=12,
                )
                if r_es.ok:
                    d_es = r_es.json()
                    ov = (d_es.get("overview") or "").strip()
                    if ov:
                        meta["description"] = ov
            except Exception:
                pass

        if need_desc_en:
            try:
                r_en = requests.get(
                    f"{TMDB_API}/{tmdb_type}/{tmdb_id}",
                    params={"api_key": tmdb_key, "language": "en-US"},
                    timeout=12,
                )
                if r_en.ok:
                    d_en = r_en.json()
                    ov_en = (d_en.get("overview") or "").strip()
                    if ov_en:
                        meta["description_en"] = ov_en
            except Exception:
                pass

    extra = fetch_tmdb_credits_and_seasons(tmdb_key, tmdb_type, tmdb_id)
    if extra:
        meta.update(extra)

    if origin_countries:
        meta["origin_countries"] = origin_countries
    if original_language:
        meta["original_language"] = original_language

    return imdb_id, meta


def build_nuvio_item(raw: dict, imdb_id: str, meta: dict) -> dict:
    raw_type = (raw.get("type") or "movie").lower()
    stremio_type = "series" if raw_type in ("tv", "show", "series") else "movie"
    year_val = raw.get("year")
    try:
        year_int = int(str(year_val)[:4]) if year_val else None
    except Exception:
        year_int = None

    en_title = (raw.get("title") or imdb_id).strip()
    out: dict[str, Any] = {
        "id": imdb_id,
        "type": stremio_type,
        "title": en_title,
    }
    title_es = (meta.get("title_es") or "").strip()
    if title_es and title_es.lower() != en_title.lower():
        out["title_es"] = title_es
    if year_int:
        out["year"] = year_int
    if raw.get("tmdbId"):
        out["tmdb_id"] = int(raw["tmdbId"])

    # Bilingual & rich fields from TMDB cache, falling back to DebridStream dump where sensible
    for field in (
        "alt_titles",
        "poster",
        "background",
        "logo",
        "description",
        "description_en",
        "genres",
        "genres_en",
        "runtime",
        "rating",
        "rt_score",
        "rt_audience",
        "imdb_rating",
        "age_rating_us",
        "original_language",
        "cast",
        "director",
        "seasons",
    ):
        if field == "runtime" and stremio_type == "series":
            continue
        val = meta.get(field)
        if val:
            out[field] = val

    if meta.get("logo_en") and meta.get("logo_en") != meta.get("logo"):
        out["logo_en"] = meta["logo_en"]

    # Fallbacks from DebridStream dump if TMDB didn't return them
    if not out.get("poster") and raw.get("posterUrl"):
        out["poster"] = raw["posterUrl"]
    if not out.get("background") and raw.get("backdropUrl"):
        out["background"] = raw["backdropUrl"]
    if not out.get("logo") and raw.get("logoUrl"):
        out["logo"] = raw["logoUrl"]
    if not out.get("description_en") and raw.get("overview"):
        out["description_en"] = raw["overview"]
    if not out.get("rating") and raw.get("rating"):
        out["rating"] = raw["rating"]
    if stremio_type != "series" and not out.get("runtime") and raw.get("runTimeMinutes"):
        out["runtime"] = f"{raw['runTimeMinutes']} min"
    if not out.get("original_language") and raw.get("originalLanguage"):
        out["original_language"] = raw["originalLanguage"]

    return out


def hydrate_rows(
    conn: sqlite3.Connection,
    tmdb_key: str,
    row_dumps: list[tuple[dict, list[dict]]],
    pool_size: int,
    workers: int,
) -> dict[str, list[dict]]:
    """Deduplicates all (type, tmdb_id) across rows, fetches missing from TMDB, returns hydrated rows."""
    # 1. Collect unique items needed
    needed: dict[tuple[str, int], dict] = {}
    for _, items in row_dumps:
        for raw in items[:pool_size]:
            tid = raw.get("tmdbId")
            if not tid:
                continue
            raw_type = (raw.get("type") or "movie").lower()
            mtype = "series" if raw_type in ("tv", "show", "series") else "movie"
            key = (mtype, int(tid))
            if key not in needed:
                needed[key] = raw

    # 2. Check SQLite cache
    cached: dict[tuple[str, int], tuple[str | None, dict]] = {}
    cached_updated: dict[tuple[str, int], str | None] = {}
    cur = conn.execute("SELECT media_type, tmdb_id, imdb_id, meta_json, updated_at FROM tmdb_cache")
    for mtype, tid, imdb_id, meta_json, updated_at in cur.fetchall():
        key = (mtype, int(tid))
        cached[key] = (imdb_id, json.loads(meta_json) if meta_json else {})
        cached_updated[key] = updated_at

    now_dt = datetime.now(timezone.utc)
    missing = [k for k in needed if k not in cached]
    refresh = [
        k for k in needed
        if k in cached and _needs_metadata_refresh(cached[k][1], cached_updated.get(k), needed[k], now_dt)
    ]
    to_fetch = missing + refresh
    print(
        f"Unique titles needed: {len(needed)} | Cached: {len(needed) - len(missing)} | "
        f"New: {len(missing)} | Refreshing missing logo/ES: {len(refresh)}"
    )

    # 3. Fetch missing + stale/incomplete items in parallel
    if to_fetch and tmdb_key:
        lock = threading.Lock()
        done_count = 0

        def work(key: tuple[str, int]):
            mtype, tid = key
            raw = needed[key]
            existing_imdb = cached[key][0] if key in cached else None
            imdb_id, meta = resolve_tmdb_item(
                tmdb_key=tmdb_key,
                media_type=mtype,
                tmdb_id=tid,
                fallback_title=raw.get("title") or str(tid),
                fallback_imdb=existing_imdb or raw.get("imdbId"),
                origin_countries=raw.get("originCountries"),
                original_language=raw.get("originalLanguage"),
            )
            return key, imdb_id, meta

        with ThreadPoolExecutor(max_workers=workers) as ex:
            futures = [ex.submit(work, k) for k in to_fetch]
            batch = []
            for fut in as_completed(futures):
                key, new_imdb_id, new_meta = fut.result()
                checked_ts = now_iso()
                if key in cached:
                    old_imdb_id, old_meta = cached[key]
                    imdb_id = new_imdb_id or old_imdb_id
                    meta = dict(old_meta)
                    for mk, mv in new_meta.items():
                        if mv not in (None, "", []):
                            meta[mk] = mv
                else:
                    imdb_id = new_imdb_id
                    meta = dict(new_meta)
                meta["_tmdb_checked_at"] = checked_ts
                cached[key] = (imdb_id, meta)
                batch.append((key[0], key[1], imdb_id, json.dumps(meta, ensure_ascii=False), checked_ts))
                done_count += 1
                if len(batch) >= 50 or done_count == len(to_fetch):
                    with lock:
                        conn.executemany(
                            "INSERT OR REPLACE INTO tmdb_cache (media_type, tmdb_id, imdb_id, meta_json, updated_at) VALUES (?, ?, ?, ?, ?)",
                            batch,
                        )
                        conn.commit()
                        batch.clear()
                    if done_count % 200 == 0 or done_count == len(to_fetch):
                        print(f"  TMDB hydrated: {done_count}/{len(to_fetch)}")
    elif to_fetch and not tmdb_key:
        print("WARNING: TMDB_API_KEY not set — skipping TMDB hydration for missing items.")

    # 4. Build final hydrated item lists per row
    hydrated_by_slug: dict[str, list[dict]] = {}
    for row_def, items in row_dumps:
        slug = slugify(row_def["id"])
        out_items = []
        seen_ids = set()
        for raw in items[:pool_size]:
            tid = raw.get("tmdbId")
            if not tid:
                continue
            raw_type = (raw.get("type") or "movie").lower()
            mtype = "series" if raw_type in ("tv", "show", "series") else "movie"
            imdb_id, meta = cached.get((mtype, int(tid)), (raw.get("imdbId"), {}))
            if not imdb_id or imdb_id in seen_ids:
                continue
            seen_ids.add(imdb_id)
            out_items.append(build_nuvio_item(raw, imdb_id, meta))
        hydrated_by_slug[slug] = out_items

    return hydrated_by_slug


def process_layout(
    session: requests.Session,
    conn: sqlite3.Connection,
    tmdb_key: str,
    ds_rows: list[dict],
    out_layout_path: Path,
    pool_size: int,
    workers: int,
    max_rows: int | None = None,
) -> int:
    """Downloads githubRaw dumps for a layout, hydrates items, writes row JSONs and layout JSON."""
    raw_rows = [r for r in ds_rows if r.get("catalogType") == "githubRaw" and r.get("url")]
    if max_rows is not None:
        raw_rows = raw_rows[:max_rows]

    print(f"\nProcessing layout -> {out_layout_path.relative_to(REPO_ROOT)} ({len(raw_rows)} rows)")
    row_dumps: list[tuple[dict, list[dict]]] = []
    for r in raw_rows:
        try:
            items = fetch_json(session, r["url"])
            if isinstance(items, list) and items:
                row_dumps.append((r, items))
        except Exception as e:
            print(f"  Skip {r.get('id')}: {e}")

    hydrated = hydrate_rows(conn, tmdb_key, row_dumps, pool_size=pool_size, workers=workers)

    rows_dir = REPO_ROOT / "rows"
    rows_dir.mkdir(parents=True, exist_ok=True)
    out_layout_path.parent.mkdir(parents=True, exist_ok=True)

    pinned_entries = []
    pool_entries = []
    for r, _ in row_dumps:
        rid = r["id"]
        slug = slugify(rid)
        items = hydrated.get(slug, [])
        if not items:
            continue

        row_rel_path = f"rows/{slug}.json"
        (REPO_ROOT / row_rel_path).write_text(
            json.dumps({"items": items}, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )

        is_live = rid in LIVE_ROW_IDS or (r.get("traktSortBy") or "").lower() != "random"
        title_en = r.get("title") or rid
        title_es = get_or_save_title_es(conn, rid, title_en)

        entry = {
            "id": rid,
            "file": row_rel_path,
            "title": title_es,
            "titleEn": title_en,
            "limit": 50 if rid in LIVE_ROW_IDS else 35,
            "poolSize": len(items),
            "itemRotation": "none" if rid in LIVE_ROW_IDS else "daily",
            "refresh": "daily" if rid in LIVE_ROW_IDS else "manual",
            "sourceUrl": r["url"],
            "updatedAt": now_iso(),
        }
        if is_live:
            pinned_entries.append(entry)
        else:
            pool_entries.append(entry)

    is_home = out_layout_path.name == "home.json"
    default_slots = 21 if is_home else 19
    payload: dict[str, Any] = {"rows": pinned_entries}
    if pool_entries:
        payload["pool"] = {
            "slots": min(default_slots, len(pool_entries)),
            "periodHours": 24,
            "rows": pool_entries,
        }

    out_layout_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    total_written = len(pinned_entries) + len(pool_entries)
    print(f"  Wrote {len(pinned_entries)} fixed + {len(pool_entries)} pool rows to {out_layout_path.relative_to(REPO_ROOT)}")
    return total_written


def run_seed(
    tmdb_key: str,
    targets: set[str],
    pool_size: int = 120,
    workers: int = 10,
    pilot: bool = False,
    max_home_rows: int | None = None,
    log_fn=print,
):
    conn = init_db()
    session = requests.Session()
    session.headers.update({"User-Agent": "TiviStream-Catalog-Seeder/2.0"})

    # 1. Normal Home
    if "home" in targets:
        log_fn("==> Descargando normal/home.json...")
        home_ds = fetch_json(session, f"{DS_PUB_BASE}/home.json")
        process_layout(
            session,
            conn,
            tmdb_key,
            home_ds,
            REPO_ROOT / "normal" / "home.json",
            pool_size=pool_size,
            workers=workers,
            max_rows=max_home_rows,
        )

    # 2. Normal Categories (21 genres)
    if "normal_categories" in targets:
        log_fn("==> Descargando normal/categories...")
        cat_index_ds = fetch_json(session, f"{DS_PUB_BASE}/newCollection/normal/index.json")
        target_cats = (
            [c for c in cat_index_ds if c.get("file") in ("action.json", "comedy.json")]
            if pilot
            else cat_index_ds
        )
        cat_index_out = []
        for cat in target_cats:
            cfile = cat["file"]
            cid = slugify(cat.get("label") or cfile.replace(".json", ""))
            label_en = cat.get("label") or cid
            label_es = get_or_save_title_es(conn, f"cat:{cid}", label_en)
            ds_cat_rows = fetch_json(session, f"{DS_PUB_BASE}/newCollection/normal/{cfile}")
            count = process_layout(
                session,
                conn,
                tmdb_key,
                ds_cat_rows,
                REPO_ROOT / "normal" / "categories" / f"{cid}.json",
                pool_size=pool_size,
                workers=workers,
                max_rows=10 if pilot else None,
            )
            if count > 0:
                cat_index_out.append(
                    {
                        "id": cid,
                        "file": f"normal/categories/{cid}.json",
                        "title": label_es,
                        "titleEn": label_en,
                    }
                )
        (REPO_ROOT / "normal" / "categories" / "index.json").write_text(
            json.dumps({"categories": cat_index_out}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    # 3. Kids Home
    if "kids_home" in targets:
        log_fn("==> Descargando kids/home.json...")
        try:
            kids_home_ds = fetch_json(session, f"{DS_PUB_BASE}/home-kids.json")
            process_layout(
                session,
                conn,
                tmdb_key,
                kids_home_ds,
                REPO_ROOT / "kids" / "home.json",
                pool_size=pool_size,
                workers=workers,
            )
        except Exception as e:
            log_fn(f"  Error en kids/home.json: {e}")

    # 4. Kids Categories (17 genres)
    if "kids_categories" in targets:
        log_fn("==> Descargando kids/categories...")
        try:
            kids_cat_ds = fetch_json(session, f"{DS_PUB_BASE}/newCollection/kids/index.json")
            kids_cat_out = []
            for cat in kids_cat_ds:
                cfile = cat["file"]
                cid = slugify(cat.get("label") or cfile.replace(".json", ""))
                label_en = cat.get("label") or cid
                label_es = get_or_save_title_es(conn, f"kids_cat:{cid}", label_en)
                ds_cat_rows = fetch_json(session, f"{DS_PUB_BASE}/newCollection/kids/{cfile}")
                count = process_layout(
                    session,
                    conn,
                    tmdb_key,
                    ds_cat_rows,
                    REPO_ROOT / "kids" / "categories" / f"{cid}.json",
                    pool_size=pool_size,
                    workers=workers,
                )
                if count > 0:
                    kids_cat_out.append(
                        {
                            "id": cid,
                            "file": f"kids/categories/{cid}.json",
                            "title": label_es,
                            "titleEn": label_en,
                        }
                    )
            (REPO_ROOT / "kids" / "categories").mkdir(parents=True, exist_ok=True)
            (REPO_ROOT / "kids" / "categories" / "index.json").write_text(
                json.dumps({"categories": kids_cat_out}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        except Exception as e:
            log_fn(f"  Error en kids/categories: {e}")

    # Update root index.json timestamp
    idx_path = REPO_ROOT / "index.json"
    idx = json.loads(idx_path.read_text(encoding="utf-8"))
    idx["updatedAt"] = now_iso()
    idx_path.write_text(json.dumps(idx, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    log_fn("==> ¡Listo!")


def main():
    parser = argparse.ArgumentParser(description="Seed tivistream-catalog v2 from DebridStream public lists.")
    parser.add_argument("--pilot", action="store_true", help="Seed normal/home.json + 2 categories (action, comedy)")
    parser.add_argument("--all", action="store_true", help="Seed normal home, normal categories, kids home, kids categories")
    parser.add_argument("--targets", default="", help="Comma-separated: home,normal_categories,kids_home,kids_categories")
    parser.add_argument("--max-home-rows", type=int, default=None, help="Optional cap on home rows for quick test")
    parser.add_argument("--pool-size", type=int, default=120, help="Max items stored per row JSON (default: 120)")
    parser.add_argument("--workers", type=int, default=10, help="Concurrent TMDB workers (default: 10)")
    args = parser.parse_args()

    tmdb_key = os.environ.get("TMDB_API_KEY", "").strip()
    if args.targets:
        targets = {t.strip() for t in args.targets.split(",") if t.strip()}
    elif args.all:
        targets = {"home", "normal_categories", "kids_home", "kids_categories"}
    else:
        targets = {"home", "normal_categories"}

    run_seed(
        tmdb_key=tmdb_key,
        targets=targets,
        pool_size=args.pool_size,
        workers=args.workers,
        pilot=args.pilot,
        max_home_rows=args.max_home_rows,
    )


if __name__ == "__main__":
    main()
