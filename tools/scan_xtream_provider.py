#!/usr/bin/env python3
"""
Scans an Xtream Codes provider (get_vod_streams + get_series), matches items
against the local TiviStream catalog (rows/*.json) by:
  1) direct tmdb_id (series)
  2) TMDB poster_hash (exact match)
  3) normalized (title + year) fallback (for different-language posters)

Deduplicates by provider stream_id/series_id, extracts quality & language variants,
and writes:
  - .cache/xtream_provider.sqlite  (local SQLite database)
  - .cache/xtream_provider_map.json (compact map grouped by tmdb_id)

Usage:
  python3 tools/scan_xtream_provider.py \
      --server http://host:port --user USER --password PASS
"""

import argparse
import gzip
import json
import re
import sqlite3
import time
import unicodedata
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ROWS_DIR = ROOT / "rows"
CACHE_DIR = ROOT / ".cache"

TMDB_HASH_RE = re.compile(r"/t/p/[^/]+/([A-Za-z0-9_]+)\.(?:jpg|jpeg|png|webp)", re.IGNORECASE)
R2_HASH_RE = re.compile(r"/[pb]\d*/([A-Za-z0-9_]+)\.(?:jpg|jpeg|png|webp)", re.IGNORECASE)
YEAR_RE = re.compile(r"\b(19[5-9]\d|20[0-3]\d)\b")
TAG_RE = re.compile(
    r"\[[^\]]*\]|\([^\)]*\)|\b(4K|UHD|2160P|1080P|720P|FHD|HD|CAM|HDTS|HDCAM|TS|3D|"
    r"LATINO|LAT|SUB|SUBTITULADA|VOSE|CASTELLANO|ESP|ENG|DUAL|MULTI|EXTENDED|UNRATED)\b",
    re.IGNORECASE,
)
NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def normalize_title(raw: str) -> str:
    if not raw:
        return ""
    s = TAG_RE.sub(" ", raw)
    s = YEAR_RE.sub(" ", s)
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = NON_ALNUM_RE.sub(" ", s.lower()).strip()
    return s


PAREN_RE = re.compile(r"\(([^()]+)\)")

def extract_candidate_titles(raw: str) -> list[str]:
    """Return normalized main title + any non-year, non-tag parenthetical titles (e.g. '(Focker In-Law)')."""
    out: list[str] = []
    main = normalize_title(raw)
    if main:
        out.append(main)
    for m in PAREN_RE.findall(raw or ""):
        inner = m.strip()
        if not inner or YEAR_RE.fullmatch(inner):
            continue
        norm_inner = normalize_title(inner)
        if norm_inner and len(norm_inner) >= 2 and norm_inner not in out:
            out.append(norm_inner)
    return out


def extract_year(raw: str) -> int | None:
    if not raw:
        return None
    matches = YEAR_RE.findall(raw)
    if not matches:
        return None
    return int(matches[-1])


def extract_poster_hash(url: str | None) -> str | None:
    if not url:
        return None
    m = TMDB_HASH_RE.search(url)
    if m:
        return m.group(1)
    m = R2_HASH_RE.search(url)
    if m:
        return m.group(1)
    return None


def detect_quality(name: str, cat_name: str) -> str:
    combined = f"{cat_name} {name}".upper()
    if any(tok in combined for tok in ("4K", "UHD", "2160P")):
        return "4K"
    if any(tok in combined for tok in ("CAM", "HDTS", "TS ", " TS", "TELESYNC", "HDCAM")):
        return "CAM"
    if "3D" in combined:
        return "3D"
    if "1080P" in combined or "FHD" in combined:
        return "1080p"
    if "720P" in combined:
        return "720p"
    return "HD"


def detect_language(name: str, cat_name: str) -> str:
    combined = f"{cat_name} {name}".upper()
    if any(tok in combined for tok in ("SUB", "SUBTITULAD", "VOSE")):
        return "Sub"
    if any(tok in combined for tok in ("CASTELLANO", "ESPAÑA", "ESPANA", "[ES]")):
        return "Castellano"
    if any(tok in combined for tok in ("DUAL", "MULTI")):
        return "Dual"
    if any(tok in combined for tok in ("INGLES", "INGLÉS", "ENGLISH", "[EN]", "EN -")):
        return "Inglés"
    return "Latino"


