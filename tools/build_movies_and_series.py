#!/usr/bin/env python3
"""
Builds:
1. normal/movies.json, normal/series.json, normal/movies_us.json, normal/series_us.json
   driven by the editable `normal/tabs_config.json`.
2. normal/tmdb-filters/movies/{index.json,<platform>.json}
   and normal/tmdb-filters/series/{index.json,<platform>.json}
   (lazy-loaded platform hubs for the "Filtros TMDB" dropdown in Películas & Series).
3. Supports row sources:
   - `tmdb`: TMDB Discover (providerIds, watchRegion, sortBy, recentDays, minVotes, genres,
     withoutGenres, originCountry, originalLanguage) or custom `endpoint` (e.g. trending/movie/week)
   - `mdblist`: Any MDBList JSON URL (`url`) with optional `MDBLIST_API_KEY`
   - `trakt`: Any Trakt JSON/API URL (`url`) with optional `TRAKT_CLIENT_ID`
   - `githubRaw`: Any raw JSON array URL (`url`)
   - `existingRow`: Reuses an already generated `rows/<id>.json` without re-fetching
All items hydrated with bilingual ES/EN metadata & cached in SQLite.
"""
import argparse
import json
import os
import re
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOLS_DIR.parent
TABS_CONFIG_PATH = REPO_ROOT / "normal" / "tabs_config.json"
sys.path.insert(0, str(TOOLS_DIR))

try:
    import requests
except ImportError:
    requests = None  # type: ignore

try:
    import seed_catalog as sc
except ImportError:
    sc = None  # type: ignore


def _slugify(text: str) -> str:
    if sc is not None:
        return sc.slugify(text)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "row"


def _now_iso() -> str:
    if sc is not None:
        return sc.now_iso()
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _detect_tmdb_key() -> str:
    tmdb_key = os.environ.get("TMDB_API_KEY", "").strip()
    if tmdb_key:
        return tmdb_key
    local_props = Path("/Users/ivn/Developer/Nuvio-Echo/local.properties")
    if local_props.exists():
        for line in local_props.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.strip().startswith("TMDB_API_KEY="):
                return line.split("=", 1)[1].strip()
    return ""


def _detect_mdblist_key() -> str:
    env_key = os.environ.get("MDBLIST_API_KEY", "").strip()
    if env_key:
        return env_key
    try:
        import backfill_ratings as br
        return br.detect_default_mdblist_key()
    except Exception:
        return ""


def _detect_trakt_client_id() -> str:
    env_key = os.environ.get("TRAKT_CLIENT_ID", "").strip()
    if env_key:
        return env_key
    key_file = REPO_ROOT / ".cache" / "trakt_client_id.txt"
    if key_file.exists():
        return key_file.read_text(encoding="utf-8").strip()
    return ""


def _tmdb_result_to_raw(it: dict, media_type: str) -> dict | None:
    tid = it.get("id")
    if not tid:
        return None
    is_movie = media_type == "movie"
    raw_title = (
        it.get("title") or it.get("original_title")
        if is_movie
        else it.get("name") or it.get("original_name")
    )
    raw_date = it.get("release_date") if is_movie else it.get("first_air_date")
    return {
        "tmdbId": int(tid),
        "type": "movie" if is_movie else "tv",
        "title": raw_title or str(tid),
        "year": (raw_date or "")[:4],
        "overview": it.get("overview") or "",
        "rating": it.get("vote_average") or 0,
        "posterUrl": f"https://image.tmdb.org/t/p/w500{it['poster_path']}" if it.get("poster_path") else None,
        "backdropUrl": f"https://image.tmdb.org/t/p/w1280{it['backdrop_path']}" if it.get("backdrop_path") else None,
        "originCountries": it.get("origin_country") or [],
        "originalLanguage": it.get("original_language") or "",
    }


