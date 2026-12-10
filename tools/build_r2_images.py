#!/usr/bin/env python3
"""
Incremental pre-baked WebP image pipeline for Cloudflare R2.

Scans all catalog row JSON files (`rows/*.json`), extracts unique TMDB poster and
backdrop URLs, downloads only newly seen assets, converts them locally on macOS to
WebP using the shared TV + Mobile ladder:
  - p/<hash>.webp  (width 500px, quality 80) -> Mobile posters + TV closed posters
  - b/<hash>.webp  (width 780px, quality 78) -> TV opened cards + Continue Watching
  (w1280 stays on TMDB for Hero & Details backgrounds, loaded 1 at a time)

Tracks already-uploaded keys in `.cache/r2_image_manifest.json` (gitignored) so daily
runs only process newly added titles.

Uploads via `npx wrangler r2 object put` (uses your existing `wrangler login` session).
Dependencies:
  pip install pillow requests
"""
from __future__ import annotations

import argparse
import concurrent.futures
import io
import json
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = REPO_ROOT / ".cache"
MANIFEST_PATH = CACHE_DIR / "r2_image_manifest.json"
WORKER_DIR = REPO_ROOT / "worker"
TMDB_IMG_RE = __import__("re").compile(
    r"^https?://image\.tmdb\.org/t/p/[^/]+/([A-Za-z0-9_-]+)\.(?:jpg|jpeg|png)$",
    __import__("re").IGNORECASE,
)

POSTER_WIDTH = 500
POSTER_QUALITY = 80
BACKDROP_WIDTH = 780
BACKDROP_QUALITY = 78
IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"


def collect_unique_assets() -> tuple[dict[str, str], dict[str, str]]:
    """Returns (posters, backdrops) mapping R2 object key -> source TMDB URL."""
    posters: dict[str, str] = {}
    backdrops: dict[str, str] = {}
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
    return posters, backdrops


def load_manifest() -> dict:
    if MANIFEST_PATH.exists():
        try:
            return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"version": 1, "uploaded": {}}


def save_manifest(manifest: dict) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = MANIFEST_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(MANIFEST_PATH)


def convert_to_webp(raw_bytes: bytes, target_width: int, quality: int) -> bytes:
    from PIL import Image

    with Image.open(io.BytesIO(raw_bytes)) as img:
        if img.mode not in ("RGB", "RGBA"):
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
    data["updatedAt"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    index_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Pre-bake catalog TMDB posters/backdrops to WebP and upload to R2.")
    parser.add_argument("--bucket", type=str, default="tivistream-images", help="R2 bucket name (default: tivistream-images)")
    parser.add_argument("--dry-run", action="store_true", help="Count unique assets and pending uploads without downloading")
    parser.add_argument("--workers", type=int, default=6, help="Parallel download/convert/upload workers (default: 6)")
    parser.add_argument("--limit", type=int, default=0, help="Optional cap on assets to process in this run (0 = all)")
    parser.add_argument("--export-dir", type=str, default=None, help="Convert locally into <dir>/p and <dir>/b for bulk rclone upload")
    parser.add_argument("--mark-dir-uploaded", type=str, default=None, help="Record all .webp files from <dir> in the local manifest after rclone finishes")
    parser.add_argument("--stamp-index", type=str, default=None, help="Public R2 base URL to stamp into index.json after upload")
    args = parser.parse_args()

    manifest = load_manifest()
    uploaded: dict[str, int] = manifest.setdefault("uploaded", {})

    if args.mark_dir_uploaded:
        export_root = Path(args.mark_dir_uploaded)
        added = 0
        for sub in ("p", "b"):
            sub_dir = export_root / sub
            if not sub_dir.exists():
                continue
            for fp in sub_dir.glob("*.webp"):
                key = f"{sub}/{fp.name}"
                if key not in uploaded:
                    uploaded[key] = fp.stat().st_size
                    added += 1
        save_manifest(manifest)
        print(f"Marked {added:,} exported WebP files as uploaded (manifest total: {len(uploaded):,}).")
        if args.stamp_index:
            stamp_index_image_base(args.stamp_index)
            print(f"Stamped index.json with imageBaseUrl={args.stamp_index.rstrip('/')}")
        return

    posters, backdrops = collect_unique_assets()
    export_root = Path(args.export_dir) if args.export_dir else None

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

    total_assets = len(posters) + len(backdrops)
    print(f"Unique catalog assets: {len(posters):,} posters (p/500) + {len(backdrops):,} backdrops (b/780) = {total_assets:,}")
    print(f"Already in manifest:   {len(uploaded):,}")
    print(f"Pending conversion:    {len(pending):,}")

    if args.dry_run:
        est_mb = (len(posters) * 32 + len(backdrops) * 55) / 1024.0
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
                        uploaded[key] = len(webp_bytes)
                    done_count += 1
                    total_bytes += len(webp_bytes)
                    step = 200 if export_root else 50
                    if done_count % step == 0:
                        if not export_root:
                            save_manifest(manifest)
                        action = "exported" if export_root else "uploaded"
                        print(f"  Progress: {done_count:,}/{len(pending):,} {action} ({total_bytes / (1024 * 1024):.1f} MB)")
            except Exception as e:
                with lock:
                    fail_count += 1
                    print(f"  WARN failed {key}: {e}", file=sys.stderr)

        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            list(pool.map(process_one, pending))

        if not export_root:
            save_manifest(manifest)
        action = "exported" if export_root else "uploaded"
        print(f"Done: {done_count:,} {action} ({total_bytes / (1024 * 1024):.1f} MB), {fail_count:,} failed.")
    else:
        print("Nothing to process.")

    if args.stamp_index and not export_root:
        stamp_index_image_base(args.stamp_index)
        print(f"Stamped index.json with imageBaseUrl={args.stamp_index.rstrip('/')}")


if __name__ == "__main__":
    main()
