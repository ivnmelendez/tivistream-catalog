#!/usr/bin/env python3
"""
Incremental pre-baked WebP image pipeline for Cloudflare R2.

Scans all catalog row JSON files (`rows/*.json`), extracts unique TMDB poster and
backdrop URLs, downloads only newly seen assets, converts them locally on macOS to
WebP using the shared TV + Mobile ladder:
  - p/<hash>.webp  (width 500px, quality 80) -> Mobile posters + TV closed posters
  - b/<hash>.webp  (width 780px, quality 78) -> TV opened cards + Continue Watching
  (w1280 stays on TMDB for Hero & Details backgrounds, loaded 1 at a time)

Tracks already-uploaded keys in `.cache/catalog_cache.sqlite` (table `r2_images`,
shared with `catalog_manager.py`), automatically migrating any legacy entries from
`.cache/r2_image_manifest.json` on first run.

Supports fast incremental upload via `rclone` (`--sync-rclone`, used by
`catalog_manager.py`) as well as `--export-dir` / `--mark-dir-uploaded` and
`wrangler` fallback.

Dependencies:
  pip install pillow requests
"""
from __future__ import annotations

import argparse
import concurrent.futures
import io
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = REPO_ROOT / ".cache"
DB_PATH = CACHE_DIR / "catalog_cache.sqlite"
MANIFEST_PATH = CACHE_DIR / "r2_image_manifest.json"
PENDING_DIR = CACHE_DIR / "r2_pending"
WORKER_DIR = REPO_ROOT / "worker"
TMDB_IMG_RE = __import__("re").compile(
    r"^https?://image\.tmdb\.org/t/p/[^/]+/([A-Za-z0-9_-]+)\.(?:jpg|jpeg|png)$",
    __import__("re").IGNORECASE,
)

POSTER_WIDTH = 500
POSTER_QUALITY = 80
BACKDROP_WIDTH = 780
BACKDROP_QUALITY = 78
BACKDROP_HD_WIDTH = 1280
BACKDROP_HD_QUALITY = 80
LOGO_WIDTH = 500
LOGO_QUALITY = 80
IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"
DEFAULT_RCLONE_REMOTE = "r2"
DEFAULT_BUCKET = "tivistream-images"


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _find_rclone() -> str | None:
    found = shutil.which("rclone")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/rclone", "/usr/local/bin/rclone"):
        if Path(candidate).exists():
            return candidate
    return None


def init_r2_db(conn: sqlite3.Connection | None = None) -> sqlite3.Connection:
    """Ensures `r2_images` table exists in `.cache/catalog_cache.sqlite` and migrates legacy JSON manifest once."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    own_conn = conn is None
    if conn is None:
        conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS r2_images (
            object_key TEXT PRIMARY KEY,
            size_bytes INTEGER NOT NULL DEFAULT 0,
            uploaded_at TEXT NOT NULL
        )
        """
    )
    conn.commit()

    # One-time migration from legacy `.cache/r2_image_manifest.json` if table is empty
    existing_count = conn.execute("SELECT COUNT(*) FROM r2_images").fetchone()[0]
    if existing_count == 0 and MANIFEST_PATH.exists():
        try:
            raw = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
            uploaded_map = raw.get("uploaded") if isinstance(raw, dict) else None
            if isinstance(uploaded_map, dict) and uploaded_map:
                now = _now_iso()
                rows = [(str(k), int(v or 0), now) for k, v in uploaded_map.items()]
                conn.executemany(
                    "INSERT OR IGNORE INTO r2_images (object_key, size_bytes, uploaded_at) VALUES (?, ?, ?)",
                    rows,
                )
                conn.commit()
        except Exception:
            pass

    return conn


def get_uploaded_keys(conn: sqlite3.Connection) -> set[str]:
    cur = conn.execute("SELECT object_key FROM r2_images")
    return {row[0] for row in cur.fetchall()}


def record_uploaded_keys(conn: sqlite3.Connection, items: list[tuple[str, int]]) -> int:
    if not items:
        return 0
    now = _now_iso()
    conn.executemany(
        "INSERT OR REPLACE INTO r2_images (object_key, size_bytes, uploaded_at) VALUES (?, ?, ?)",
        [(key, int(size), now) for key, size in items],
    )
    conn.commit()
    return len(items)