def fetch_json(url: str, timeout: int = 45):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "TiviStream/2.1",
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        return json.loads(raw.decode("utf-8", errors="replace"))


def load_catalog_index():
    """Index all catalog items in rows/*.json by tmdb_id, poster_hash, and (norm_title, year)."""
    movies_by_tmdb: dict[int, dict] = {}
    series_by_tmdb: dict[int, dict] = {}
    movie_hash_to_tmdb: dict[str, int] = {}
    series_hash_to_tmdb: dict[str, int] = {}
    movie_title_year_to_tmdb: dict[tuple[str, int], int] = {}
    series_title_year_to_tmdb: dict[tuple[str, int], int] = {}

    if not ROWS_DIR.exists():
        print(f"[WARN] rows dir not found: {ROWS_DIR}")
        return (
            movies_by_tmdb,
            series_by_tmdb,
            movie_hash_to_tmdb,
            series_hash_to_tmdb,
            movie_title_year_to_tmdb,
            series_title_year_to_tmdb,
        )

    for path in ROWS_DIR.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        for item in data.get("items", []):
            tmdb_id = item.get("tmdb_id")
            if not isinstance(tmdb_id, int) or tmdb_id <= 0:
                continue
            item_type = (item.get("type") or "movie").lower()
            is_series = item_type in ("series", "tv")
            poster_hash = extract_poster_hash(item.get("poster"))
            year = item.get("year")
            titles = {
                normalize_title(item.get("title") or ""),
                normalize_title(item.get("original_title") or ""),
                normalize_title(item.get("title_en") or ""),
            }
            titles.discard("")

            entry = {
                "tmdb_id": tmdb_id,
                "title": item.get("title") or "",
                "year": year,
                "poster_hash": poster_hash,
            }
            if is_series:
                series_by_tmdb.setdefault(tmdb_id, entry)
                if poster_hash:
                    series_hash_to_tmdb.setdefault(poster_hash, tmdb_id)
                if isinstance(year, int):
                    for nt in titles:
                        series_title_year_to_tmdb.setdefault((nt, year), tmdb_id)
            else:
                movies_by_tmdb.setdefault(tmdb_id, entry)
                if poster_hash:
                    movie_hash_to_tmdb.setdefault(poster_hash, tmdb_id)
                if isinstance(year, int):
                    for nt in titles:
                        movie_title_year_to_tmdb.setdefault((nt, year), tmdb_id)

    return (
        movies_by_tmdb,
        series_by_tmdb,
        movie_hash_to_tmdb,
        series_hash_to_tmdb,
        movie_title_year_to_tmdb,
        series_title_year_to_tmdb,
    )