def fetch_tmdb_row(tmdb_key: str, row_cfg: dict, max_items: int = 100) -> list[dict]:
    """Fetches a TMDB Discover or custom endpoint row defined in `tabs_config.json`."""
    media_type = "tv" if str(row_cfg.get("mediaType") or "movie").lower() in ("tv", "series", "show") else "movie"
    endpoint = str(row_cfg.get("endpoint") or "").strip()
    items: list[dict] = []
    seen: set[int] = set()

    if endpoint:
        for page in range(1, 6):
            r = requests.get(
                f"{sc.TMDB_API}/{endpoint.lstrip('/')}",
                params={"api_key": tmdb_key, "page": page},
                timeout=15,
            )
            if not r.ok:
                break
            results = r.json().get("results") or []
            if not results:
                break
            for it in results:
                inferred_type = it.get("media_type") or media_type
                mtype = "tv" if str(inferred_type).lower() in ("tv", "series", "show") else "movie"
                raw = _tmdb_result_to_raw(it, mtype)
                if not raw or raw["tmdbId"] in seen:
                    continue
                seen.add(raw["tmdbId"])
                items.append(raw)
                if len(items) >= max_items:
                    return items
        return items

    today = datetime.now(timezone.utc).date()
    date_field = "primary_release_date" if media_type == "movie" else "air_date"
    default_sort = "primary_release_date.desc" if media_type == "movie" else "first_air_date.desc"
    sort_by = str(row_cfg.get("sortBy") or default_sort).strip()
    min_votes = int(row_cfg.get("minVotes") if row_cfg.get("minVotes") is not None else 10)
    max_votes = row_cfg.get("maxVotes")
    min_rating = row_cfg.get("minRating")
    min_runtime = row_cfg.get("minRuntime")
    max_runtime = row_cfg.get("maxRuntime")
    min_year = row_cfg.get("minYear")
    max_year = row_cfg.get("maxYear")
    networks = str(row_cfg.get("networks") or "").strip()
    tv_type = str(row_cfg.get("tvType") or "").strip()
    tv_status = str(row_cfg.get("tvStatus") or "").strip()
    recent_days = row_cfg.get("recentDays")
    provider_ids = str(row_cfg.get("providerIds") or "").strip()
    watch_region = str(row_cfg.get("watchRegion") or "MX").strip()
    genres = str(row_cfg.get("genres") or "").strip()
    without_genres = str(row_cfg.get("withoutGenres") or "").strip()
    origin_country = str(row_cfg.get("originCountry") or "").strip()
    original_language = str(row_cfg.get("originalLanguage") or "").strip()

    def _query(days: int | None, max_pages: int = 5):
        for page in range(1, max_pages + 1):
            params: dict[str, Any] = {
                "api_key": tmdb_key,
                "sort_by": sort_by,
                "vote_count.gte": min_votes,
                "page": page,
            }
            if max_votes is not None:
                params["vote_count.lte"] = int(max_votes)
            if min_rating is not None:
                params["vote_average.gte"] = float(min_rating)
            if min_runtime is not None and media_type == "movie":
                params["with_runtime.gte"] = int(min_runtime)
            if max_runtime is not None and media_type == "movie":
                params["with_runtime.lte"] = int(max_runtime)
            if networks and media_type == "tv":
                params["with_networks"] = networks
            if tv_type and media_type == "tv":
                params["with_type"] = tv_type
            if tv_status and media_type == "tv":
                params["with_status"] = tv_status
            if provider_ids:
                params["with_watch_providers"] = provider_ids
                params["watch_region"] = watch_region
            if days is not None:
                since = today - timedelta(days=days)
                params[f"{date_field}.gte"] = since.isoformat()
                params[f"{date_field}.lte"] = today.isoformat()
            else:
                year_field = "primary_release_date" if media_type == "movie" else "first_air_date"
                if min_year is not None:
                    params[f"{year_field}.gte"] = f"{int(min_year)}-01-01"
                if max_year is not None:
                    params[f"{year_field}.lte"] = f"{int(max_year)}-12-31"
            if genres:
                params["with_genres"] = genres
            if without_genres:
                params["without_genres"] = without_genres
            if origin_country:
                params["with_origin_country"] = origin_country
            if original_language:
                params["with_original_language"] = original_language

            r = requests.get(f"{sc.TMDB_API}/discover/{media_type}", params=params, timeout=15)
            if not r.ok:
                break
            results = r.json().get("results") or []
            if not results:
                break
            for it in results:
                raw = _tmdb_result_to_raw(it, media_type)
                if not raw or raw["tmdbId"] in seen:
                    continue
                seen.add(raw["tmdbId"])
                items.append(raw)
                if len(items) >= max_items:
                    return

    if recent_days is not None:
        base_days = int(recent_days)
        _query(base_days, max_pages=5)
        if len(items) < 50:
            _query(base_days + 365, max_pages=5)
        if len(items) < 50:
            _query(base_days + 730, max_pages=5)
    else:
        _query(None, max_pages=5)
    return items


