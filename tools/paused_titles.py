#!/usr/bin/env python3
"""
Persistent Stand-by / Paused titles manager (Xtream-only) for tivistream-catalog.

Stores paused movies/series metadata in `paused_titles.json` at the repo root and
stamps `xtreamExcludedIds` / `xtreamExcludedTmdbIds` into `index.json`.

Non-destructive by design: `rows/*.json` and `home-head.json` are NEVER modified,
so Addon-mode clients keep seeing every title normally while Xtream clients
(Android TV, iOS, tvOS) hide paused titles until the user clicks "Reanudar".
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

TOOLS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOLS_DIR.parent
ROWS_DIR = REPO_ROOT / "rows"
PAUSED_FILE = REPO_ROOT / "paused_titles.json"
INDEX_FILE = REPO_ROOT / "index.json"


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm_id(val) -> str:
    return str(val or "").strip()


def _norm_tmdb_id(val) -> int | None:
    if val is None or val == "":
        return None
    try:
        n = int(val)
        return n if n > 0 else None
    except (TypeError, ValueError):
        return None


def load_paused_entries() -> list[dict]:
    if not PAUSED_FILE.exists():
        return []
    try:
        data = json.loads(PAUSED_FILE.read_text(encoding="utf-8"))
        items = data.get("paused") if isinstance(data, dict) else data
        if isinstance(items, list):
            return [x for x in items if isinstance(x, dict) and _norm_id(x.get("id"))]
    except Exception:
        pass
    return []


def save_paused_entries(entries: list[dict]) -> None:
    payload = {
        "mode": "xtream_only",
        "updatedAt": _now_iso(),
        "paused": entries,
    }
    tmp = PAUSED_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(PAUSED_FILE)


def get_paused_keys(entries: list[dict] | None = None) -> tuple[set[str], set[int]]:
    items = entries if entries is not None else load_paused_entries()
    ids: set[str] = set()
    tmdb_ids: set[int] = set()
    for e in items:
        eid = _norm_id(e.get("id"))
        if eid:
            ids.add(eid)
        tid = _norm_tmdb_id(e.get("tmdb_id"))
        if tid is not None:
            tmdb_ids.add(tid)
    return ids, tmdb_ids


def is_item_paused(item: dict, paused_ids: set[str], paused_tmdb_ids: set[int]) -> bool:
    iid = _norm_id(item.get("id"))
    if iid and iid in paused_ids:
        return True
    tid = _norm_tmdb_id(item.get("tmdb_id"))
    if tid is not None and tid in paused_tmdb_ids:
        return True
    return False


def index_catalog_titles() -> list[dict]:
    """
    Scans all `rows/*.json` and returns unique movies/series with their poster, metadata,
    and list of row files where they appear.
    """
    by_id: dict[str, dict] = {}
    if not ROWS_DIR.exists():
        return []
    for path in sorted(ROWS_DIR.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        row_name = path.stem
        for item in data.get("items") or []:
            if not isinstance(item, dict):
                continue
            iid = _norm_id(item.get("id"))
            if not iid:
                continue
            entry = by_id.get(iid)
            if entry is None:
                entry = {
                    "id": iid,
                    "tmdb_id": _norm_tmdb_id(item.get("tmdb_id")),
                    "type": str(item.get("type") or "movie").lower(),
                    "title": str(item.get("title") or "").strip(),
                    "title_es": str(item.get("title_es") or "").strip(),
                    "year": item.get("year"),
                    "poster": str(item.get("poster") or "").strip(),
                    "rows": [row_name],
                }
                by_id[iid] = entry
            else:
                if row_name not in entry["rows"]:
                    entry["rows"].append(row_name)
                if not entry["poster"] and item.get("poster"):
                    entry["poster"] = str(item.get("poster")).strip()
                if not entry["title_es"] and item.get("title_es"):
                    entry["title_es"] = str(item.get("title_es")).strip()
    result = list(by_id.values())
    result.sort(key=lambda x: ((x.get("title_es") or x.get("title") or "").lower(), -(x.get("year") or 0)))
    return result


def sync_exclusions_to_index(
    log_fn: Callable[[str], None] | None = None,
) -> tuple[int, int]:
    """
    Writes `xtreamExcludedIds` and `xtreamExcludedTmdbIds` from `paused_titles.json`
    into `index.json` without modifying any `rows/*.json` file.
    Returns `(num_ids, num_tmdb_ids)`.
    """
    if not INDEX_FILE.exists():
        return 0, 0
    entries = load_paused_entries()
    ids, tmdb_ids = get_paused_keys(entries)
    sorted_ids = sorted(ids)
    sorted_tids = sorted(tmdb_ids)

    data = json.loads(INDEX_FILE.read_text(encoding="utf-8"))
    prev_ids = data.get("xtreamExcludedIds") or []
    prev_tids = data.get("xtreamExcludedTmdbIds") or []

    changed = (prev_ids != sorted_ids) or (prev_tids != sorted_tids)
    if sorted_ids:
        data["xtreamExcludedIds"] = sorted_ids
    else:
        data.pop("xtreamExcludedIds", None)

    if sorted_tids:
        data["xtreamExcludedTmdbIds"] = sorted_tids
    else:
        data.pop("xtreamExcludedTmdbIds", None)

    if changed:
        data["updatedAt"] = _now_iso()
        tmp = INDEX_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(INDEX_FILE)

    if log_fn and (sorted_ids or changed):
        log_fn(
            f"==> Stand-by (Solo Xtream): {len(sorted_ids)} IDs / {len(sorted_tids)} TMDB IDs "
            f"sincronizados en index.json."
        )
    return len(sorted_ids), len(sorted_tids)


def pause_title(meta: dict) -> int:
    """
    Adds `meta` to `paused_titles.json` and syncs `xtreamExcludedIds` /
    `xtreamExcludedTmdbIds` into `index.json` (rows/*.json remain untouched).
    Returns number of rows where this title currently appears.
    """
    iid = _norm_id(meta.get("id"))
    tid = _norm_tmdb_id(meta.get("tmdb_id"))
    if not iid:
        return 0

    entries = load_paused_entries()
    existing_idx = next(
        (
            idx
            for idx, e in enumerate(entries)
            if _norm_id(e.get("id")) == iid or (tid is not None and _norm_tmdb_id(e.get("tmdb_id")) == tid)
        ),
        None,
    )

    rows_list = list(meta.get("rows") or [])
    record = {
        "id": iid,
        "tmdb_id": tid,
        "type": str(meta.get("type") or "movie").lower(),
        "title": str(meta.get("title") or "").strip(),
        "title_es": str(meta.get("title_es") or "").strip(),
        "year": meta.get("year"),
        "poster": str(meta.get("poster") or "").strip(),
        "rows_count": len(rows_list),
        "paused_at": _now_iso(),
    }
    if existing_idx is not None:
        entries[existing_idx] = record
    else:
        entries.insert(0, record)
    save_paused_entries(entries)
    sync_exclusions_to_index()
    return len(rows_list)


def resume_title(item_id: str) -> bool:
    """
    Removes `item_id` from `paused_titles.json` and updates `index.json`.
    Because `rows/*.json` were never modified, the title becomes visible again in
    Xtream clients as soon as `index.json` is pushed.
    """
    iid = _norm_id(item_id)
    entries = load_paused_entries()
    remaining = [e for e in entries if _norm_id(e.get("id")) != iid]
    if len(remaining) == len(entries):
        return False

    save_paused_entries(remaining)
    sync_exclusions_to_index()
    return True