def count_uploaded_images(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM r2_images").fetchone()[0])


def collect_unique_assets() -> tuple[dict[str, str], dict[str, str], dict[str, str], dict[str, str]]:
    """Returns (posters, backdrops_780, backdrops_1280, logos_500) mapping R2 object key -> source TMDB URL."""
    posters: dict[str, str] = {}
    backdrops: dict[str, str] = {}
    backdrops_hd: dict[str, str] = {}
    logos: dict[str, str] = {}
    rows_dir = REPO_ROOT / "rows"
    for path in sorted(rows_dir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        for item in data.get("items") or []:
            p_url = item.get("poster") or ""
            m_p = TMDB_IMG_RE.match(p_url)
            if m_p:
                key = f"p/{m_p.group(1)}.webp"
                posters.setdefault(key, f"https://image.tmdb.org/t/p/w500/{m_p.group(1)}.jpg")
            b_url = item.get("background") or ""
            m_b = TMDB_IMG_RE.match(b_url)
            if m_b:
                key = f"b/{m_b.group(1)}.webp"
                backdrops.setdefault(key, f"https://image.tmdb.org/t/p/w780/{m_b.group(1)}.jpg")
                hd_key = f"b1280/{m_b.group(1)}.webp"
                backdrops_hd.setdefault(hd_key, f"https://image.tmdb.org/t/p/w1280/{m_b.group(1)}.jpg")
            l_url = item.get("logo") or ""
            m_l = TMDB_IMG_RE.match(l_url)
            if m_l:
                key = f"l/{m_l.group(1)}.webp"
                logos.setdefault(key, f"https://image.tmdb.org/t/p/w500/{m_l.group(1)}.png")
    return posters, backdrops, backdrops_hd, logos


def convert_to_webp(raw_bytes: bytes, target_width: int, quality: int) -> bytes:
    from PIL import Image

    with Image.open(io.BytesIO(raw_bytes)) as img:
        has_alpha = img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)
        if has_alpha:
            if img.mode != "RGBA":
                img = img.convert("RGBA")
        elif img.mode != "RGB":
            img = img.convert("RGB")
        w, h = img.size
        if w > target_width:
            new_h = max(1, round(h * (target_width / float(w))))
            img = img.resize((target_width, new_h), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        img.save(out, format="WEBP", quality=quality, method=4)
        return out.getvalue()


def upload_via_wrangler(bucket: str, key: str, webp_bytes: bytes) -> None:
    with tempfile.NamedTemporaryFile(suffix=".webp", delete=False) as tf:
        tf.write(webp_bytes)
        tmp_path = Path(tf.name)
    try:
        subprocess.run(
            [
                "npx",
                "wrangler",
                "r2",
                "object",
                "put",
                f"{bucket}/{key}",
                "--file",
                str(tmp_path),
                "--content-type",
                "image/webp",
                "--cache-control",
                IMMUTABLE_CACHE_CONTROL,
                "--remote",
            ],
            cwd=str(WORKER_DIR if WORKER_DIR.exists() else REPO_ROOT),
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
    finally:
        tmp_path.unlink(missing_ok=True)


def stamp_index_image_base(public_base_url: str) -> None:
    index_path = REPO_ROOT / "index.json"
    data = json.loads(index_path.read_text(encoding="utf-8"))
    data["imageBaseUrl"] = public_base_url.rstrip("/")
    data["updatedAt"] = _now_iso()
    index_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def sync_new_images_rclone(
    remote: str = DEFAULT_RCLONE_REMOTE,
    bucket: str = DEFAULT_BUCKET,
    workers: int = 8,
    transfers: int = 32,
    log_fn=print,
) -> tuple[int, int]:
    """
    Incremental R2 sync for `catalog_manager.py` and CLI:
      1. Diffs `rows/*.json` against `r2_images` in `.cache/catalog_cache.sqlite`.
      2. Downloads & converts ONLY new posters/backdrops into `.cache/r2_pending/`.
      3. Uploads `.cache/r2_pending/` to `<remote>:<bucket>` via `rclone copy`.
      4. Records uploaded keys in SQLite and removes `.cache/r2_pending/`.
    Returns `(uploaded_count, failed_count)`.
    """
    conn = init_r2_db()
    try:
        uploaded = get_uploaded_keys(conn)
        posters, backdrops, backdrops_hd, logos = collect_unique_assets()
        pending: list[tuple[str, str, int, int]] = []
        for key, url in posters.items():
            if key not in uploaded:
                pending.append((key, url, POSTER_WIDTH, POSTER_QUALITY))
        for key, url in backdrops.items():
            if key not in uploaded:
                pending.append((key, url, BACKDROP_WIDTH, BACKDROP_QUALITY))
        for key, url in backdrops_hd.items():
            if key not in uploaded:
                pending.append((key, url, BACKDROP_HD_WIDTH, BACKDROP_HD_QUALITY))
        for key, url in logos.items():
            if key not in uploaded:
                pending.append((key, url, LOGO_WIDTH, LOGO_QUALITY))

        if not pending:
            log_fn(f"==> R2 al día: 0 imágenes nuevas pendientes ({len(uploaded):,} ya en R2).")
            return 0, 0

        rclone_bin = _find_rclone()
        if not rclone_bin:
            raise RuntimeError("No se encontró `rclone` en PATH ni en /opt/homebrew/bin/rclone.")

        log_fn(f"==> R2: {len(pending):,} imágenes nuevas por convertir y subir ({len(uploaded):,} ya en R2)...")

        import requests

        if PENDING_DIR.exists():
            shutil.rmtree(PENDING_DIR, ignore_errors=True)
        (PENDING_DIR / "p").mkdir(parents=True, exist_ok=True)
        (PENDING_DIR / "b").mkdir(parents=True, exist_ok=True)
        (PENDING_DIR / "b1280").mkdir(parents=True, exist_ok=True)
        (PENDING_DIR / "l").mkdir(parents=True, exist_ok=True)

        session = requests.Session()
        adapter = requests.adapters.HTTPAdapter(
            pool_connections=max(workers, 16),
            pool_maxsize=max(workers, 16),
        )
        session.mount("https://", adapter)
        lock = threading.Lock()
        exported: list[tuple[str, int]] = []
        fail_count = 0
        total_bytes = 0

        def convert_one(task: tuple[str, str, int, int]) -> None:
            nonlocal fail_count, total_bytes
            key, url, width, quality = task
            try:
                resp = session.get(url, timeout=20)
                resp.raise_for_status()
                webp_bytes = convert_to_webp(resp.content, width, quality)
                out_path = PENDING_DIR / key
                tmp_path = out_path.with_suffix(".tmp")
                tmp_path.write_bytes(webp_bytes)
                tmp_path.replace(out_path)
                with lock:
                    exported.append((key, len(webp_bytes)))
                    total_bytes += len(webp_bytes)
                    if len(exported) % 100 == 0:
                        log_fn(f"  Convertidas: {len(exported):,}/{len(pending):,} ({total_bytes / (1024 * 1024):.1f} MB)")
            except Exception as e:
                with lock:
                    fail_count += 1
                    log_fn(f"  WARN falló {key}: {e}")

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(convert_one, pending))

        if not exported:
            shutil.rmtree(PENDING_DIR, ignore_errors=True)
            log_fn(f"==> R2: no se pudo convertir ninguna imagen ({fail_count} fallidas).")
            return 0, fail_count

        log_fn(
            f"==> Subiendo {len(exported):,} WebP ({total_bytes / (1024 * 1024):.1f} MB) a {remote}:{bucket} vía rclone..."
        )
        res = subprocess.run(
            [
                rclone_bin,
                "copy",
                str(PENDING_DIR),
                f"{remote}:{bucket}",
                "--transfers",
                str(transfers),
                "--checkers",
                str(transfers),
                "--no-traverse",
                "--s3-no-check-bucket",
                "--header-upload",
                f"Cache-Control: {IMMUTABLE_CACHE_CONTROL}",
            ],
            capture_output=True,
            text=True,
        )
        if res.returncode != 0:
            err_tail = (res.stderr or res.stdout or "").strip().splitlines()[-5:]
            raise RuntimeError("rclone falló: " + " | ".join(err_tail))

        record_uploaded_keys(conn, exported)
        shutil.rmtree(PENDING_DIR, ignore_errors=True)
        total_now = count_uploaded_images(conn)
        log_fn(
            f"==> R2 listo: {len(exported):,} subidas, {fail_count:,} fallidas (total en SQLite: {total_now:,})."
        )
        return len(exported), fail_count
    finally:
        conn.close()


def rebuild_db_from_rclone(
    remote: str = DEFAULT_RCLONE_REMOTE,
    bucket: str = DEFAULT_BUCKET,
    log_fn=print,
) -> int:
    """Rebuilds `r2_images` in SQLite by listing existing objects directly from R2 via rclone."""
    rclone_bin = _find_rclone()
    if not rclone_bin:
        raise RuntimeError("No se encontró `rclone`.")
    log_fn(f"==> Listando objetos en {remote}:{bucket} vía rclone...")
    res = subprocess.run(
        [rclone_bin, "lsf", f"{remote}:{bucket}", "--recursive", "--files-only", "--format", "ps"],
        capture_output=True,
        text=True,
        check=True,
    )
    items: list[tuple[str, int]] = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line or ";" not in line:
            continue
        key, size_s = line.rsplit(";", 1)
        if key.endswith(".webp"):
            try:
                items.append((key, int(size_s)))
            except ValueError:
                items.append((key, 0))
    conn = init_r2_db()
    try:
        record_uploaded_keys(conn, items)
        total = count_uploaded_images(conn)
        log_fn(f"==> Sincronizadas {len(items):,} llaves desde R2 (total en SQLite: {total:,}).")
        return total
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Pre-bake catalog TMDB posters/backdrops to WebP and upload to R2.")
    parser.add_argument("--bucket", type=str, default=DEFAULT_BUCKET, help="R2 bucket name (default: tivistream-images)")
    parser.add_argument("--remote", type=str, default=DEFAULT_RCLONE_REMOTE, help="rclone remote name (default: r2)")
    parser.add_argument("--sync-rclone", action="store_true", help="Convert only new images and upload incrementally via rclone")
    parser.add_argument("--rebuild-from-rclone", action="store_true", help="Rebuild local SQLite r2_images table from R2 bucket listing")
    parser.add_argument("--dry-run", action="store_true", help="Count unique assets and pending uploads without downloading")
    parser.add_argument("--workers", type=int, default=8, help="Parallel download/convert workers (default: 8)")
    parser.add_argument("--limit", type=int, default=0, help="Optional cap on assets to process in this run (0 = all)")
    parser.add_argument("--export-dir", type=str, default=None, help="Convert locally into <dir>/p and <dir>/b for bulk rclone upload")
    parser.add_argument("--mark-dir-uploaded", type=str, default=None, help="Record all .webp files from <dir> in SQLite after rclone finishes")
    parser.add_argument("--stamp-index", type=str, default=None, help="Public R2 base URL to stamp into index.json after upload")
    args = parser.parse_args()

    if args.rebuild_from_rclone:
        rebuild_db_from_rclone(remote=args.remote, bucket=args.bucket)
        return

    if args.sync_rclone:
        sync_new_images_rclone(remote=args.remote, bucket=args.bucket, workers=args.workers)
        if args.stamp_index:
            stamp_index_image_base(args.stamp_index)
            print(f"Stamped index.json with imageBaseUrl={args.stamp_index.rstrip('/')}")
        return

    conn = init_r2_db()
    try:
        uploaded = get_uploaded_keys(conn)

        if args.mark_dir_uploaded:
            export_root = Path(args.mark_dir_uploaded)
            to_add: list[tuple[str, int]] = []
            for sub in ("p", "b", "b1280", "l"):
                sub_dir = export_root / sub
                if not sub_dir.exists():
                    continue
                for fp in sub_dir.glob("*.webp"):
                    key = f"{sub}/{fp.name}"
                    if key not in uploaded:
                        to_add.append((key, fp.stat().st_size))
            record_uploaded_keys(conn, to_add)
            print(f"Marked {len(to_add):,} exported WebP files as uploaded (SQLite total: {count_uploaded_images(conn):,}).")
            if args.stamp_index:
                stamp_index_image_base(args.stamp_index)
                print(f"Stamped index.json with imageBaseUrl={args.stamp_index.rstrip('/')}")
            return

        posters, backdrops, backdrops_hd, logos = collect_unique_assets()
        export_root = Path(args.export_dir) if args.export_dir else None
        if export_root:
            (export_root / "b1280").mkdir(parents=True, exist_ok=True)
            (export_root / "l").mkdir(parents=True, exist_ok=True)

        pending: list[tuple[str, str, int, int]] = []
        for key, url in posters.items():
            if key in uploaded:
                continue
            if export_root and (export_root / key).exists():
                continue
            pending.append((key, url, POSTER_WIDTH, POSTER_QUALITY))
        for key, url in backdrops.items():
            if key in uploaded:
                continue
            if export_root and (export_root / key).exists():
                continue
            pending.append((key, url, BACKDROP_WIDTH, BACKDROP_QUALITY))
        for key, url in backdrops_hd.items():
            if key in uploaded:
                continue
            if export_root and (export_root / key).exists():
                continue
            pending.append((key, url, BACKDROP_HD_WIDTH, BACKDROP_HD_QUALITY))
        for key, url in logos.items():
            if key in uploaded:
                continue
            if export_root and (export_root / key).exists():
                continue
            pending.append((key, url, LOGO_WIDTH, LOGO_QUALITY))

        total_assets = len(posters) + len(backdrops) + len(backdrops_hd) + len(logos)
        print(f"Unique catalog assets: {len(posters):,} posters (p/500) + {len(backdrops):,} backdrops (b/780) + {len(backdrops_hd):,} HD backdrops (b1280/1280) + {len(logos):,} logos (l/500) = {total_assets:,}")
        print(f"Already in SQLite:     {len(uploaded):,}")
        print(f"Pending conversion:    {len(pending):,}")

        if args.dry_run:
            est_mb = (len(posters) * 32 + len(backdrops) * 55 + len(backdrops_hd) * 135 + len(logos) * 28) / 1024.0
            print(f"Estimated total R2 storage: ~{est_mb:.0f} MB (well within 10 GB free tier)")
            return

        if args.limit > 0:
            pending = pending[: args.limit]
            print(f"Limiting this run to {len(pending):,} assets")

        if pending:
            import requests

            if export_root:
                (export_root / "p").mkdir(parents=True, exist_ok=True)
                (export_root / "b").mkdir(parents=True, exist_ok=True)

            session = requests.Session()
            adapter = requests.adapters.HTTPAdapter(pool_connections=max(args.workers, 16), pool_maxsize=max(args.workers, 16))
            session.mount("https://", adapter)
            lock = threading.Lock()
            done_count = 0
            fail_count = 0
            total_bytes = 0
            batch_uploaded: list[tuple[str, int]] = []

            def process_one(task: tuple[str, str, int, int]) -> None:
                nonlocal done_count, fail_count, total_bytes
                key, url, width, quality = task
                try:
                    resp = session.get(url, timeout=20)
                    resp.raise_for_status()
                    webp_bytes = convert_to_webp(resp.content, width, quality)
                    if export_root:
                        out_path = export_root / key
                        tmp_path = out_path.with_suffix(".tmp")
                        tmp_path.write_bytes(webp_bytes)
                        tmp_path.replace(out_path)
                    else:
                        upload_via_wrangler(args.bucket, key, webp_bytes)
                    with lock:
                        if not export_root:
                            batch_uploaded.append((key, len(webp_bytes)))
                        done_count += 1
                        total_bytes += len(webp_bytes)
                        step = 200 if export_root else 50
                        if done_count % step == 0:
                            if not export_root and batch_uploaded:
                                record_uploaded_keys(conn, batch_uploaded)
                                batch_uploaded.clear()
                            action = "exported" if export_root else "uploaded"
                            print(f"  Progress: {done_count:,}/{len(pending):,} {action} ({total_bytes / (1024 * 1024):.1f} MB)")
                except Exception as e:
                    with lock:
                        fail_count += 1
                        print(f"  WARN failed {key}: {e}", file=sys.stderr)

            with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
                list(pool.map(process_one, pending))

            if not export_root and batch_uploaded:
                record_uploaded_keys(conn, batch_uploaded)
                batch_uploaded.clear()
            action = "exported" if export_root else "uploaded"
            print(f"Done: {done_count:,} {action} ({total_bytes / (1024 * 1024):.1f} MB), {fail_count:,} failed.")
        else:
            print("Nothing to process.")

        if args.stamp_index and not export_root:
            stamp_index_image_base(args.stamp_index)
            print(f"Stamped index.json with imageBaseUrl={args.stamp_index.rstrip('/')}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