def fetch_mdblist_row(row_cfg: dict, mdblist_key: str, max_items: int = 100) -> list[dict]:
    """Fetches an MDBList JSON list from `url` (passing `apikey` if provided and not already in URL)."""
    url = str(row_cfg.get("url") or "").strip()
    if not url:
        return []
    params: dict[str, Any] = {}
    if mdblist_key and "apikey=" not in url and "/api." in url:
        params["apikey"] = mdblist_key

    try:
        r = requests.get(url, params=params, timeout=20, headers={"User-Agent": "TiviStream-Catalog/2.0"})
        if not r.ok:
            print(f"  WARN MDBList {row_cfg.get('id')}: HTTP {r.status_code}")
            return []
        payload = r.json()
    except Exception as e:
        print(f"  WARN MDBList {row_cfg.get('id')}: {e}")
        return []

    raw_list: list[dict] = []
    if isinstance(payload, list):
        raw_list = payload
    elif isinstance(payload, dict):
        raw_list = list(payload.get("movies") or []) + list(payload.get("shows") or []) + list(payload.get("items") or [])

    want_type = str(row_cfg.get("mediaType") or "").lower().strip()
    out: list[dict] = []
    seen: set[int] = set()
    for it in raw_list:
        tid = it.get("id") or it.get("tmdb_id") or it.get("tmdbId")
        if not tid:
            continue
        try:
            tid_int = int(tid)
        except Exception:
            continue
        if tid_int in seen:
            continue
        mtype_raw = str(it.get("mediatype") or it.get("type") or want_type or "movie").lower()
        mtype = "tv" if mtype_raw in ("show", "series", "tv") else "movie"
        if want_type and ((want_type == "movie" and mtype != "movie") or (want_type in ("tv", "series") and mtype != "tv")):
            continue
        seen.add(tid_int)
        imdb_id = it.get("imdb_id") or it.get("imdbId")
        out.append(
            {
                "tmdbId": tid_int,
                "imdbId": imdb_id if (imdb_id and str(imdb_id).startswith("tt")) else None,
                "type": mtype,
                "title": it.get("title") or it.get("name") or str(tid_int),
                "year": str(it.get("release_year") or it.get("year") or "")[:4],
                "rating": it.get("score") or it.get("rating") or 0,
            }
        )
        if len(out) >= max_items:
            break
    return out


def fetch_trakt_row(row_cfg: dict, trakt_client_id: str, max_items: int = 100) -> list[dict]:
    """Fetches a Trakt API or public JSON list from `url` (sending Trakt headers when `trakt_client_id` is set)."""
    url = str(row_cfg.get("url") or "").strip()
    if not url:
        return []
    headers = {"User-Agent": "TiviStream-Catalog/2.0", "Content-Type": "application/json"}
    if trakt_client_id:
        headers["trakt-api-version"] = "2"
        headers["trakt-api-key"] = trakt_client_id

    try:
        r = requests.get(url, headers=headers, params={"limit": max_items}, timeout=20)
        if not r.ok:
            print(f"  WARN Trakt {row_cfg.get('id')}: HTTP {r.status_code}")
            return []
        payload = r.json()
    except Exception as e:
        print(f"  WARN Trakt {row_cfg.get('id')}: {e}")
        return []

    if not isinstance(payload, list):
        return []

    want_type = str(row_cfg.get("mediaType") or "").lower().strip()
    out: list[dict] = []
    seen: set[int] = set()
    for entry in payload:
        media = entry.get("movie") or entry.get("show") or entry
        is_show = "show" in entry or str(entry.get("type") or "").lower() in ("show", "series", "tv")
        mtype = "tv" if is_show else "movie"
        if want_type and ((want_type == "movie" and mtype != "movie") or (want_type in ("tv", "series") and mtype != "tv")):
            continue
        ids = media.get("ids") or {}
        tid = ids.get("tmdb") or media.get("tmdbId") or media.get("tmdb_id")
        if not tid:
            continue
        try:
            tid_int = int(tid)
        except Exception:
            continue
        if tid_int in seen:
            continue
        seen.add(tid_int)
        out.append(
            {
                "tmdbId": tid_int,
                "imdbId": ids.get("imdb") or media.get("imdbId"),
                "type": mtype,
                "title": media.get("title") or str(tid_int),
                "year": str(media.get("year") or "")[:4],
            }
        )
        if len(out) >= max_items:
            break
    return out