def init_sqlite(db_path: Path) -> sqlite3.Connection:
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE provider_items (
            media_type TEXT NOT NULL,
            provider_id INTEGER NOT NULL,
            tmdb_id INTEGER,
            match_method TEXT,
            name TEXT NOT NULL,
            category_name TEXT,
            quality TEXT,
            language TEXT,
            container_ext TEXT,
            poster_hash TEXT,
            PRIMARY KEY (media_type, provider_id)
        );
        CREATE INDEX idx_provider_tmdb ON provider_items(media_type, tmdb_id);
        """
    )
    return conn


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--server", required=True)
    parser.add_argument("--user", required=True)
    parser.add_argument("--password", required=True)
    args = parser.parse_args()

    base = args.server.rstrip("/")
    qs = urllib.parse.urlencode({"username": args.user, "password": args.password})
    api = f"{base}/player_api.php?{qs}"

    t0 = time.time()
    print("1) Loading local TiviStream catalog (rows/*.json)...")
    (
        movies_by_tmdb,
        series_by_tmdb,
        movie_hash_to_tmdb,
        series_hash_to_tmdb,
        movie_ty_to_tmdb,
        series_ty_to_tmdb,
    ) = load_catalog_index()
    print(
        f"   Catalog: {len(movies_by_tmdb)} unique movies, {len(series_by_tmdb)} unique series"
    )

    print("2) Fetching Xtream categories, VOD streams, and series...")
    vod_cats_raw = fetch_json(f"{api}&action=get_vod_categories")
    vod_cats = {str(c.get("category_id")): (c.get("category_name") or "") for c in (vod_cats_raw or [])}
    series_cats_raw = fetch_json(f"{api}&action=get_series_categories")
    series_cats = {str(c.get("category_id")): (c.get("category_name") or "") for c in (series_cats_raw or [])}

    vod_streams = fetch_json(f"{api}&action=get_vod_streams") or []
    series_list = fetch_json(f"{api}&action=get_series") or []
    print(f"   Provider: {len(vod_streams)} VOD streams, {len(series_list)} series (fetched in {time.time() - t0:.1f}s)")

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    db_path = CACHE_DIR / "xtream_provider.sqlite"
    conn = init_sqlite(db_path)

    q_rank = {"4K": 0, "1080p": 1, "HD": 2, "720p": 3, "3D": 4, "CAM": 5}
    l_rank = {"Latino": 0, "Dual": 1, "Castellano": 2, "Sub": 3, "Inglés": 4}

    # Deduplicate by provider_id, keeping best quality/language label if repeated across categories
    movies_by_stream_id: dict[int, dict] = {}
    vod_matched_hash = 0
    vod_matched_title_year = 0
    rows_to_insert = []

    for s in vod_streams:
        stream_id = s.get("stream_id")
        if not stream_id:
            continue
        sid = int(stream_id)
        name = (s.get("name") or "").strip()
        cat_name = vod_cats.get(str(s.get("category_id")), "")
        ext = (s.get("container_extension") or "mp4").strip()
        poster_hash = extract_poster_hash(s.get("stream_icon"))

        tmdb_raw = s.get("tmdb") or s.get("tmdb_id")
        tmdb_id = None
        match_method = None
        if tmdb_raw and str(tmdb_raw).isdigit() and int(tmdb_raw) > 0:
            tmdb_id = int(tmdb_raw)
            match_method = "tmdb_field"
        elif poster_hash and poster_hash in movie_hash_to_tmdb:
            tmdb_id = movie_hash_to_tmdb[poster_hash]
            match_method = "poster_hash"
        else:
            yr = extract_year(name)
            if yr:
                for nt in extract_candidate_titles(name):
                    for dy in (0, -1, 1):
                        cand = movie_ty_to_tmdb.get((nt, yr + dy))
                        if cand:
                            tmdb_id = cand
                            match_method = "title_year"
                            break
                    if tmdb_id:
                        break

        quality = detect_quality(name, cat_name)
        lang = detect_language(name, cat_name)

        prev = movies_by_stream_id.get(sid)
        if prev is None or (q_rank.get(quality, 9), l_rank.get(lang, 9)) < (
            q_rank.get(prev["q"], 9),
            l_rank.get(prev["lang"], 9),
        ):
            movies_by_stream_id[sid] = {
                "id": sid,
                "tmdb_id": tmdb_id,
                "match_method": match_method,
                "name": name,
                "cat_name": cat_name,
                "q": quality,
                "lang": lang,
                "ext": ext,
                "poster_hash": poster_hash,
            }

    movies_map: dict[str, list[dict]] = defaultdict(list)
    for item in movies_by_stream_id.values():
        rows_to_insert.append(
            (
                "movie",
                item["id"],
                item["tmdb_id"],
                item["match_method"],
                item["name"],
                item["cat_name"],
                item["q"],
                item["lang"],
                item["ext"],
                item["poster_hash"],
            )
        )
        tid = item["tmdb_id"]
        if tid and tid in movies_by_tmdb:
            if item["match_method"] == "poster_hash":
                vod_matched_hash += 1
            elif item["match_method"] == "title_year":
                vod_matched_title_year += 1
            movies_map[str(tid)].append(
                {"id": item["id"], "q": item["q"], "lang": item["lang"], "ext": item["ext"], "name": item["name"]}
            )

    series_by_sid: dict[int, dict] = {}
    for s in series_list:
        series_id = s.get("series_id")
        if not series_id:
            continue
        sid = int(series_id)
        name = (s.get("name") or "").strip()
        cat_name = series_cats.get(str(s.get("category_id")), "")
        poster_hash = extract_poster_hash(s.get("cover"))
        tmdb_raw = s.get("tmdb") or s.get("tmdb_id")
        tmdb_id = None
        match_method = None
        if tmdb_raw and str(tmdb_raw).isdigit() and int(tmdb_raw) > 0:
            tmdb_id = int(tmdb_raw)
            match_method = "tmdb_field"
        elif poster_hash and poster_hash in series_hash_to_tmdb:
            tmdb_id = series_hash_to_tmdb[poster_hash]
            match_method = "poster_hash"
        else:
            nt = normalize_title(name)
            yr = extract_year(name)
            if nt and yr:
                cand = series_ty_to_tmdb.get((nt, yr))
                if cand:
                    tmdb_id = cand
                    match_method = "title_year"

        quality = detect_quality(name, cat_name)
        lang = detect_language(name, cat_name)
        if sid not in series_by_sid:
            series_by_sid[sid] = {
                "id": sid,
                "tmdb_id": tmdb_id,
                "match_method": match_method,
                "name": name,
                "cat_name": cat_name,
                "q": quality,
                "lang": lang,
                "poster_hash": poster_hash,
            }

    series_map: dict[str, list[dict]] = defaultdict(list)
    for item in series_by_sid.values():
        rows_to_insert.append(
            (
                "series",
                item["id"],
                item["tmdb_id"],
                item["match_method"],
                item["name"],
                item["cat_name"],
                item["q"],
                item["lang"],
                "",
                item["poster_hash"],
            )
        )
        tid = item["tmdb_id"]
        if tid and tid in series_by_tmdb:
            series_map[str(tid)].append(
                {"id": item["id"], "q": item["q"], "lang": item["lang"], "name": item["name"]}
            )

    conn.executemany(
        "INSERT OR REPLACE INTO provider_items VALUES (?,?,?,?,?,?,?,?,?,?)",
        rows_to_insert,
    )
    conn.commit()
    conn.close()

    for d in (movies_map, series_map):
        for k in d:
            d[k].sort(key=lambda v: (q_rank.get(v["q"], 9), l_rank.get(v["lang"], 9)))

    compact_map = {
        "movies": {
            k: [{"id": v["id"], "q": v["q"], "lang": v["lang"], "ext": v["ext"]} for v in vs]
            for k, vs in movies_map.items()
        },
        "series": {
            k: [{"id": v["id"], "q": v["q"], "lang": v["lang"]} for v in vs]
            for k, vs in series_map.items()
        },
    }
    map_path = CACHE_DIR / "xtream_provider_map.json"
    raw_json = json.dumps(compact_map, separators=(",", ":"), ensure_ascii=False)
    map_path.write_text(raw_json, encoding="utf-8")
    gz_size = len(gzip.compress(raw_json.encode("utf-8")))

    multi_movies = sum(1 for vs in movies_map.values() if len(vs) > 1)
    multi_series = sum(1 for vs in series_map.values() if len(vs) > 1)

    print("\n=== RESUMEN (DEDUPLICADO + TÍTULO/AÑO) ===")
    print(f"VOD únicos proveedor: {len(movies_by_stream_id)} (antes {len(vod_streams)} con repetidos)")
    print(f"  Matcheados por poster_hash: {vod_matched_hash} | por título+año: {vod_matched_title_year}")
    print(
        f"Películas del catálogo cubiertas: {len(movies_map)} / {len(movies_by_tmdb)} "
        f"({len(movies_map)*100/max(1,len(movies_by_tmdb)):.1f}%) | con múltiples calidades reales: {multi_movies}"
    )
    print(
        f"Series del catálogo cubiertas: {len(series_map)} / {len(series_by_tmdb)} "
        f"({len(series_map)*100/max(1,len(series_by_tmdb)):.1f}%) | con múltiples versiones reales: {multi_series}"
    )
    print(f"Tamaño mapa JSON: {len(raw_json)/1024:.1f} KB sin comprimir | {gz_size/1024:.1f} KB gzip")

    print("\n=== EJEMPLOS REALES CON MÚLTIPLES CALIDADES/IDIOMAS (Películas) ===")
    shown = 0
    for tmdb_str, vs in movies_map.items():
        if len(vs) >= 2:
            title = movies_by_tmdb[int(tmdb_str)]["title"]
            summary = ", ".join(f"{v['q']}/{v['lang']} (#{v['id']})" for v in vs)
            print(f"  [{tmdb_str}] {title} -> {summary}")
            shown += 1
            if shown >= 8:
                break


if __name__ == "__main__":
    main()
