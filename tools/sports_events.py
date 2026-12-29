#!/usr/bin/env python3
"""
Sports "Eventos de hoy" overrides manager for TiviStream Catalog v2.

Persists manual overrides in `sports_overrides.json` at the repo root so the
Cloudflare Worker (`worker/src/index.ts`) merges them automatically into
`/sports/today.json` for Android TV, iOS, and tvOS:
  - `hiddenIds`: hide finished or unwanted events immediately.
  - `pinnedIds`: float priority events (finals, PPVs) to the top / Hero.
  - `overrides`: per-event overrides (`thumb`, `durationMinutes`, `forceLive`, `event`, `league`).
  - `customEvents`: manually created events when TheSportsDB does not list them.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent
OVERRIDES_PATH = REPO_ROOT / "sports_overrides.json"
INDEX_PATH = REPO_ROOT / "index.json"
CACHE_DIR = REPO_ROOT / ".cache"
XTREAM_CONFIG_PATH = CACHE_DIR / "xtream_sports_config.json"
XTREAM_CHANNELS_CACHE_PATH = CACHE_DIR / "xtream_live_channels.json"
DEFAULT_WORKER_ORIGIN = "https://tivistream-catalog-cdn.community-addons.workers.dev"
DEFAULT_R2_PUBLIC_BASE = "https://pub-3909f19d86d94b8394307a047aca30ea.r2.dev"

SPORT_CHOICES = [
    ("Soccer", "Fútbol"),
    ("Basketball", "Básquetbol"),
    ("American Football", "Fútbol Americano"),
    ("Ice Hockey", "Hockey"),
    ("Baseball", "Béisbol"),
    ("Fighting", "UFC / Box / WWE"),
    ("Motorsport", "Automovilismo"),
    ("Tennis", "Tenis"),
]

DEFAULT_DURATION_BY_SPORT = {
    "Soccer": 180,
    "Basketball": 195,
    "Ice Hockey": 195,
    "American Football": 240,
    "Baseball": 240,
    "Fighting": 240,
    "Motorsport": 240,
    "Tennis": 180,
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def detect_worker_origin() -> str:
    env_url = os.environ.get("TIVISTREAM_CATALOG_URL", "").strip()
    if env_url.startswith("http"):
        p = urlparse(env_url)
        return f"{p.scheme}://{p.netloc}"
    local_props = Path("/Users/ivn/Developer/Nuvio-Echo/local.properties")
    if local_props.exists():
        for line in local_props.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.strip().startswith("REMOTE_CONFIG_URL="):
                raw = line.split("=", 1)[1].strip()
                if raw.startswith("http"):
                    p = urlparse(raw)
                    return f"{p.scheme}://{p.netloc}"
    return DEFAULT_WORKER_ORIGIN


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


def load_overrides() -> dict:
    empty = {
        "version": 1,
        "updatedAt": "",
        "hiddenIds": [],
        "pinnedIds": [],
        "overrides": {},
        "customEvents": [],
    }
    if not OVERRIDES_PATH.exists():
        return empty
    try:
        raw = json.loads(OVERRIDES_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return empty
        return {
            "version": int(raw.get("version") or 1),
            "updatedAt": str(raw.get("updatedAt") or ""),
            "hiddenIds": [str(x).strip() for x in (raw.get("hiddenIds") or []) if str(x).strip()],
            "pinnedIds": [str(x).strip() for x in (raw.get("pinnedIds") or []) if str(x).strip()],
            "overrides": dict(raw.get("overrides") or {}) if isinstance(raw.get("overrides"), dict) else {},
            "customEvents": list(raw.get("customEvents") or []) if isinstance(raw.get("customEvents"), list) else [],
        }
    except Exception:
        return empty


def save_overrides(data: dict) -> dict:
    clean = {
        "version": 1,
        "updatedAt": _now_iso(),
        "hiddenIds": sorted({str(x).strip() for x in (data.get("hiddenIds") or []) if str(x).strip()}),
        "pinnedIds": list(dict.fromkeys(str(x).strip() for x in (data.get("pinnedIds") or []) if str(x).strip())),
        "overrides": data.get("overrides") if isinstance(data.get("overrides"), dict) else {},
        "customEvents": data.get("customEvents") if isinstance(data.get("customEvents"), list) else [],
    }
    tmp = OVERRIDES_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(OVERRIDES_PATH)
    return clean


def fetch_worker_events(bypass_cache: bool = True) -> tuple[list[dict], str]:
    """Fetches `/sports/today.json` from the live Cloudflare Worker. Returns (events, generatedAt)."""
    import time
    import requests

    origin = detect_worker_origin().rstrip("/")
    url = f"{origin}/sports/today.json"
    if bypass_cache:
        url += f"?refresh=1&t={int(time.time())}"
    headers = {"Accept": "application/json"}
    if bypass_cache:
        headers["Cache-Control"] = "no-cache"
    resp = requests.get(url, headers=headers, timeout=20)
    resp.raise_for_status()
    payload = resp.json()
    events = payload.get("events") if isinstance(payload, dict) else []
    generated_at = str(payload.get("generatedAt") or "") if isinstance(payload, dict) else ""
    return (events if isinstance(events, list) else []), generated_at


def toggle_hide(event_id: str) -> bool:
    """Toggles hidden state for `event_id`. Returns True if now hidden."""
    data = load_overrides()
    eid = str(event_id).strip()
    hidden = set(data["hiddenIds"])
    if eid in hidden:
        hidden.remove(eid)
        now_hidden = False
    else:
        hidden.add(eid)
        data["pinnedIds"] = [x for x in data["pinnedIds"] if x != eid]
        now_hidden = True
    data["hiddenIds"] = sorted(hidden)
    save_overrides(data)
    return now_hidden


def toggle_pin(event_id: str) -> bool:
    """Toggles Hero pin state for `event_id`. Returns True if now pinned."""
    data = load_overrides()
    eid = str(event_id).strip()
    pinned = list(data["pinnedIds"])
    if eid in pinned:
        pinned = [x for x in pinned if x != eid]
        now_pinned = False
    else:
        pinned.insert(0, eid)
        data["hiddenIds"] = [x for x in data["hiddenIds"] if x != eid]
        now_pinned = True
    data["pinnedIds"] = pinned
    # Also sync `pinned` flag if it's a custom event
    for ce in data["customEvents"]:
        if str(ce.get("id") or "") == eid:
            ce["pinned"] = now_pinned
    save_overrides(data)
    return now_pinned


def set_event_override(
    event_id: str,
    *,
    thumb: str | None = None,
    duration_minutes: int | None = None,
    force_live: bool = False,
    event_title: str | None = None,
    league: str | None = None,
    pinned: bool | None = None,
    channels: list[str] | None = None,
) -> dict:
    data = load_overrides()
    eid = str(event_id).strip()
    ov: dict = {}
    if thumb and thumb.strip():
        ov["thumb"] = thumb.strip()
    if duration_minutes and int(duration_minutes) > 0:
        ov["durationMinutes"] = int(duration_minutes)
    if force_live:
        ov["forceLive"] = True
    if event_title and event_title.strip():
        ov["event"] = event_title.strip()
    if league and league.strip():
        ov["league"] = league.strip()
    clean_channels = list(dict.fromkeys(str(c).strip() for c in (channels or []) if str(c).strip()))
    if clean_channels:
        ov["channels"] = clean_channels

    if ov:
        data["overrides"][eid] = ov
    else:
        data["overrides"].pop(eid, None)

    if pinned is True and eid not in data["pinnedIds"]:
        data["pinnedIds"].insert(0, eid)
    elif pinned is False and eid in data["pinnedIds"]:
        data["pinnedIds"] = [x for x in data["pinnedIds"] if x != eid]

    return save_overrides(data)


def clear_event_override(event_id: str) -> dict:
    data = load_overrides()
    eid = str(event_id).strip()
    data["overrides"].pop(eid, None)
    data["pinnedIds"] = [x for x in data["pinnedIds"] if x != eid]
    data["hiddenIds"] = [x for x in data["hiddenIds"] if x != eid]
    return save_overrides(data)


def make_custom_event_id(title: str, date_str: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:32] or "event"
    short_hash = hashlib.md5(f"{title}|{date_str}|{_now_iso()}".encode("utf-8")).hexdigest()[:6]
    return f"custom-{date_str.replace('-', '')}-{slug}-{short_hash}"


def add_or_update_custom_event(
    *,
    event_id: str | None,
    home: str,
    away: str,
    title: str,
    sport: str,
    league: str,
    local_dt: datetime,
    duration_minutes: int,
    thumb: str,
    pinned: bool,
    force_live: bool,
    channels: list[str] | None = None,
) -> dict:
    data = load_overrides()
    utc_dt = local_dt.astimezone(timezone.utc)
    date_str = utc_dt.strftime("%Y-%m-%d")
    time_str = utc_dt.strftime("%H:%M:%S")
    ts_str = utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    clean_home = home.strip()
    clean_away = away.strip()
    clean_title = title.strip() or (f"{clean_home} vs {clean_away}" if clean_home and clean_away else clean_home or clean_away)
    eid = (event_id or "").strip() or make_custom_event_id(clean_title, date_str)
    clean_channels = list(dict.fromkeys(str(c).strip() for c in (channels or []) if str(c).strip()))

    entry = {
        "id": eid,
        "event": clean_title,
        "home": clean_home,
        "away": clean_away,
        "sport": sport.strip() or "Soccer",
        "league": league.strip(),
        "leagueId": "",
        "date": date_str,
        "time": time_str,
        "timestamp": ts_str,
        "thumb": thumb.strip(),
        "homeBadge": "",
        "awayBadge": "",
        "homeScore": None,
        "awayScore": None,
        "status": "LIVE" if force_live else "",
        "isLive": bool(force_live),
        "durationMinutes": int(duration_minutes) if duration_minutes > 0 else 180,
        "pinned": bool(pinned),
    }
    if clean_channels:
        entry["channels"] = clean_channels

    existing_idx = next((i for i, e in enumerate(data["customEvents"]) if str(e.get("id") or "") == eid), -1)
    if existing_idx >= 0:
        data["customEvents"][existing_idx] = entry
    else:
        data["customEvents"].insert(0, entry)

    if pinned and eid not in data["pinnedIds"]:
        data["pinnedIds"].insert(0, eid)
    elif not pinned and eid in data["pinnedIds"]:
        data["pinnedIds"] = [x for x in data["pinnedIds"] if x != eid]
    data["hiddenIds"] = [x for x in data["hiddenIds"] if x != eid]

    save_overrides(data)
    return entry


def delete_custom_event(event_id: str) -> dict:
    data = load_overrides()
    eid = str(event_id).strip()
    data["customEvents"] = [e for e in data["customEvents"] if str(e.get("id") or "") != eid]
    data["pinnedIds"] = [x for x in data["pinnedIds"] if x != eid]
    data["hiddenIds"] = [x for x in data["hiddenIds"] if x != eid]
    data["overrides"].pop(eid, None)
    return save_overrides(data)


def prune_stale_overrides(live_event_ids: set[str]) -> int:
    """Removes custom events older than 36h and hidden/pinned/override IDs no longer in the live feed."""
    data = load_overrides()
    now_utc = datetime.now(timezone.utc)
    cutoff = now_utc - timedelta(hours=36)
    removed = 0

    kept_custom = []
    custom_ids = set()
    for ce in data["customEvents"]:
        ts = str(ce.get("timestamp") or "").strip()
        keep = True
        if ts:
            try:
                dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                if dt < cutoff:
                    keep = False
            except Exception:
                pass
        if keep:
            kept_custom.append(ce)
            custom_ids.add(str(ce.get("id") or ""))
        else:
            removed += 1
    data["customEvents"] = kept_custom

    valid_ids = live_event_ids | custom_ids
    if live_event_ids:
        before_h = len(data["hiddenIds"])
        data["hiddenIds"] = [eid for eid in data["hiddenIds"] if eid in valid_ids]
        removed += before_h - len(data["hiddenIds"])

        before_p = len(data["pinnedIds"])
        data["pinnedIds"] = [eid for eid in data["pinnedIds"] if eid in valid_ids]
        removed += before_p - len(data["pinnedIds"])

        stale_ov = [eid for eid in list(data["overrides"].keys()) if eid not in valid_ids]
        for eid in stale_ov:
            data["overrides"].pop(eid, None)
            removed += 1

    save_overrides(data)
    return removed


def upload_sports_banner_to_r2(local_image_path: str | Path, slug_hint: str = "event") -> str:
    """
    Converts a local PNG/JPG/WebP banner to 1280px WebP (q=82) and uploads it to
    `r2:tivistream-images/sports/<slug>-<hash>.webp` via `rclone`.
    Returns the public R2 URL.
    """
    import build_r2_images as br2

    src = Path(local_image_path)
    if not src.exists():
        raise FileNotFoundError(f"No existe el archivo: {src}")
    rclone_bin = br2._find_rclone()
    if not rclone_bin:
        raise RuntimeError("No se encontró `rclone` en PATH ni en /opt/homebrew/bin/rclone.")

    raw_bytes = src.read_bytes()
    webp_bytes = br2.convert_to_webp(raw_bytes, target_width=1280, quality=82)
    digest = hashlib.md5(webp_bytes).hexdigest()[:10]
    clean_slug = re.sub(r"[^a-z0-9]+", "-", (slug_hint or src.stem).lower()).strip("-")[:36] or "banner"
    object_key = f"sports/{clean_slug}-{digest}.webp"

    with tempfile.TemporaryDirectory(prefix="tivi_sport_r2_") as tmpdir:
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


def parse_event_local_dt(ev: dict) -> datetime | None:
    ts = str(ev.get("timestamp") or "").strip()
    if ts:
        try:
            iso = ts if (ts.endswith("Z") or "+" in ts) else f"{ts}Z"
            return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone()
        except Exception:
            pass
    d = str(ev.get("date") or "").strip()
    t = str(ev.get("time") or "").strip()
    if d and t:
        try:
            clean_t = t.split("+")[0].rstrip("Z")
            return datetime.fromisoformat(f"{d}T{clean_t}+00:00").astimezone()
        except Exception:
            pass
    return None


def format_local_time_label(ev: dict) -> str:
    dt = parse_event_local_dt(ev)
    if dt is None:
        return str(ev.get("date") or "—")
    today = datetime.now().astimezone().date()
    time_part = dt.strftime("%I:%M %p").lstrip("0").lower()
    if dt.date() == today:
        return f"Hoy {time_part}"
    if dt.date() == today + timedelta(days=1):
        return f"Mañana {time_part}"
    if dt.date() == today - timedelta(days=1):
        return f"Ayer {time_part}"
    return dt.strftime("%d/%m ") + time_part


def count_active_overrides() -> int:
    data = load_overrides()
    return (
        len(data.get("hiddenIds") or [])
        + len(data.get("pinnedIds") or [])
        + len(data.get("overrides") or {})
        + len(data.get("customEvents") or [])
    )


# --- Local Xtream Codes credentials & live channels cache (never committed; stored in .cache/) ---


def load_xtream_config() -> dict:
    empty = {"server": "", "username": "", "password": ""}
    if not XTREAM_CONFIG_PATH.exists():
        return empty
    try:
        raw = json.loads(XTREAM_CONFIG_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return empty
        return {
            "server": str(raw.get("server") or "").strip().rstrip("/"),
            "username": str(raw.get("username") or "").strip(),
            "password": str(raw.get("password") or "").strip(),
        }
    except Exception:
        return empty


def save_xtream_config(server: str, username: str, password: str) -> dict:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    clean = {
        "server": str(server or "").strip().rstrip("/"),
        "username": str(username or "").strip(),
        "password": str(password or "").strip(),
    }
    tmp = XTREAM_CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(XTREAM_CONFIG_PATH)
    return clean


def load_cached_xtream_channels() -> dict:
    empty = {"fetchedAt": "", "server": "", "channels": []}
    if not XTREAM_CHANNELS_CACHE_PATH.exists():
        return empty
    try:
        raw = json.loads(XTREAM_CHANNELS_CACHE_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return empty
        channels = raw.get("channels") if isinstance(raw.get("channels"), list) else []
        return {
            "fetchedAt": str(raw.get("fetchedAt") or ""),
            "server": str(raw.get("server") or ""),
            "channels": channels,
        }
    except Exception:
        return empty


def refresh_xtream_channels(
    server: str | None = None,
    username: str | None = None,
    password: str | None = None,
) -> dict:
    """
    Fetches live categories + live streams from the configured Xtream Codes server
    and caches them locally in `.cache/xtream_live_channels.json`.
    Only called when the user explicitly clicks the refresh/update button.
    """
    import requests

    cfg = load_xtream_config()
    srv = (server if server is not None else cfg["server"]).strip().rstrip("/")
    usr = (username if username is not None else cfg["username"]).strip()
    pwd = (password if password is not None else cfg["password"]).strip()
    if not srv or not usr or not pwd:
        raise ValueError("Faltan credenciales de Xtream Codes (Servidor, Usuario o Contraseña).")
    if not srv.startswith("http://") and not srv.startswith("https://"):
        srv = "http://" + srv

    base_url = f"{srv}/player_api.php"
    headers = {"User-Agent": "TiviStreamCatalogManager/2.0"}

    cat_map: dict[str, str] = {}
    try:
        r_cat = requests.get(
            base_url,
            params={"username": usr, "password": pwd, "action": "get_live_categories"},
            headers=headers,
            timeout=25,
        )
        r_cat.raise_for_status()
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

    r_streams = requests.get(
        base_url,
        params={"username": usr, "password": pwd, "action": "get_live_streams"},
        headers=headers,
        timeout=45,
    )
    r_streams.raise_for_status()
    streams = r_streams.json()
    if not isinstance(streams, list):
        raise RuntimeError("El servidor Xtream no devolvió una lista válida de canales en vivo.")

    channels: list[dict] = []
    for s in streams:
        if not isinstance(s, dict):
            continue
        name = str(s.get("name") or "").strip()
        if not name:
            continue
        cid = str(s.get("category_id") or "").strip()
        channels.append(
            {
                "id": str(s.get("stream_id") or "").strip(),
                "name": name,
                "category": cat_map.get(cid, ""),
            }
        )

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "fetchedAt": _now_iso(),
        "server": srv,
        "channels": channels,
    }
    tmp = XTREAM_CHANNELS_CACHE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(XTREAM_CHANNELS_CACHE_PATH)
    return payload