def fetch_github_raw_row(row_cfg: dict, max_items: int = 100) -> list[dict]:
    url = str(row_cfg.get("url") or "").strip()
    if not url:
        return []
    try:
        r = requests.get(url, timeout=20, headers={"User-Agent": "TiviStream-Catalog/2.0"})
        if not r.ok:
            print(f"  WARN githubRaw {row_cfg.get('id')}: HTTP {r.status_code}")
            return []
        data = r.json()
        return data[:max_items] if isinstance(data, list) else []
    except Exception as e:
        print(f"  WARN githubRaw {row_cfg.get('id')}: {e}")
        return []


def collect_row_source(
    row_cfg: dict,
    tmdb_key: str,
    mdblist_key: str,
    trakt_client_id: str,
    max_items: int = 100,
) -> list[dict] | None:
    """Returns raw item list to hydrate, or None when `source == 'existingRow'`."""
    source = str(row_cfg.get("source") or "tmdb").lower().strip()
    if source == "existingrow":
        return None
    if source == "mdblist":
        return fetch_mdblist_row(row_cfg, mdblist_key, max_items=max_items)
    if source == "trakt":
        return fetch_trakt_row(row_cfg, trakt_client_id, max_items=max_items)
    if source == "githubraw":
        return fetch_github_raw_row(row_cfg, max_items=max_items)
    return fetch_tmdb_row(tmdb_key, row_cfg, max_items=max_items)


