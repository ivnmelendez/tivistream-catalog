#!/usr/bin/env python3
"""
Builds `normal/hero-lists.json` (10 movies + 10 series) from the already-enriched
catalog rows (TMDB es/en + MDBList/IMDb/Rotten Tomatoes ratings + HD backdrop + logo),
and registers `normal.heroLists` and `metaConfig` in `index.json`.
"""
from __future__ import annotations

import json
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HERO_COUNT_PER_TYPE = 10
UPSTREAM_META_CONFIG_URL = "https://raw.githubusercontent.com/lawdev-cmd/map/main/metaConfig.json"


def _load_json(path: Path) -> dict | list:
    return json.loads(path.read_text(encoding="utf-8"))


def _score_item(item: dict) -> tuple:
    has_rt = 1 if item.get("rt") else 0
    imdb = float(item.get("imdb") or item.get("rating") or 0.0)
    year = int(item.get("year") or 0)
    return (has_rt, imdb, year)


def _collect_hero_candidates(section_file: Path, expected_type: str, limit: int = HERO_COUNT_PER_TYPE) -> list[dict]:
    if not section_file.exists():
        return []
    section = _load_json(section_file)
    rows = list(section.get("rows") or [])
    pool_rows = list((section.get("pool") or {}).get("rows") or [])
    all_rows = rows + pool_rows

    picked: list[dict] = []
    seen_ids: set[str] = set()

    for row_meta in all_rows:
        rel_file = (row_meta.get("file") or "").strip()
        if not rel_file:
            continue
        row_path = REPO_ROOT / rel_file
        if not row_path.exists():
            continue
        try:
            row_data = _load_json(row_path)
        except Exception:
            continue
        items = row_data.get("items") if isinstance(row_data, dict) else row_data
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id") or item.get("tmdbId") or "").strip()
            if not item_id or item_id in seen_ids:
                continue
            backdrop = (item.get("backdrop") or item.get("background") or "").strip()
            logo = (item.get("logo") or item.get("logo_en") or "").strip()
            if not backdrop or not logo:
                continue
            itype = str(item.get("type") or expected_type).lower()
            if expected_type == "movie" and itype != "movie":
                continue
            if expected_type == "series" and itype not in ("series", "tv"):
                continue
            seen_ids.add(item_id)
            picked.append(item)
            if len(picked) >= limit * 3:
                break
        if len(picked) >= limit * 3:
            break

    picked.sort(key=_score_item, reverse=True)
    return picked[:limit]


def sync_meta_config() -> Path:
    """Syncs upstream metaConfig.json (IMDb/metadata overrides for Debrid/Stremio)
    into local metaConfig.json without overwriting local manual overrides."""
    out_path = REPO_ROOT / "metaConfig.json"
    local = _load_json(out_path) if out_path.exists() else {"version": 1, "movie": {}, "tv": {}}
    try:
        req = urllib.request.Request(UPSTREAM_META_CONFIG_URL, headers={"User-Agent": "TiviStream-Catalog/1.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            upstream = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        print(f"metaConfig sync skipped (network error): {exc}")
        return out_path

    merged_movie = dict(upstream.get("movie") or {})
    merged_movie.update(local.get("movie") or {})
    merged_tv = dict(upstream.get("tv") or {})
    merged_tv.update(local.get("tv") or {})

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {
        "version": int(upstream.get("version") or local.get("version") or 1),
        "updatedAt": now_iso,
        "movie": merged_movie,
        "tv": merged_tv,
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Synced metaConfig.json: {len(merged_movie)} movie, {len(merged_tv)} tv overrides")
    return out_path


def build_hero_lists() -> Path:
    sync_meta_config()
    movies = _collect_hero_candidates(REPO_ROOT / "normal" / "movies.json", "movie", HERO_COUNT_PER_TYPE)
    series = _collect_hero_candidates(REPO_ROOT / "normal" / "series.json", "series", HERO_COUNT_PER_TYPE)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    out_path = REPO_ROOT / "normal" / "hero-lists.json"
    payload = {
        "updatedAt": now_iso,
        "movies": movies,
        "series": series,
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Register in index.json
    index_path = REPO_ROOT / "index.json"
    if index_path.exists():
        idx = _load_json(index_path)
        idx.setdefault("normal", {})["heroLists"] = "normal/hero-lists.json"
        idx["metaConfig"] = "metaConfig.json"
        idx["updatedAt"] = now_iso
        index_path.write_text(json.dumps(idx, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"Built {out_path.relative_to(REPO_ROOT)}: {len(movies)} movies, {len(series)} series")
    return out_path


if __name__ == "__main__":
    build_hero_lists()
