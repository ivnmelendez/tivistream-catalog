#!/usr/bin/env python3
"""
Builds compact 8-row startup bundles (`normal/home-head.json` and `kids/home-head.json`)
for ADDON-mode clients so Home paints the first 8 rows in a single HTTP request, while
preserving each row's logical `file` and `id`/`list` for client-side caching and dedup.

Also supports stamping `index.json` with the active git commit SHA (`gen`) and `homeHead`
paths after committing catalog changes.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HEAD_ROW_COUNT = 8
ROW_META_KEYS = (
    "id",
    "list",
    "file",
    "title",
    "titleEn",
    "sort",
    "limit",
    "style",
    "shuffle",
    "itemRotation",
    "banner",
    "banner4k",
    "from",
    "until",
    "hideTitle",
    "asian",
)


def _epoch_day(now: datetime | None = None) -> int:
    dt = now or datetime.now(timezone.utc)
    return int(dt.timestamp() // 86400)


def _deterministic_pick(items: list, count: int, seed_str: str) -> list:
    if not items or count <= 0:
        return []
    take = min(count, len(items))
    seed = int.from_bytes(hashlib.sha256(seed_str.encode("utf-8")).digest()[:8], "big")
    rng = random.Random(seed)
    indices = list(range(len(items)))
    rng.shuffle(indices)
    return [items[i] for i in indices[:take]]


def _slice_row_items(items: list, row_meta: dict, day: int) -> list:
    limit = int(row_meta.get("limit") or 35)
    rotation = str(row_meta.get("itemRotation") or "none").lower()
    if rotation == "daily":
        key = row_meta.get("file") or row_meta.get("id") or ""
        return _deterministic_pick(items, limit, f"items|{day}|{key}")
    return items[:limit]


def build_home_head(profile: str, head_count: int = HEAD_ROW_COUNT) -> Path:
    home_path = REPO_ROOT / profile / "home.json"
    out_path = REPO_ROOT / profile / "home-head.json"
    home_data = json.loads(home_path.read_text(encoding="utf-8"))
    day = _epoch_day()

    pinned = list(home_data.get("rows") or [])
    pool_obj = home_data.get("pool") or {}
    pool_rows = list(pool_obj.get("rows") or [])

    selected: list[dict] = []
    seen_keys: set[str] = set()

    def row_key(r: dict) -> str:
        return (r.get("file") or r.get("id") or "").strip()

    for r in pinned:
        k = row_key(r)
        if not k or k in seen_keys:
            continue
        selected.append(r)
        seen_keys.add(k)
        if len(selected) >= head_count:
            break

    needed = head_count - len(selected)
    if needed > 0 and pool_rows:
        candidates = [r for r in pool_rows if row_key(r) and row_key(r) not in seen_keys]
        picked = _deterministic_pick(candidates, needed, f"home-head|{profile}|{day}")
        for r in picked:
            selected.append(r)
            seen_keys.add(row_key(r))

    bundle_rows: list[dict] = []
    for row_meta in selected:
        rel_file = row_meta.get("file")
        if not rel_file:
            continue
        row_file = REPO_ROOT / rel_file
        if not row_file.exists():
            continue
        raw_row = json.loads(row_file.read_text(encoding="utf-8"))
        raw_items = raw_row.get("items") or []
        if not raw_items:
            continue
        sliced = _slice_row_items(raw_items, row_meta, day)
        entry = {k: row_meta[k] for k in ROW_META_KEYS if k in row_meta and row_meta[k] is not None}
        # Preserve logical id/list and relative file path (never include SHA in file).
        if "list" not in entry and "id" in entry:
            entry["list"] = entry["id"]
        entry["items"] = sliced
        bundle_rows.append(entry)

    payload = {
        "version": 1,
        "profile": profile,
        "generatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "rows": bundle_rows,
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return out_path


def _pick_showcase_slide(row_file_rel: str | None, preferred_type: str | None = None, skip_ids: set[str] | None = None) -> dict | None:
    if not row_file_rel:
        return None
    row_file = REPO_ROOT / row_file_rel
    if not row_file.exists():
        return None
    try:
        items = json.loads(row_file.read_text(encoding="utf-8")).get("items") or []
    except Exception:
        return None
    skip = skip_ids or set()
    filtered = []
    for it in items:
        item_id = str(it.get("id") or "")
        if item_id and item_id in skip:
            continue
        if preferred_type:
            t = str(it.get("type") or "").lower()
            if preferred_type == "movie" and t != "movie":
                continue
            if preferred_type == "series" and t not in ("series", "tv"):
                continue
        filtered.append(it)
    candidates = filtered or items
    pick = (
        next((it for it in candidates if it.get("background") and (it.get("logo") or it.get("logo_en"))), None)
        or next((it for it in candidates if it.get("background")), None)
        or next((it for it in candidates if it.get("poster")), None)
    )
    if not pick:
        return None
    bg = pick.get("background") or pick.get("poster")
    if not bg:
        return None
    slide = {
        "id": pick.get("id") or "",
        "type": "series" if str(pick.get("type") or "").lower() in ("series", "tv") else "movie",
        "title": pick.get("title") or "",
        "year": pick.get("year"),
        "backdrop": bg,
    }
    if pick.get("title_es"):
        slide["title_es"] = pick["title_es"]
    if pick.get("logo"):
        slide["logo"] = pick["logo"]
    if pick.get("logo_en"):
        slide["logo_en"] = pick["logo_en"]
    if pick.get("genres"):
        slide["genres"] = list(pick["genres"])[:3]
    if pick.get("genres_en"):
        slide["genres_en"] = list(pick["genres_en"])[:3]
    return slide


def build_profile_showcase() -> dict:
    """Picks 2 showcase slides for normal (latest movie + latest series) and 2 for kids (kids movie + kids series)."""
    normal_slides: list[dict] = []
    normal_home = REPO_ROOT / "normal" / "home.json"
    if normal_home.exists():
        nh = json.loads(normal_home.read_text(encoding="utf-8"))
        all_rows = list(nh.get("rows") or []) + list((nh.get("pool") or {}).get("rows") or [])
        movie_row = (
            next((r.get("file") for r in all_rows if r.get("id") == "trakt-latest-movie-releases"), None)
            or next((r.get("file") for r in all_rows if "movie" in str(r.get("id") or "").lower()), None)
        )
        series_row = (
            next((r.get("file") for r in all_rows if r.get("id") == "github-latest-tvshow"), None)
            or next((r.get("file") for r in all_rows if "tv" in str(r.get("id") or "").lower() or "series" in str(r.get("id") or "").lower()), None)
        )
        seen: set[str] = set()
        for rel, kind in ((movie_row, "movie"), (series_row, "series")):
            s = _pick_showcase_slide(rel, preferred_type=kind, skip_ids=seen)
            if s:
                if s.get("id"):
                    seen.add(s["id"])
                normal_slides.append(s)

    kids_slides: list[dict] = []
    kids_home = REPO_ROOT / "kids" / "home.json"
    if kids_home.exists():
        kh = json.loads(kids_home.read_text(encoding="utf-8"))
        all_rows = list(kh.get("rows") or []) + list((kh.get("pool") or {}).get("rows") or [])
        kids_movie_row = (
            next((r.get("file") for r in all_rows if r.get("id") == "trakt-trending-kids-movies"), None)
            or next((r.get("file") for r in all_rows if "movies" in str(r.get("id") or "").lower()), None)
        )
        kids_series_row = (
            next((r.get("file") for r in all_rows if r.get("id") == "kids-action-shows-popular"), None)
            or next((r.get("file") for r in all_rows if "shows" in str(r.get("id") or "").lower()), None)
        )
        seen_kids: set[str] = set()
        for rel, kind in ((kids_movie_row, "movie"), (kids_series_row, "series")):
            s = _pick_showcase_slide(rel, preferred_type=kind, skip_ids=seen_kids)
            if s:
                if s.get("id"):
                    seen_kids.add(s["id"])
                kids_slides.append(s)
        if len(kids_slides) < 2 and kids_movie_row:
            s2 = _pick_showcase_slide(kids_movie_row, preferred_type="movie", skip_ids=seen_kids)
            if s2:
                kids_slides.append(s2)

    return {
        "normal": normal_slides,
        "kids": kids_slides,
    }


def build_all(head_count: int = HEAD_ROW_COUNT) -> list[Path]:
    outputs = []
    for profile in ("normal", "kids"):
        if (REPO_ROOT / profile / "home.json").exists():
            outputs.append(build_home_head(profile, head_count=head_count))
    stamp_index_gen(gen_sha=None)
    return outputs


def stamp_index_gen(gen_sha: str | None = None) -> Path:
    index_path = REPO_ROOT / "index.json"
    data = json.loads(index_path.read_text(encoding="utf-8"))
    if gen_sha:
        data["gen"] = gen_sha.strip()
    data["updatedAt"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(data.get("normal"), dict) and (REPO_ROOT / "normal" / "home-head.json").exists():
        data["normal"]["homeHead"] = "normal/home-head.json"
    if isinstance(data.get("kids"), dict) and (REPO_ROOT / "kids" / "home-head.json").exists():
        data["kids"]["homeHead"] = "kids/home-head.json"
    showcase = build_profile_showcase()
    if showcase.get("normal") or showcase.get("kids"):
        data["profileShowcase"] = showcase
    try:
        import paused_titles as pt
        ids, tmdb_ids = pt.get_paused_keys()
        if ids:
            data["xtreamExcludedIds"] = sorted(ids)
        else:
            data.pop("xtreamExcludedIds", None)
        if tmdb_ids:
            data["xtreamExcludedTmdbIds"] = sorted(tmdb_ids)
        else:
            data.pop("xtreamExcludedTmdbIds", None)
    except Exception:
        pass
    index_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return index_path


def main():
    parser = argparse.ArgumentParser(description="Build home-head bundles and optionally stamp index.json gen SHA.")
    parser.add_argument("--rows", type=int, default=HEAD_ROW_COUNT, help="Number of rows per home-head bundle (default: 8)")
    parser.add_argument("--stamp-gen", type=str, default=None, help="Stamp index.json with this git SHA and homeHead paths")
    parser.add_argument("--only-stamp", action="store_true", help="Only stamp index.json without rebuilding bundles")
    args = parser.parse_args()

    if not args.only_stamp:
        for out in build_all(head_count=args.rows):
            size_kb = out.stat().st_size / 1024.0
            print(f"Built {out.relative_to(REPO_ROOT)} ({size_kb:.1f} KB)")
    if args.stamp_gen or args.only_stamp:
        stamp_index_gen(args.stamp_gen)
        if args.stamp_gen:
            print(f"Stamped index.json with gen={args.stamp_gen}")
        else:
            print("Stamped index.json with profileShowcase")


if __name__ == "__main__":
    main()