def _row_meta_entry(conn, row_cfg: dict, hydrated: dict[str, list[dict]], scaffold_only: bool = False) -> dict | None:
    rid = str(row_cfg.get("id") or "").strip()
    if not rid:
        return None
    slug = _slugify(rid)
    rel = f"rows/{slug}.json"
    row_path = REPO_ROOT / rel
    title_es = str(row_cfg.get("title") or rid).strip()
    title_en = str(row_cfg.get("titleEn") or title_es).strip()
    limit = int(row_cfg.get("limit") or 40)
    rotation = str(row_cfg.get("itemRotation") or "none")
    style = row_cfg.get("style")

    source = str(row_cfg.get("source") or "tmdb").lower().strip()
    if source == "existingrow" or scaffold_only:
        if not row_path.exists():
            return None
        try:
            existing_items = json.loads(row_path.read_text(encoding="utf-8")).get("items") or []
        except Exception:
            existing_items = []
        if not existing_items:
            return None
        pool_len = len(existing_items)
    else:
        items = hydrated.get(slug, [])
        if not items:
            if row_path.exists():
                try:
                    items = json.loads(row_path.read_text(encoding="utf-8")).get("items") or []
                except Exception:
                    items = []
            if not items:
                return None
        else:
            row_path.write_text(
                json.dumps({"items": items}, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
        pool_len = len(items)

    if conn is not None:
        conn.execute(
            "INSERT OR REPLACE INTO row_titles (row_id, title_en, title_es, updated_at) VALUES (?, ?, ?, ?)",
            (rid, title_en, title_es, _now_iso()),
        )

    entry: dict[str, Any] = {
        "id": rid,
        "file": rel,
        "title": title_es,
        "titleEn": title_en,
        "limit": limit,
        "poolSize": pool_len,
        "itemRotation": rotation,
        "refresh": "daily",
        "updatedAt": _now_iso(),
    }
    if style:
        entry["style"] = style
    return entry


def _unpack_section_cfg(section_cfg: Any) -> tuple[list[dict], int, int]:
    """Accepts either a legacy list of rows or a dict `{ rows, poolSlots, poolPeriodHours }`."""
    if isinstance(section_cfg, dict):
        rows = list(section_cfg.get("rows") or [])
        pool_slots = int(section_cfg.get("poolSlots") or 8)
        pool_period = int(section_cfg.get("poolPeriodHours") or 24)
        return rows, pool_slots, pool_period
    if isinstance(section_cfg, list):
        return list(section_cfg), 8, 24
    return [], 8, 24


def write_layout_file(
    conn,
    out_path: Path,
    section_cfg: Any,
    hydrated: dict[str, list[dict]],
    scaffold_only: bool = False,
) -> int:
    row_cfgs, pool_slots, pool_period = _unpack_section_cfg(section_cfg)
    fixed_rows: list[dict] = []
    pool_rows: list[dict] = []
    for cfg in row_cfgs:
        placement = str(cfg.get("placement") or "fixed").lower().strip()
        eff_cfg = dict(cfg)
        if placement == "pool" and not eff_cfg.get("itemRotation"):
            eff_cfg["itemRotation"] = "daily"
        entry = _row_meta_entry(conn, eff_cfg, hydrated, scaffold_only=scaffold_only)
        if not entry:
            continue
        if placement == "pool":
            pool_rows.append(entry)
        else:
            fixed_rows.append(entry)

    payload: dict[str, Any] = {"rows": fixed_rows}
    if pool_rows:
        payload["pool"] = {
            "slots": min(max(1, pool_slots), len(pool_rows)),
            "periodHours": max(1, pool_period),
            "rows": pool_rows,
        }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    total = len(fixed_rows) + len(pool_rows)
    pool_info = f" + {len(pool_rows)} pool (slots={payload['pool']['slots']}, {pool_period}h)" if pool_rows else ""
    print(f"Wrote {out_path.relative_to(REPO_ROOT)}: {len(fixed_rows)} fixed{pool_info}")
    return total


def build_tmdb_filter_hubs(
    conn,
    kind: str,
    hub_cfgs: list[dict],
    hydrated: dict[str, list[dict]],
    scaffold_only: bool = False,
) -> str | None:
    """Writes `normal/tmdb-filters/<kind>/<slug>.json` + `normal/tmdb-filters/<kind>/index.json`."""
    out_dir = REPO_ROOT / "normal" / "tmdb-filters" / kind
    out_dir.mkdir(parents=True, exist_ok=True)
    index_entries: list[dict] = []

    for hub in hub_cfgs:
        hid = str(hub.get("id") or "").strip()
        slug = _slugify(str(hub.get("slug") or hid))
        if not hid or not slug:
            continue
        title_es = str(hub.get("title") or slug).strip()
        title_en = str(hub.get("titleEn") or title_es).strip()
        rel_file = f"normal/tmdb-filters/{kind}/{slug}.json"
        count = write_layout_file(
            conn,
            REPO_ROOT / rel_file,
            hub,
            hydrated,
            scaffold_only=scaffold_only,
        )
        if count > 0:
            index_entries.append(
                {
                    "id": hid,
                    "file": rel_file,
                    "title": title_es,
                    "titleEn": title_en,
                }
            )

    if not index_entries:
        return None

    idx_rel = f"normal/tmdb-filters/{kind}/index.json"
    (REPO_ROOT / idx_rel).write_text(
        json.dumps({"filters": index_entries}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Wrote {idx_rel}: {len(index_entries)} platform filters")
    return idx_rel


def update_root_index_filters(movies_idx_rel: str | None, series_idx_rel: str | None):
    index_path = REPO_ROOT / "index.json"
    if not index_path.exists():
        return
    data = json.loads(index_path.read_text(encoding="utf-8"))
    normal = data.setdefault("normal", {})
    if movies_idx_rel:
        normal["tmdbFiltersMovies"] = movies_idx_rel
    if series_idx_rel:
        normal["tmdbFiltersSeries"] = series_idx_rel
    data["updatedAt"] = _now_iso()
    index_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description="Build movies, series, and TMDB platform filters from normal/tabs_config.json.")
    parser.add_argument(
        "--scaffold-only",
        action="store_true",
        help="Offline mode: build tmdb-filters layout JSONs from already-existing rows/*.json without calling TMDB/MDBList/Trakt.",
    )
    args = parser.parse_args()

    if not TABS_CONFIG_PATH.exists():
        raise FileNotFoundError(f"Missing editable config: {TABS_CONFIG_PATH}")
    tabs_cfg = json.loads(TABS_CONFIG_PATH.read_text(encoding="utf-8"))

    if args.scaffold_only:
        tmdb_filters = tabs_cfg.get("tmdbFilters") or {}
        m_idx = build_tmdb_filter_hubs(None, "movies", tmdb_filters.get("movies") or [], {}, scaffold_only=True)
        s_idx = build_tmdb_filter_hubs(None, "series", tmdb_filters.get("series") or [], {}, scaffold_only=True)
        update_root_index_filters(m_idx, s_idx)
        return

    tmdb_key = _detect_tmdb_key()
    mdblist_key = _detect_mdblist_key()
    trakt_client_id = _detect_trakt_client_id()
    conn = sc.init_db()

    # 1. Fetch Trending TV Shows from TMDB (/trending/tv/week) for Home fixed row #4
    trending_tv_raw = fetch_tmdb_row(
        tmdb_key,
        {"endpoint": "trending/tv/week", "mediaType": "tv"},
        max_items=80,
    )
    row_dumps: list[tuple[dict, list[dict]]] = [
        ({"id": "tmdb-trending-tv-shows", "title": "Trending TV Shows"}, trending_tv_raw)
    ]

    # 2. Collect unique row definitions across tabs & platform hubs
    all_row_cfgs: list[dict] = []
    for tab_key in ("movies", "series", "movies_us", "series_us"):
        tab_rows, _, _ = _unpack_section_cfg(tabs_cfg.get(tab_key))
        all_row_cfgs.extend(tab_rows)
    tmdb_filters = tabs_cfg.get("tmdbFilters") or {}
    for kind in ("movies", "series"):
        for hub in tmdb_filters.get(kind) or []:
            hub_rows, _, _ = _unpack_section_cfg(hub)
            all_row_cfgs.extend(hub_rows)

    fetched_slugs: set[str] = {"tmdb-trending-tv-shows"}
    for rcfg in all_row_cfgs:
        rid = str(rcfg.get("id") or "").strip()
        if not rid:
            continue
        slug = _slugify(rid)
        if slug in fetched_slugs:
            continue
        if str(rcfg.get("source") or "tmdb").lower().strip() == "existingrow":
            continue
        fetched_slugs.add(slug)
        raw_items = collect_row_source(rcfg, tmdb_key, mdblist_key, trakt_client_id, max_items=100)
        if raw_items:
            row_dumps.append(({"id": rid, "title": rcfg.get("titleEn") or rcfg.get("title") or rid}, raw_items))

    hydrated = sc.hydrate_rows(conn, tmdb_key, row_dumps, pool_size=100, workers=10)

    # 3. Inject Trending TV Shows into Home fixed rows right after github-latest-tvshow
    home_path = REPO_ROOT / "normal" / "home.json"
    if home_path.exists():
        home_data = json.loads(home_path.read_text(encoding="utf-8"))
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
                "updatedAt": _now_iso(),
            }
            conn.execute(
                "INSERT OR REPLACE INTO row_titles (row_id, title_en, title_es, updated_at) VALUES (?, ?, ?, ?)",
                ("tmdb-trending-tv-shows", "Trending TV Shows", "Series en Tendencia", _now_iso()),
            )
            fixed_home = [r for r in (home_data.get("rows") or []) if r.get("id") != "tmdb-trending-tv-shows"]
            insert_idx = next((i + 1 for i, r in enumerate(fixed_home) if r.get("id") == "github-latest-tvshow"), len(fixed_home))
            fixed_home.insert(insert_idx, ttv_entry)
            home_data["rows"] = fixed_home
            home_path.write_text(json.dumps(home_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(f"Updated normal/home.json: added Series en Tendencia ({len(ttv_items)} items)")

    # 4. Write editable tab layouts
    write_layout_file(conn, REPO_ROOT / "normal" / "movies.json", tabs_cfg.get("movies") or [], hydrated)
    write_layout_file(conn, REPO_ROOT / "normal" / "series.json", tabs_cfg.get("series") or [], hydrated)
    write_layout_file(conn, REPO_ROOT / "normal" / "movies_us.json", tabs_cfg.get("movies_us") or [], hydrated)
    write_layout_file(conn, REPO_ROOT / "normal" / "series_us.json", tabs_cfg.get("series_us") or [], hydrated)

    # 5. Write lazy-loaded TMDB platform filter hubs & register in index.json
    m_idx = build_tmdb_filter_hubs(conn, "movies", tmdb_filters.get("movies") or [], hydrated)
    s_idx = build_tmdb_filter_hubs(conn, "series", tmdb_filters.get("series") or [], hydrated)
    update_root_index_filters(m_idx, s_idx)

    # 6. Keep kids/home.json rotating pool up to date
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
