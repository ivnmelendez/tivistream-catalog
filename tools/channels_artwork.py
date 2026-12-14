#!/usr/bin/env python3
"""
Live TV channel banner artwork manager for TiviStream Catalog v2.

Stores channel definitions and R2 WebP banner URLs in `channels_artwork.json`
at the repo root (served by the Cloudflare Worker at `/channels_artwork.json`).

Provides:
  - CRUD helpers for channel rows (name, category, aliases, banner URL).
  - Direct upload of local PNG/JPG/WebP banners converted to 500x281 WebP (q=82)
    on Cloudflare R2 (`channels/<slug>-<hash>.webp`) via `rclone`.
  - Provider-agnostic channel name normalizer & matcher (mirrored in Android/iOS)
    so the Catalog Manager UI can live-test any raw IPTV channel name.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import subprocess
import tempfile
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ARTWORK_PATH = REPO_ROOT / "channels_artwork.json"
INDEX_PATH = REPO_ROOT / "index.json"
DEFAULT_R2_PUBLIC_BASE = "https://pub-3909f19d86d94b8394307a047aca30ea.r2.dev"

DEFAULT_CHANNEL_ROWS = [
    {"id": "futbol", "title": "Fútbol", "section": "sports"},
    {"id": "nba", "title": "NBA", "section": "sports"},
    {"id": "nfl", "title": "NFL", "section": "sports"},
    {"id": "mlb", "title": "MLB", "section": "sports"},
    {"id": "nhl", "title": "NHL", "section": "sports"},
    {"id": "ufc-box-wwe", "title": "UFC / Box / WWE", "section": "sports"},
    {"id": "automovilismo", "title": "F1 / Automovilismo", "section": "sports"},
    {"id": "tenis", "title": "Tenis", "section": "sports"},
    {"id": "deportes-24-7", "title": "Deportes 24/7", "section": "sports"},
    {"id": "entretenimiento", "title": "Entretenimiento", "section": "live_tv"},
    {"id": "peliculas-series", "title": "Películas y Series", "section": "live_tv"},
    {"id": "infantil", "title": "Infantil", "section": "live_tv"},
    {"id": "noticias", "title": "Noticias", "section": "live_tv"},
    {"id": "documentales", "title": "Documentales", "section": "live_tv"},
    {"id": "musica", "title": "Música", "section": "live_tv"},
    {"id": "abiertos", "title": "Abiertos / Nacionales", "section": "live_tv"},
]

CHANNEL_CATEGORIES = [r["title"] for r in DEFAULT_CHANNEL_ROWS]

# Tokens that indicate a distinct sub-channel / sibling network so "ESPN" never steals "ESPN 2" or "ESPN Deportes".
DISTINCT_CHANNEL_MODIFIERS = {
    "2", "3", "4", "5", "6", "7", "8", "9",
    "plus", "premium", "deportes", "extra", "news", "noticias",
    "classic", "action", "family", "mundial", "signature", "pop",
    "comedy", "extreme", "max", "gold", "junior", "jr", "kids",
    "u", "deporte", "xtra", "arena", "golf", "tennis", "f1",
}

COUNTRY_PREFIX_RE = re.compile(
    r"^(?:(?:mx|mex|mexico|us|usa|eeuu|ar|arg|argentina|co|col|colombia|cl|chi|chile|"
    r"pe|per|peru|es|esp|espana|lat|latam|uk|gb|br|bra|brasil|ec|ecu|uy|uru|ve|ven|"
    r"cr|pa|pan|do|dom|gt|hn|sv|ni|py|bo|ca|can|fr|de|it|pt|int|vip|ppv|tv|ch)\s*[:|\-•/]\s*)+",
    re.IGNORECASE,
)

BRACKET_NOISE_RE = re.compile(r"[\[\(][^\]\)]*[\]\)]")
QUALITY_NOISE_RE = re.compile(
    r"\b(?:uhd|fhd|hd|sd|4k|8k|1080p|720p|hevc|h265|h264|60fps|50fps|raw|vip|backup|"
    r"bkp|alt|main|feed|multi|dual|sub|eng|esp|latino|lat|hq|lq|opc\s*\d*|op\s*\d*|opt\s*\d*)\b",
    re.IGNORECASE,
)
TRAILING_REGION_RE = re.compile(
    r"\b(?:mx|mex|mexico|us|usa|ar|arg|argentina|co|col|colombia|cl|chile|pe|peru|"
    r"es|esp|espana|lat|latam|sur|norte|centro|este|oeste|east|west|panregional|pan|caribe)\b",
    re.IGNORECASE,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def detect_r2_public_base() -> str:
    try:
        if INDEX_PATH.exists():
            data = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
            base = str(data.get("imageBaseUrl") or "").strip().rstrip("/")
            if base.startswith("http"):
                return base
    except Exception:
        pass
    return DEFAULT_R2_PUBLIC_BASE


def load_channels_artwork() -> dict:
    empty = {
        "version": 1,
        "updatedAt": "",
        "rows": [dict(r) for r in DEFAULT_CHANNEL_ROWS],
        "channels": [],
    }
    if not ARTWORK_PATH.exists():
        return empty
    try:
        raw = json.loads(ARTWORK_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return empty
        rows = raw.get("rows") if isinstance(raw.get("rows"), list) and raw.get("rows") else [dict(r) for r in DEFAULT_CHANNEL_ROWS]
        channels = raw.get("channels") if isinstance(raw.get("channels"), list) else []
        return {
            "version": int(raw.get("version") or 1),
            "updatedAt": str(raw.get("updatedAt") or ""),
            "rows": rows,
            "channels": channels,
        }
    except Exception:
        return empty


def save_channels_artwork(data: dict) -> dict:
    rows = data.get("rows") if isinstance(data.get("rows"), list) and data.get("rows") else [dict(r) for r in DEFAULT_CHANNEL_ROWS]
    channels = data.get("channels") if isinstance(data.get("channels"), list) else []
    clean = {
        "version": 1,
        "updatedAt": _now_iso(),
        "rows": rows,
        "channels": channels,
    }
    tmp = ARTWORK_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(ARTWORK_PATH)
    return clean


def get_rows() -> list[dict]:
    return load_channels_artwork().get("rows") or [dict(r) for r in DEFAULT_CHANNEL_ROWS]


def add_row(title: str, section: str = "live_tv") -> dict:
    data = load_channels_artwork()
    clean_title = title.strip()
    if not clean_title:
        raise ValueError("El nombre de la fila no puede estar vacío.")
    clean_sec = "sports" if section == "sports" else "live_tv"
    for existing in data["rows"]:
        if str(existing.get("title") or "").strip().lower() == clean_title.lower():
            return existing
    rid = slugify(clean_title)
    existing_ids = {str(r.get("id") or "") for r in data["rows"]}
    if rid in existing_ids:
        i = 2
        while f"{rid}-{i}" in existing_ids:
            i += 1
        rid = f"{rid}-{i}"
    row = {"id": rid, "title": clean_title, "section": clean_sec}
    data["rows"].append(row)
    save_channels_artwork(data)
    return row


def update_row(row_id: str, title: str, section: str = "live_tv") -> dict:
    data = load_channels_artwork()
    rid = str(row_id).strip()
    clean_title = title.strip()
    if not clean_title:
        raise ValueError("El nombre de la fila no puede estar vacío.")
    clean_sec = "sports" if section == "sports" else "live_tv"

    target = next((r for r in data["rows"] if str(r.get("id") or "") == rid), None)
    if target is None:
        raise ValueError(f"No se encontró la fila '{rid}'.")

    for other in data["rows"]:
        if str(other.get("id") or "") != rid and str(other.get("title") or "").strip().lower() == clean_title.lower():
            raise ValueError(f"Ya existe una fila llamada '{clean_title}'.")

    old_title = str(target.get("title") or "").strip()
    target["title"] = clean_title
    target["section"] = clean_sec

    for ch in data["channels"]:
        ch_rid = str(ch.get("rowId") or "").strip()
        ch_cat = str(ch.get("category") or "").strip()
        if ch_rid == rid or (not ch_rid and old_title and ch_cat.lower() == old_title.lower()):
            ch["rowId"] = rid
            ch["category"] = clean_title

    save_channels_artwork(data)
    return dict(target)


def move_row(row_id: str, delta: int) -> bool:
    """Moves a row up (delta=-1) or down (delta=+1) within its section in channels_artwork.json."""
    if delta == 0:
        return False
    data = load_channels_artwork()
    rid = str(row_id).strip()
    rows = data["rows"]
    idx = next((i for i, r in enumerate(rows) if str(r.get("id") or "") == rid), None)
    if idx is None:
        return False

    sec = str(rows[idx].get("section") or "live_tv")
    same_sec_indices = [i for i, r in enumerate(rows) if str(r.get("section") or "live_tv") == sec]
    pos = same_sec_indices.index(idx)
    new_pos = pos + (-1 if delta < 0 else 1)
    if new_pos < 0 or new_pos >= len(same_sec_indices):
        return False

    swap_idx = same_sec_indices[new_pos]
    rows[idx], rows[swap_idx] = rows[swap_idx], rows[idx]
    save_channels_artwork(data)
    return True


def delete_row(row_id: str, delete_channels: bool = False) -> dict:
    data = load_channels_artwork()
    rid = str(row_id).strip()
    target = next((r for r in data["rows"] if str(r.get("id") or "") == rid), None)
    old_title = str(target.get("title") or "").strip() if target else ""
    data["rows"] = [r for r in data["rows"] if str(r.get("id") or "") != rid]
    if delete_channels:
        data["channels"] = [
            ch for ch in data["channels"]
            if not (
                str(ch.get("rowId") or "").strip() == rid
                or (old_title and str(ch.get("category") or "").strip().lower() == old_title.lower())
            )
        ]
    return save_channels_artwork(data)


def slugify(text: str) -> str:
    nfd = unicodedata.normalize("NFD", text)
    no_acc = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")
    no_acc = no_acc.replace("+", " plus ")
    slug = re.sub(r"[^a-z0-9]+", "-", no_acc.lower()).strip("-")
    return slug[:40] or "channel"


def add_or_update_channel(
    *,
    channel_id: str | None,
    name: str,
    category: str,
    aliases: list[str],
    banner: str,
) -> dict:
    data = load_channels_artwork()
    clean_name = name.strip()
    clean_cat = category.strip() or "Deportes 24/7"
    clean_aliases = list(dict.fromkeys(a.strip() for a in aliases if a.strip()))
    clean_banner = banner.strip()

    # Ensure the target row exists in `rows`
    row_obj = next(
        (r for r in data["rows"] if str(r.get("title") or "").strip().lower() == clean_cat.lower()),
        None,
    )
    if row_obj is None:
        rid = slugify(clean_cat)
        existing_rids = {str(r.get("id") or "") for r in data["rows"]}
        if rid in existing_rids:
            i = 2
            while f"{rid}-{i}" in existing_rids:
                i += 1
            rid = f"{rid}-{i}"
        row_obj = {"id": rid, "title": clean_cat}
        data["rows"].append(row_obj)

    cid = (channel_id or "").strip() or slugify(clean_name)
    # Avoid colliding IDs when creating a brand new channel
    existing_ids = {str(c.get("id") or "") for c in data["channels"]}
    if not channel_id and cid in existing_ids:
        i = 2
        while f"{cid}-{i}" in existing_ids:
            i += 1
        cid = f"{cid}-{i}"

    entry = {
        "id": cid,
        "name": clean_name,
        "rowId": row_obj["id"],
        "category": row_obj["title"],
        "aliases": clean_aliases,
        "banner": clean_banner,
        "updatedAt": _now_iso(),
    }

    idx = next((i for i, c in enumerate(data["channels"]) if str(c.get("id") or "") == cid), -1)
    if idx >= 0:
        data["channels"][idx] = entry
    else:
        data["channels"].append(entry)

    # Sort neatly by row order then channel name
    row_order = {str(r.get("title") or ""): i for i, r in enumerate(data["rows"])}
    data["channels"].sort(
        key=lambda c: (row_order.get(str(c.get("category") or ""), 999), str(c.get("name") or "").lower())
    )
    save_channels_artwork(data)
    return entry


def delete_channel(channel_id: str) -> dict:
    data = load_channels_artwork()
    cid = str(channel_id).strip()
    data["channels"] = [c for c in data["channels"] if str(c.get("id") or "") != cid]
    return save_channels_artwork(data)


def count_channels() -> int:
    return len(load_channels_artwork().get("channels") or [])


def convert_banner_500x281_webp(raw_bytes: bytes, quality: int = 82) -> bytes:
    """Converts any local PNG/JPG/WebP into a crisp 500x281 (16:9) WebP (~15-25 KB)."""
    from PIL import Image

    with Image.open(io.BytesIO(raw_bytes)) as img:
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGB")
        target_w, target_h = 500, 281
        w, h = img.size
        target_ratio = target_w / float(target_h)
        cur_ratio = w / float(h) if h > 0 else target_ratio

        # Center-crop to 16:9 only if aspect ratio differs noticeably
        if abs(cur_ratio - target_ratio) > 0.03:
            if cur_ratio > target_ratio:
                new_w = max(1, round(h * target_ratio))
                left = (w - new_w) // 2
                img = img.crop((left, 0, left + new_w, h))
            else:
                new_h = max(1, round(w / target_ratio))
                top = (h - new_h) // 2
                img = img.crop((0, top, w, top + new_h))

        if img.size != (target_w, target_h):
            img = img.resize((target_w, target_h), Image.Resampling.LANCZOS)

        out = io.BytesIO()
        img.save(out, format="WEBP", quality=quality, method=4)
        return out.getvalue()


def upload_channel_banner_to_r2(local_image_path: str | Path, slug_hint: str = "channel") -> str:
    """
    Converts a local image to 500x281 WebP and uploads it to
    `r2:tivistream-images/channels/<slug>-<hash>.webp` via `rclone`.
    """
    import build_r2_images as br2

    src = Path(local_image_path)
    if not src.exists():
        raise FileNotFoundError(f"No existe el archivo: {src}")
    rclone_bin = br2._find_rclone()
    if not rclone_bin:
        raise RuntimeError("No se encontró `rclone` en PATH ni en /opt/homebrew/bin/rclone.")

    webp_bytes = convert_banner_500x281_webp(src.read_bytes(), quality=82)
    digest = hashlib.md5(webp_bytes).hexdigest()[:8]
    clean_slug = slugify(slug_hint or src.stem)
    object_key = f"channels/{clean_slug}-{digest}.webp"

    with tempfile.TemporaryDirectory(prefix="tivi_chan_r2_") as tmpdir:
        out_file = Path(tmpdir) / f"{clean_slug}-{digest}.webp"
        out_file.write_bytes(webp_bytes)
        res = subprocess.run(
            [
                rclone_bin,
                "copyto",
                str(out_file),
                f"{br2.DEFAULT_RCLONE_REMOTE}:{br2.DEFAULT_BUCKET}/{object_key}",
                "--s3-no-check-bucket",
                "--header-upload",
                f"Cache-Control: {br2.IMMUTABLE_CACHE_CONTROL}",
            ],
            capture_output=True,
            text=True,
        )
        if res.returncode != 0:
            err_tail = (res.stderr or res.stdout or "").strip().splitlines()[-3:]
            raise RuntimeError("rclone falló: " + " | ".join(err_tail))

    return f"{detect_r2_public_base()}/{object_key}"


def normalize_channel_name(raw: str) -> str:
    """Cleans provider noise (flags, country prefixes, HD/4K/VIP tags, brackets) and splits stuck digits."""
    s = raw.strip()
    if not s:
        return ""
    # Strip leading emojis / non-ASCII symbols
    i = 0
    while i < len(s) and not s[i].isascii():
        i += 1
    s = s[i:].strip()
    s = BRACKET_NOISE_RE.sub(" ", s)
    s = COUNTRY_PREFIX_RE.sub("", s)
    # Preserve "+" as " plus " so ESPN+ / Star+ / Disney+ stay distinct
    s = s.replace("+", " plus ")
    # Strip accents
    nfd = unicodedata.normalize("NFD", s)
    s = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn").lower()
    # Replace punctuation with spaces
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    # Split stuck trailing digits: "espn2" -> "espn 2", "hbo2" -> "hbo 2", "foxsports1" -> "foxsports 1"
    s = re.sub(r"([a-z])(\d+)\b", r"\1 \2", s)
    # Remove quality/feed tags
    s = QUALITY_NOISE_RE.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def strip_region_tokens(norm: str) -> str:
    stripped = TRAILING_REGION_RE.sub(" ", norm)
    return re.sub(r"\s+", " ", stripped).strip()


def match_channel_name(raw_name: str, channels: list[dict] | None = None) -> dict | None:
    """
    Matches a raw IPTV channel name against `channels_artwork.json`.
    Exact normalized match wins first; otherwise longest word-boundary key wins
    while preventing a base network (e.g. "espn") from stealing numbered/sub-brand
    channels (e.g. "espn 2" or "espn deportes").
    """
    if channels is None:
        channels = load_channels_artwork().get("channels") or []
    if not channels:
        return None

    norm_full = normalize_channel_name(raw_name)
    if not norm_full:
        return None
    norm_no_region = strip_region_tokens(norm_full)

    # Build (normalized_key, channel_entry) pairs
    candidates: list[tuple[str, dict]] = []
    for ch in channels:
        keys = [str(ch.get("name") or "")] + [str(a) for a in (ch.get("aliases") or [])]
        for k in keys:
            nk = normalize_channel_name(k)
            if nk:
                candidates.append((nk, ch))

    # 1. Exact match (with/without region words, and space-collapsed for "FOXSPORTS1" == "Fox Sports 1")
    compact_full = norm_full.replace(" ", "")
    compact_no_reg = norm_no_region.replace(" ", "")
    for nk, ch in candidates:
        nk_compact = nk.replace(" ", "")
        if (
            norm_full == nk
            or (norm_no_region and norm_no_region == nk)
            or (compact_full and compact_full == nk_compact)
            or (compact_no_reg and compact_no_reg == nk_compact)
        ):
            return ch

    # 2. Longest word-boundary match first
    candidates.sort(key=lambda pair: len(pair[0]), reverse=True)
    padded_full = f" {norm_full} "
    padded_no_reg = f" {norm_no_region} " if norm_no_region else ""

    for nk, ch in candidates:
        target = None
        if f" {nk} " in padded_no_reg:
            target = norm_no_region
        elif f" {nk} " in padded_full:
            target = norm_full
        if target is None:
            continue

        # Check remaining tokens after removing matched key
        remainder = target.replace(nk, " ", 1).strip()
        rem_tokens = [t for t in remainder.split() if t]
        # Reject if remainder contains a distinct sibling modifier (e.g. "2", "3", "deportes", "plus")
        if any(t in DISTINCT_CHANNEL_MODIFIERS for t in rem_tokens):
            continue
        return ch

    return None


# ── Local-only Xtream Codes helper (stored strictly inside `.cache/`, never committed) ──
CACHE_DIR = REPO_ROOT / ".cache"
XTREAM_CREDS_PATH = CACHE_DIR / "xtream_local.json"
XTREAM_LIVE_CACHE_PATH = CACHE_DIR / "xtream_live_channels.json"


def _normalize_xtream_host(raw_host: str) -> str:
    h = raw_host.strip().rstrip("/")
    if not h:
        return ""
    if not h.startswith("http://") and not h.startswith("https://"):
        h = "http://" + h
    return h


def load_xtream_creds() -> dict:
    if not XTREAM_CREDS_PATH.exists():
        return {"host": "", "username": "", "password": ""}
    try:
        raw = json.loads(XTREAM_CREDS_PATH.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {
                "host": str(raw.get("host") or "").strip(),
                "username": str(raw.get("username") or "").strip(),
                "password": str(raw.get("password") or "").strip(),
            }
    except Exception:
        pass
    return {"host": "", "username": "", "password": ""}


def save_xtream_creds(host: str, username: str, password: str) -> dict:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    clean = {
        "host": _normalize_xtream_host(host),
        "username": username.strip(),
        "password": password.strip(),
    }
    tmp = XTREAM_CREDS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(XTREAM_CREDS_PATH)
    try:
        XTREAM_CREDS_PATH.chmod(0o600)
    except Exception:
        pass
    return clean


def sync_xtream_live_channels(host: str, username: str, password: str) -> list[dict]:
    """Fetches live categories + streams from Xtream Codes and caches them locally in `.cache/`."""
    import requests

    base = _normalize_xtream_host(host)
    if not base or not username.strip() or not password.strip():
        raise ValueError("Completa Host, Usuario y Contraseña de Xtream Codes.")

    api = f"{base}/player_api.php"
    params_base = {"username": username.strip(), "password": password.strip()}
    headers = {"User-Agent": "TiviStream-Catalog-Manager/2.0"}

    cat_map: dict[str, str] = {}
    try:
        r_cat = requests.get(api, params={**params_base, "action": "get_live_categories"}, headers=headers, timeout=20)
        if r_cat.ok:
            cats = r_cat.json()
            if isinstance(cats, list):
                for c in cats:
                    if isinstance(c, dict):
                        cid = str(c.get("category_id") or "").strip()
                        cname = str(c.get("category_name") or "").strip()
                        if cid:
                            cat_map[cid] = cname
    except Exception:
        pass

    r_streams = requests.get(api, params={**params_base, "action": "get_live_streams"}, headers=headers, timeout=35)
    r_streams.raise_for_status()
    raw_streams = r_streams.json()
    if not isinstance(raw_streams, list):
        raise RuntimeError("Respuesta inesperada del servidor Xtream (revisa host/usuario/contraseña).")

    channels: list[dict] = []
    for st in raw_streams:
        if not isinstance(st, dict):
            continue
        name = str(st.get("name") or "").strip()
        if not name:
            continue
        cid = str(st.get("category_id") or "").strip()
        channels.append({
            "stream_id": int(st.get("stream_id") or 0),
            "name": name,
            "category_id": cid,
            "category_name": cat_map.get(cid, ""),
        })

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "syncedAt": _now_iso(),
        "count": len(channels),
        "channels": channels,
    }
    tmp = XTREAM_LIVE_CACHE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(XTREAM_LIVE_CACHE_PATH)
    return channels


def load_cached_xtream_channels() -> tuple[list[dict], str]:
    if not XTREAM_LIVE_CACHE_PATH.exists():
        return [], ""
    try:
        raw = json.loads(XTREAM_LIVE_CACHE_PATH.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("channels"), list):
            return raw["channels"], str(raw.get("syncedAt") or "")
    except Exception:
        pass
    return [], ""


def compute_provider_matches(
    artwork_channels: list[dict],
    xtream_channels: list[dict],
) -> dict[str, list[str]]:
    """Returns `{artwork_channel_id: [matched_provider_channel_names]}`."""
    matches: dict[str, list[str]] = {}
    if not artwork_channels or not xtream_channels:
        return matches
    for xch in xtream_channels:
        raw_name = str(xch.get("name") or "")
        if not raw_name:
            continue
        hit = match_channel_name(raw_name, artwork_channels)
        if hit is not None:
            cid = str(hit.get("id") or "")
            if cid:
                matches.setdefault(cid, []).append(raw_name)
    return matches


def suggest_clean_channel_name(raw_name: str) -> str:
    """Turns a raw provider name like '🇲🇽 MX | ESPN 2 FHD [VIP]' into a clean suggested title like 'ESPN 2'."""
    norm = strip_region_tokens(normalize_channel_name(raw_name)) or normalize_channel_name(raw_name)
    if not norm:
        return raw_name.strip()
    acronyms = {
        "espn", "nba", "nfl", "mlb", "nhl", "ufc", "wwe", "hbo", "tnt", "tudn",
        "cnn", "bbc", "cbs", "nbc", "abc", "fox", "f1", "dazn", "amc", "axn",
        "mtv", "vh1", "tyc", "tv", "fx", "fxx", "syfy", "usa", "tbs", "a&e",
    }
    words = []
    for tok in norm.split():
        if tok in acronyms:
            words.append(tok.upper())
        else:
            words.append(tok.capitalize())
    return " ".join(words)
