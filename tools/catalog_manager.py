#!/usr/bin/env python3
"""
TiviStream Catalog v2 Manager (PySide6 - macOS)
Minimalist UI to scrape DebridStream public lists into tivistream-catalog (v2),
manage Spanish row titles, inspect the local SQLite TMDB/R2 cache, sync new
WebP artwork to Cloudflare R2, and push to GitHub.
"""
import io
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

import concurrent.futures
import hashlib
import re

from PySide6.QtCore import QDateTime, QObject, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDateTimeEdit,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

TOOLS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOLS_DIR.parent
TABS_CONFIG_PATH = REPO_ROOT / "normal" / "tabs_config.json"
POSTER_THUMB_CACHE = REPO_ROOT / ".cache" / "poster_thumbs"
SPORTS_THUMB_CACHE = REPO_ROOT / ".cache" / "sports_thumbs"
sys.path.insert(0, str(TOOLS_DIR))
import seed_catalog as sc
import build_movies_and_series as bms
import build_home_head as bhh
import build_hero_lists as bhl
import build_r2_images as br2
import backfill_ratings as br
import paused_titles as pt
import sports_events as se


def detect_default_tmdb_key() -> str:
    env_key = os.environ.get("TMDB_API_KEY", "").strip()
    if env_key:
        return env_key
    local_props = Path("/Users/ivn/Developer/Nuvio-Echo/local.properties")
    if local_props.exists():
        for line in local_props.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.strip().startswith("TMDB_API_KEY="):
                return line.split("=", 1)[1].strip()
    return ""


class StreamToSignal(io.TextIOBase):
    def __init__(self, signal):
        self.signal = signal

    def write(self, text):
        if text:
            self.signal.emit(text.rstrip("\n"))
        return len(text)


class ScrapeWorker(QThread):
    log = Signal(str)
    finished_ok = Signal(bool, str)

    def __init__(self, tmdb_key: str, mdblist_key: str, targets: set[str], pool_size: int, sync_r2: bool = True):
        super().__init__()
        self.tmdb_key = tmdb_key
        self.mdblist_key = mdblist_key
        self.targets = targets
        self.pool_size = pool_size
        self.sync_r2 = sync_r2

    def run(self):
        try:
            stream = StreamToSignal(self.log)
            with redirect_stdout(stream):
                seed_targets = self.targets - {"movies_series"}
                if seed_targets:
                    sc.run_seed(
                        tmdb_key=self.tmdb_key,
                        targets=seed_targets,
                        pool_size=self.pool_size,
                        workers=10,
                        pilot=False,
                        log_fn=lambda msg: self.log.emit(msg),
                    )
                if "movies_series" in self.targets:
                    self.log.emit("==> Actualizando Películas, Series y Filtros TMDB desde normal/tabs_config.json...")
                    if self.tmdb_key:
                        os.environ["TMDB_API_KEY"] = self.tmdb_key
                    if self.mdblist_key:
                        os.environ["MDBLIST_API_KEY"] = self.mdblist_key
                    prev_argv = sys.argv[:]
                    try:
                        sys.argv = ["build_movies_and_series.py"]
                        bms.main()
                    finally:
                        sys.argv = prev_argv
                pt.sync_exclusions_to_index(log_fn=lambda msg: self.log.emit(msg))
                if self.mdblist_key:
                    self.log.emit("==> Sincronizando ratings Rotten Tomatoes / IMDb (MDBList) para títulos nuevos...")
                    br.save_mdblist_key(self.mdblist_key)
                    conn = sc.init_db()
                    br.sync_missing_ratings(
                        conn=conn,
                        api_key=self.mdblist_key,
                        batch_size=100,
                        delay=0.35,
                        log_fn=lambda msg: self.log.emit(msg),
                    )
                    conn.close()
                else:
                    self.log.emit("WARN MDBList API Key vacía — omitiendo ratings RT/IMDb para títulos nuevos.")
                try:
                    self.log.emit("==> Generando normal/hero-lists.json y sincronizando metaConfig.json...")
                    bhl.build_hero_lists()
                except Exception as hero_err:
                    self.log.emit(f"WARN hero-lists/metaConfig omitido: {hero_err}")
                if self.sync_r2:
                    try:
                        br2.sync_new_images_rclone(log_fn=lambda msg: self.log.emit(msg))
                    except Exception as r2_err:
                        self.log.emit(
                            f"WARN R2 sync omitido: {r2_err} (puedes reintentarlo con el botón 'Sincronizar R2')."
                        )
            self.finished_ok.emit(True, "Scrapeo completado correctamente.")
        except Exception as e:
            self.finished_ok.emit(False, f"Error: {e}")


class R2SyncWorker(QThread):
    log = Signal(str)
    finished_ok = Signal(bool, str)

    def run(self):
        try:
            uploaded, failed = br2.sync_new_images_rclone(log_fn=lambda msg: self.log.emit(msg))
            if uploaded == 0 and failed == 0:
                self.finished_ok.emit(True, "R2 ya estaba al día (0 imágenes nuevas pendientes).")
            else:
                self.finished_ok.emit(True, f"Sincronización R2 terminada: {uploaded:,} subidas, {failed:,} fallidas.")
        except Exception as e:
            self.finished_ok.emit(False, f"Error en R2: {e}")


class TabsBuildWorker(QThread):
    log = Signal(str)
    finished_ok = Signal(bool, str)

    def __init__(self, tmdb_key: str, mdblist_key: str):
        super().__init__()
        self.tmdb_key = tmdb_key
        self.mdblist_key = mdblist_key

    def run(self):
        try:
            stream = StreamToSignal(self.log)
            with redirect_stdout(stream):
                if self.tmdb_key:
                    os.environ["TMDB_API_KEY"] = self.tmdb_key
                if self.mdblist_key:
                    os.environ["MDBLIST_API_KEY"] = self.mdblist_key
                prev_argv = sys.argv[:]
                try:
                    sys.argv = ["build_movies_and_series.py"]
                    bms.main()
                finally:
                    sys.argv = prev_argv
                if self.mdblist_key:
                    self.log.emit("==> Sincronizando ratings Rotten Tomatoes / IMDb (MDBList) para títulos nuevos...")
                    br.save_mdblist_key(self.mdblist_key)
                    conn = sc.init_db()
                    br.sync_missing_ratings(
                        conn=conn,
                        api_key=self.mdblist_key,
                        batch_size=100,
                        delay=0.35,
                        log_fn=lambda msg: self.log.emit(msg),
                    )
                    conn.close()
            self.finished_ok.emit(True, "Filas de Películas, Series y Filtros TMDB generadas correctamente.")
        except Exception as e:
            self.finished_ok.emit(False, f"Error generando filas: {e}")


class TabsConfigRowDialog(QDialog):
    """Modal para agregar o editar una fila en normal/tabs_config.json."""

    SOURCE_OPTIONS = [
        ("tmdb", "TMDB (Discover / Endpoint)"),
        ("mdblist", "MDBList (URL JSON)"),
        ("trakt", "Trakt (URL JSON / API)"),
        ("githubRaw", "GitHub Raw (URL JSON)"),
        ("existingRow", "Reutilizar fila existente (rows/<id>.json)"),
    ]

    SORT_OPTIONS = [
        "popularity.desc",
        "primary_release_date.desc",
        "first_air_date.desc",
        "vote_average.desc",
        "revenue.desc",
    ]

    def __init__(self, parent=None, *, row: dict | None = None, default_media_type: str = "movie", default_provider_ids: str = "", default_region: str = "MX", default_placement: str = "fixed"):
        super().__init__(parent)
        self.row = dict(row or {})
        self.setWindowTitle("Editar fila" if row else "Nueva fila")
        self.resize(560, 520)

        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.title_es_input = QLineEdit(str(self.row.get("title") or ""))
        self.title_es_input.setPlaceholderText("Ej. Tendencias en Netflix")
        form.addRow("Título (ES):", self.title_es_input)

        self.title_en_input = QLineEdit(str(self.row.get("titleEn") or ""))
        self.title_en_input.setPlaceholderText("Ej. Trending on Netflix")
        form.addRow("Título (EN):", self.title_en_input)

        self.id_input = QLineEdit(str(self.row.get("id") or ""))
        self.id_input.setPlaceholderText("Se genera automático si lo dejas vacío (ej. nf-movies-trending)")
        form.addRow("Row ID:", self.id_input)

        self.source_combo = QComboBox()
        cur_src = str(self.row.get("source") or "tmdb")
        sel_src = 0
        for idx, (code, label) in enumerate(self.SOURCE_OPTIONS):
            self.source_combo.addItem(label, code)
            if code.lower() == cur_src.lower():
                sel_src = idx
        self.source_combo.setCurrentIndex(sel_src)
        self.source_combo.currentIndexChanged.connect(self._sync_source_fields)
        form.addRow("Fuente:", self.source_combo)

        self.media_combo = QComboBox()
        self.media_combo.addItem("Películas (movie)", "movie")
        self.media_combo.addItem("Series (tv)", "tv")
        cur_media = str(self.row.get("mediaType") or default_media_type).lower()
        self.media_combo.setCurrentIndex(1 if cur_media in ("tv", "series", "show") else 0)
        form.addRow("Tipo de contenido:", self.media_combo)

        self.url_input = QLineEdit(str(self.row.get("url") or ""))
        self.url_input.setPlaceholderText("Pega aquí la URL JSON de MDBList, Trakt o GitHub Raw")
        form.addRow("URL de lista:", self.url_input)

        self.provider_input = QLineEdit(str(self.row.get("providerIds") if "providerIds" in self.row else default_provider_ids))
        self.provider_input.setPlaceholderText("Ej. 8 (Netflix), 337 (Disney+), 1899 (Max), 119 (Prime), 531|582 (Paramount+)")
        form.addRow("TMDB Provider IDs:", self.provider_input)

        self.region_input = QLineEdit(str(self.row.get("watchRegion") or default_region))
        self.region_input.setPlaceholderText("MX o US")
        form.addRow("Región (watchRegion):", self.region_input)

        self.sort_combo = QComboBox()
        self.sort_combo.setEditable(True)
        for s in self.SORT_OPTIONS:
            self.sort_combo.addItem(s)
        cur_sort = str(self.row.get("sortBy") or ("popularity.desc" if not row else ""))
        if cur_sort:
            self.sort_combo.setCurrentText(cur_sort)
        form.addRow("Orden (sortBy):", self.sort_combo)

        self.genres_input = QLineEdit(str(self.row.get("genres") or ""))
        self.genres_input.setPlaceholderText("Opcional, IDs TMDB: 28 (Acción), 35 (Comedia), 53 (Suspenso), 16 (Animación)")
        form.addRow("Géneros (genres):", self.genres_input)

        self.endpoint_input = QLineEdit(str(self.row.get("endpoint") or ""))
        self.endpoint_input.setPlaceholderText("Opcional, reemplaza Discover (ej. trending/movie/week)")
        form.addRow("TMDB Endpoint:", self.endpoint_input)

        nums_row = QHBoxLayout()
        self.min_votes_spin = QSpinBox()
        self.min_votes_spin.setRange(0, 50000)
        self.min_votes_spin.setValue(int(self.row.get("minVotes") if self.row.get("minVotes") is not None else 10))
        nums_row.addWidget(QLabel("Min votos:"))
        nums_row.addWidget(self.min_votes_spin)

        self.recent_days_spin = QSpinBox()
        self.recent_days_spin.setRange(0, 3650)
        self.recent_days_spin.setSpecialValueText("Sin límite")
        self.recent_days_spin.setSuffix(" días")
        self.recent_days_spin.setValue(int(self.row.get("recentDays") or 0))
        nums_row.addWidget(QLabel("Recientes:"))
        nums_row.addWidget(self.recent_days_spin)

        self.limit_spin = QSpinBox()
        self.limit_spin.setRange(5, 100)
        self.limit_spin.setValue(int(self.row.get("limit") or 40))
        nums_row.addWidget(QLabel("Límite:"))
        nums_row.addWidget(self.limit_spin)
        form.addRow("Filtros numéricos:", nums_row)

        self.placement_combo = QComboBox()
        self.placement_combo.addItem("📌 Fija (siempre aparece arriba)", "fixed")
        self.placement_combo.addItem("🎲 Pool (entra al banco rotativo)", "pool")
        cur_place = str(self.row.get("placement") or default_placement).lower()
        self.placement_combo.setCurrentIndex(1 if cur_place == "pool" else 0)
        form.addRow("Ubicación:", self.placement_combo)

        opts_row = QHBoxLayout()
        self.style_combo = QComboBox()
        self.style_combo.addItem("Normal", "")
        self.style_combo.addItem("Top 10 (numerado)", "top10")
        self.style_combo.setCurrentIndex(1 if str(self.row.get("style") or "").lower() == "top10" else 0)
        opts_row.addWidget(QLabel("Estilo:"))
        opts_row.addWidget(self.style_combo)

        self.rotation_combo = QComboBox()
        self.rotation_combo.addItem("Sin rotación", "none")
        self.rotation_combo.addItem("Rotación diaria", "daily")
        self.rotation_combo.setCurrentIndex(1 if str(self.row.get("itemRotation") or "none").lower() == "daily" else 0)
        opts_row.addWidget(QLabel("Rotación:"))
        opts_row.addWidget(self.rotation_combo)
        form.addRow("Presentación:", opts_row)

        layout.addLayout(form)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Save).setText("Guardar")
        buttons.button(QDialogButtonBox.Cancel).setText("Cancelar")
        buttons.accepted.connect(self._validate_and_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._sync_source_fields()

    def _sync_source_fields(self):
        src = str(self.source_combo.currentData() or "tmdb")
        is_tmdb = src == "tmdb"
        is_url = src in ("mdblist", "trakt", "githubRaw")
        is_existing = src == "existingRow"
        self.url_input.setEnabled(is_url)
        self.provider_input.setEnabled(is_tmdb)
        self.region_input.setEnabled(is_tmdb)
        self.sort_combo.setEnabled(is_tmdb)
        self.genres_input.setEnabled(is_tmdb)
        self.endpoint_input.setEnabled(is_tmdb)
        self.min_votes_spin.setEnabled(is_tmdb)
        self.recent_days_spin.setEnabled(is_tmdb)
        self.media_combo.setEnabled(not is_existing)

    def _validate_and_accept(self):
        title_es = self.title_es_input.text().strip()
        if not title_es:
            QMessageBox.warning(self, "Falta título", "Escribe el título en español de la fila.")
            return
        src = str(self.source_combo.currentData() or "tmdb")
        if src in ("mdblist", "trakt", "githubRaw") and not self.url_input.text().strip():
            QMessageBox.warning(self, "Falta URL", "Pega la URL de la lista para esta fuente.")
            return
        if src == "existingRow" and not self.id_input.text().strip():
            QMessageBox.warning(self, "Falta Row ID", "Escribe el ID de la fila existente en rows/<id>.json (ej. movies-netflix).")
            return
        self.accept()

    def build_row_dict(self) -> dict:
        title_es = self.title_es_input.text().strip()
        title_en = self.title_en_input.text().strip() or title_es
        rid = self.id_input.text().strip() or bms._slugify(title_en or title_es)
        src = str(self.source_combo.currentData() or "tmdb")
        out: dict = {
            "id": rid,
            "title": title_es,
            "titleEn": title_en,
            "source": src,
        }
        if src != "existingRow":
            out["mediaType"] = str(self.media_combo.currentData() or "movie")
        if src in ("mdblist", "trakt", "githubRaw"):
            out["url"] = self.url_input.text().strip()
        elif src == "tmdb":
            if self.endpoint_input.text().strip():
                out["endpoint"] = self.endpoint_input.text().strip()
            else:
                if self.provider_input.text().strip():
                    out["providerIds"] = self.provider_input.text().strip()
                if self.region_input.text().strip():
                    out["watchRegion"] = self.region_input.text().strip().upper()
                if self.genres_input.text().strip():
                    out["genres"] = self.genres_input.text().strip()
                if self.sort_combo.currentText().strip():
                    out["sortBy"] = self.sort_combo.currentText().strip()
                out["minVotes"] = int(self.min_votes_spin.value())
                if self.recent_days_spin.value() > 0:
                    out["recentDays"] = int(self.recent_days_spin.value())
        out["limit"] = int(self.limit_spin.value())
        style = str(self.style_combo.currentData() or "")
        if style:
            out["style"] = style
        placement = str(self.placement_combo.currentData() or "fixed")
        out["placement"] = placement
        rot = str(self.rotation_combo.currentData() or "none")
        if placement == "pool" and rot == "none":
            rot = "daily"
        if rot != "none":
            out["itemRotation"] = rot
        return out


class RawJsonEditorDialog(QDialog):
    """Editor directo de normal/tabs_config.json con validación JSON."""

    def __init__(self, parent=None, *, initial_text: str):
        super().__init__(parent)
        self.setWindowTitle("Editar normal/tabs_config.json (JSON)")
        self.resize(760, 600)
        self.parsed_data: dict | None = None

        layout = QVBoxLayout(self)
        self.editor = QTextEdit()
        self.editor.setPlainText(initial_text)
        self.editor.setStyleSheet("font-family: Menlo, monospace; font-size: 12px;")
        layout.addWidget(self.editor, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Save).setText("Guardar JSON")
        buttons.button(QDialogButtonBox.Cancel).setText("Cancelar")
        buttons.accepted.connect(self._validate_and_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _validate_and_accept(self):
        try:
            parsed = json.loads(self.editor.toPlainText())
            if not isinstance(parsed, dict):
                raise ValueError("El JSON raíz debe ser un objeto { ... }.")
            self.parsed_data = parsed
            self.accept()
        except Exception as e:
            QMessageBox.critical(self, "JSON inválido", f"Revisa la sintaxis JSON:\n{e}")


class PosterThumbLoader(QObject):
    """Async poster thumbnail loader with disk + RAM cache so search results never block UI."""
    loaded = Signal(str, bytes)

    def __init__(self, parent=None):
        super().__init__(parent)
        POSTER_THUMB_CACHE.mkdir(parents=True, exist_ok=True)
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=6)
        self._in_flight: set[str] = set()
        self._ram_cache: dict[str, QPixmap] = {}

    @staticmethod
    def _thumb_url(url: str) -> str:
        if "image.tmdb.org/t/p/" in url:
            return re.sub(r"/t/p/[^/]+/", "/t/p/w185/", url, count=1)
        return url

    def get_cached(self, url: str) -> QPixmap | None:
        if not url:
            return None
        pm = self._ram_cache.get(url)
        if pm is not None:
            return pm
        cache_path = POSTER_THUMB_CACHE / f"{hashlib.md5(url.encode('utf-8')).hexdigest()}.img"
        if cache_path.exists():
            raw = cache_path.read_bytes()
            pm = QPixmap()
            if pm.loadFromData(raw):
                scaled = pm.scaled(46, 68, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
                self._ram_cache[url] = scaled
                return scaled
        return None

    def request(self, url: str) -> None:
        if not url or url in self._ram_cache or url in self._in_flight:
            return
        self._in_flight.add(url)
        self._pool.submit(self._fetch, url)

    def _fetch(self, url: str) -> None:
        try:
            import requests
            cache_path = POSTER_THUMB_CACHE / f"{hashlib.md5(url.encode('utf-8')).hexdigest()}.img"
            if cache_path.exists():
                self.loaded.emit(url, cache_path.read_bytes())
                return
            resp = requests.get(self._thumb_url(url), timeout=10)
            if resp.status_code == 200 and resp.content:
                cache_path.write_bytes(resp.content)
                self.loaded.emit(url, resp.content)
        except Exception:
            pass
        finally:
            self._in_flight.discard(url)

    def store_pixmap(self, url: str, raw: bytes) -> QPixmap | None:
        pm = QPixmap()
        if pm.loadFromData(raw):
            scaled = pm.scaled(46, 68, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
            self._ram_cache[url] = scaled
            return scaled
        return None


class SportsFetchWorker(QThread):
    loaded = Signal(list, str)
    failed = Signal(str)

    def run(self):
        try:
            events, generated_at = se.fetch_worker_events(bypass_cache=True)
            self.loaded.emit(events, generated_at)
        except Exception as e:
            self.failed.emit(str(e))


class BannerThumbLoader(QObject):
    """Async 16:9 banner thumbnail loader (86x48) for sports events."""
    loaded = Signal(str, bytes)

    def __init__(self, parent=None):
        super().__init__(parent)
        SPORTS_THUMB_CACHE.mkdir(parents=True, exist_ok=True)
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=6)
        self._in_flight: set[str] = set()
        self._ram_cache: dict[str, QPixmap] = {}

    @staticmethod
    def _preview_url(url: str) -> str:
        raw = url.strip()
        lower = raw.lower()
        if "thesportsdb.com" in lower and not any(lower.endswith(s) for s in ("/medium", "/small", "/tiny")):
            return f"{raw}/tiny"
        return raw

    def get_cached(self, url: str) -> QPixmap | None:
        if not url:
            return None
        pm = self._ram_cache.get(url)
        if pm is not None:
            return pm
        cache_path = SPORTS_THUMB_CACHE / f"{hashlib.md5(url.encode('utf-8')).hexdigest()}.img"
        if cache_path.exists():
            pm = QPixmap()
            if pm.loadFromData(cache_path.read_bytes()):
                scaled = pm.scaled(86, 48, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
                self._ram_cache[url] = scaled
                return scaled
        return None

    def request(self, url: str) -> None:
        if not url or url in self._ram_cache or url in self._in_flight:
            return
        self._in_flight.add(url)
        self._pool.submit(self._fetch, url)

    def _fetch(self, url: str) -> None:
        try:
            import requests
            cache_path = SPORTS_THUMB_CACHE / f"{hashlib.md5(url.encode('utf-8')).hexdigest()}.img"
            if cache_path.exists():
                self.loaded.emit(url, cache_path.read_bytes())
                return
            resp = requests.get(self._preview_url(url), timeout=10)
            if resp.status_code == 200 and resp.content:
                cache_path.write_bytes(resp.content)
                self.loaded.emit(url, resp.content)
        except Exception:
            pass
        finally:
            self._in_flight.discard(url)

    def store_pixmap(self, url: str, raw: bytes) -> QPixmap | None:
        pm = QPixmap()
        if pm.loadFromData(raw):
            scaled = pm.scaled(86, 48, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
            self._ram_cache[url] = scaled
            return scaled
        return None


class XtreamRefreshWorker(QThread):
    finished_ok = Signal(dict)
    failed = Signal(str)

    def __init__(self, server: str | None = None, username: str | None = None, password: str | None = None):
        super().__init__()
        self.server = server
        self.username = username
        self.password = password

    def run(self):
        try:
            payload = se.refresh_xtream_channels(self.server, self.username, self.password)
            self.finished_ok.emit(payload)
        except Exception as e:
            self.failed.emit(str(e))


class XtreamCredentialsDialog(QDialog):
    """Configures local Xtream Codes credentials (saved in .cache/, never committed) and refreshes live channels."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Credenciales Xtream Codes (Local)")
        self.resize(500, 250)
        self.refresh_requested = False

        cfg = se.load_xtream_config()
        cached = se.load_cached_xtream_channels()
        ch_count = len(cached.get("channels") or [])
        fetched_at = cached.get("fetchedAt") or "nunca"

        layout = QVBoxLayout(self)
        note = QLabel(
            "Se guardan solo en local (.cache/, ignorado por Git) para buscar canales en vivo al editar eventos. "
            "No se consultan automáticamente; solo cuando pulses actualizar."
        )
        note.setWordWrap(True)
        note.setStyleSheet("color: #888; font-size: 12px;")
        layout.addWidget(note)

        form = QFormLayout()
        self.server_input = QLineEdit(cfg.get("server") or "")
        self.server_input.setPlaceholderText("http://tu-servidor.com:8080")
        self.user_input = QLineEdit(cfg.get("username") or "")
        self.user_input.setPlaceholderText("usuario")
        self.pass_input = QLineEdit(cfg.get("password") or "")
        self.pass_input.setEchoMode(QLineEdit.PasswordEchoOnEdit)
        self.pass_input.setPlaceholderText("contraseña")
        form.addRow("Servidor:", self.server_input)
        form.addRow("Usuario:", self.user_input)
        form.addRow("Contraseña:", self.pass_input)
        layout.addLayout(form)

        status = QLabel(f"Caché local actual: {ch_count:,} canales en vivo  •  Última actualización: {fetched_at}")
        status.setStyleSheet("color: #777; font-size: 11px;")
        layout.addWidget(status)

        btns = QHBoxLayout()
        btns.addStretch(1)
        btn_cancel = QPushButton("Cancelar")
        btn_cancel.clicked.connect(self.reject)
        btn_save = QPushButton("Solo guardar")
        btn_save.clicked.connect(self._save_only)
        btn_save_refresh = QPushButton("Guardar y actualizar canales")
        btn_save_refresh.setStyleSheet(
            "QPushButton { background: #1D63D6; color: white; font-weight: bold; padding: 6px 12px; border-radius: 5px; }"
            "QPushButton:hover { background: #2673F0; }"
        )
        btn_save_refresh.clicked.connect(self._save_and_refresh)
        btns.addWidget(btn_cancel)
        btns.addWidget(btn_save)
        btns.addWidget(btn_save_refresh)
        layout.addLayout(btns)

    def _save_only(self):
        se.save_xtream_config(self.server_input.text(), self.user_input.text(), self.pass_input.text())
        self.refresh_requested = False
        self.accept()

    def _save_and_refresh(self):
        srv = self.server_input.text().strip()
        usr = self.user_input.text().strip()
        pwd = self.pass_input.text().strip()
        if not srv or not usr or not pwd:
            QMessageBox.warning(self, "Faltan datos", "Completa Servidor, Usuario y Contraseña.")
            return
        se.save_xtream_config(srv, usr, pwd)
        self.refresh_requested = True
        self.accept()


class SportsEventEditorDialog(QDialog):
    """Dialog to create/edit a manual sports event OR override an existing Worker event."""

    def __init__(self, parent=None, *, is_custom: bool, event: dict | None = None, override: dict | None = None, is_pinned: bool = False):
        super().__init__(parent)
        self.is_custom = is_custom
        self.sport_event = event or {}
        self.override = override or {}
        self.reset_requested = False
        self._xtream_channels = se.load_cached_xtream_channels().get("channels") or []

        self.setWindowTitle("Nuevo / Editar evento manual" if is_custom else "Editar override de evento")
        self.resize(580, 560 if is_custom else 490)

        layout = QVBoxLayout(self)
        form = QFormLayout()

        if is_custom:
            self.home_input = QLineEdit(str(self.sport_event.get("home") or ""))
            self.home_input.setPlaceholderText("Ej. CD Guadalajara (opcional para UFC/F1)")
            self.away_input = QLineEdit(str(self.sport_event.get("away") or ""))
            self.away_input.setPlaceholderText("Ej. Cruz Azul")
            self.title_input = QLineEdit(str(self.sport_event.get("event") or ""))
            self.title_input.setPlaceholderText("Se llena solo como 'Local vs Visitante' si lo dejas vacío")
            form.addRow("Equipo Local:", self.home_input)
            form.addRow("Equipo Visitante:", self.away_input)
            form.addRow("Título del evento:", self.title_input)

            self.sport_combo = QComboBox()
            cur_sport = str(self.sport_event.get("sport") or "Soccer")
            selected_idx = 0
            for i, (code, label) in enumerate(se.SPORT_CHOICES):
                self.sport_combo.addItem(label, code)
                if code.lower() == cur_sport.lower():
                    selected_idx = i
            self.sport_combo.setCurrentIndex(selected_idx)
            form.addRow("Deporte:", self.sport_combo)

            self.league_input = QLineEdit(str(self.sport_event.get("league") or ""))
            self.league_input.setPlaceholderText("Ej. Mexican Liga MX, UFC, Champions League")
            form.addRow("Liga / Torneo:", self.league_input)

            self.dt_edit = QDateTimeEdit()
            self.dt_edit.setCalendarPopup(True)
            self.dt_edit.setDisplayFormat("dd/MM/yyyy hh:mm AP")
            existing_dt = se.parse_event_local_dt(self.sport_event) if self.sport_event else None
            if existing_dt is not None:
                self.dt_edit.setDateTime(QDateTime.fromSecsSinceEpoch(int(existing_dt.timestamp())))
            else:
                self.dt_edit.setDateTime(QDateTime.currentDateTime())
            form.addRow("Fecha y hora (local):", self.dt_edit)

            self.duration_spin = QSpinBox()
            self.duration_spin.setRange(60, 480)
            self.duration_spin.setSuffix(" min")
            default_dur = int(self.sport_event.get("durationMinutes") or se.DEFAULT_DURATION_BY_SPORT.get(cur_sport, 180))
            self.duration_spin.setValue(default_dur)
            self.sport_combo.currentIndexChanged.connect(self._on_sport_changed)
            form.addRow("Duración EN VIVO:", self.duration_spin)
        else:
            ev_name = str(self.sport_event.get("event") or "")
            ev_id = str(self.sport_event.get("id") or "")
            ev_time = se.format_local_time_label(self.sport_event)
            lbl_info = QLabel(f"<b>{ev_name}</b><br><span style='color:#888;'>ID: {ev_id}  •  {ev_time}</span>")
            lbl_info.setWordWrap(True)
            layout.addWidget(lbl_info)

            self.title_input = QLineEdit(str(self.override.get("event") or ""))
            self.title_input.setPlaceholderText(ev_name + " (dejar vacío = original)")
            form.addRow("Título custom:", self.title_input)

            self.league_input = QLineEdit(str(self.override.get("league") or ""))
            self.league_input.setPlaceholderText(str(self.sport_event.get("league") or "") + " (dejar vacío = original)")
            form.addRow("Liga custom:", self.league_input)

            self.duration_spin = QSpinBox()
            self.duration_spin.setRange(0, 480)
            self.duration_spin.setSpecialValueText("Automático (según deporte)")
            self.duration_spin.setSuffix(" min")
            self.duration_spin.setValue(int(self.override.get("durationMinutes") or 0))
            form.addRow("Duración EN VIVO:", self.duration_spin)

        # Banner URL + R2 upload button
        banner_row = QHBoxLayout()
        init_thumb = str(self.sport_event.get("thumb") or "") if is_custom else str(self.override.get("thumb") or "")
        self.banner_input = QLineEdit(init_thumb)
        self.banner_input.setPlaceholderText("https://... (opcional o sube imagen local a R2)")
        banner_row.addWidget(self.banner_input, 1)
        self.btn_upload_r2 = QPushButton("Subir a R2...")
        self.btn_upload_r2.clicked.connect(self._upload_banner)
        banner_row.addWidget(self.btn_upload_r2)
        form.addRow("Banner 16:9:", banner_row)

        self.cb_pinned = QCheckBox("⭐ Fijar en el Hero (arriba de todo)")
        self.cb_pinned.setChecked(bool(is_pinned or self.sport_event.get("pinned")))
        form.addRow("", self.cb_pinned)

        self.cb_force_live = QCheckBox("● Forzar estado EN VIVO (ignora horario de inicio)")
        init_live = bool(self.sport_event.get("isLive")) if is_custom else bool(self.override.get("forceLive"))
        self.cb_force_live.setChecked(init_live)
        form.addRow("", self.cb_force_live)

        # Manual channel matching (from local Xtream cache or typed manually)
        init_channels = (
            self.sport_event.get("channels") if is_custom else (self.override.get("channels") or self.sport_event.get("channels"))
        ) or []
        if not isinstance(init_channels, list):
            init_channels = []
        self.channels_input = QLineEdit(", ".join(str(c).strip() for c in init_channels if str(c).strip()))
        self.channels_input.setPlaceholderText("Ej. ES | MOVISTAR DEPORTES, DAZN 1 (separados por coma)")
        form.addRow("Canales asignados:", self.channels_input)

        layout.addLayout(form)

        # Local Xtream live channel picker (uses .cache/xtream_live_channels.json, zero network calls)
        xt_box = QVBoxLayout()
        xt_header = QHBoxLayout()
        xt_lbl = QLabel(
            f"Buscar canal en caché Xtream ({len(self._xtream_channels):,} canales):"
            if self._xtream_channels
            else "Caché Xtream vacía (configura 'Credenciales Xtream' en la pestaña Deportes):"
        )
        xt_lbl.setStyleSheet("font-size: 12px; color: #888;")
        xt_header.addWidget(xt_lbl, 1)
        self.btn_add_xtream_ch = QPushButton("+ Agregar seleccionado")
        self.btn_add_xtream_ch.setEnabled(bool(self._xtream_channels))
        self.btn_add_xtream_ch.clicked.connect(self._add_selected_xtream_channel)
        xt_header.addWidget(self.btn_add_xtream_ch)
        xt_box.addLayout(xt_header)

        self.xtream_search_input = QLineEdit()
        self.xtream_search_input.setPlaceholderText("Filtrar canales Xtream por nombre o categoría (ej. movistar, dazn, gol)...")
        self.xtream_search_input.setEnabled(bool(self._xtream_channels))
        self.xtream_search_input.textChanged.connect(self._filter_xtream_channels)
        xt_box.addWidget(self.xtream_search_input)

        self.xtream_results_list = QListWidget()
        self.xtream_results_list.setMaximumHeight(115)
        self.xtream_results_list.setEnabled(bool(self._xtream_channels))
        self.xtream_results_list.itemDoubleClicked.connect(lambda _: self._add_selected_xtream_channel())
        xt_box.addWidget(self.xtream_results_list)
        layout.addLayout(xt_box)

        if self._xtream_channels:
            self._filter_xtream_channels("")

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Save).setText("Guardar")
        buttons.button(QDialogButtonBox.Cancel).setText("Cancelar")
        if not is_custom and (self.override or is_pinned):
            btn_reset = buttons.addButton("Restaurar original", QDialogButtonBox.ResetRole)
            btn_reset.clicked.connect(self._on_reset)
        buttons.accepted.connect(self._validate_and_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _on_sport_changed(self):
        code = self.sport_combo.currentData()
        if code in se.DEFAULT_DURATION_BY_SPORT:
            self.duration_spin.setValue(se.DEFAULT_DURATION_BY_SPORT[code])

    def _upload_banner(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Seleccionar banner 16:9",
            str(Path.home() / "Desktop"),
            "Imágenes (*.png *.jpg *.jpeg *.webp)",
        )
        if not path:
            return
        self.btn_upload_r2.setEnabled(False)
        self.btn_upload_r2.setText("Subiendo...")
        QApplication.processEvents()
        try:
            slug_hint = self.title_input.text().strip() or str(self.sport_event.get("event") or "event")
            public_url = se.upload_sports_banner_to_r2(path, slug_hint=slug_hint)
            self.banner_input.setText(public_url)
            QMessageBox.information(self, "R2", f"Banner convertido a WebP y subido a R2:\n{public_url}")
        except Exception as e:
            QMessageBox.critical(self, "Error subiendo a R2", str(e))
        finally:
            self.btn_upload_r2.setEnabled(True)
            self.btn_upload_r2.setText("Subir a R2...")

    def _filter_xtream_channels(self, query: str):
        self.xtream_results_list.clear()
        q = (query or "").strip().lower()
        tokens = [t for t in q.split() if t]
        shown = 0
        for ch in self._xtream_channels:
            name = str(ch.get("name") or "")
            cat = str(ch.get("category") or "")
            hay = f"{name} {cat}".lower()
            if tokens and not all(t in hay for t in tokens):
                continue
            label = f"{name}  [{cat}]" if cat else name
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, name)
            self.xtream_results_list.addItem(item)
            shown += 1
            if shown >= 80:
                break

    def _add_selected_xtream_channel(self):
        item = self.xtream_results_list.currentItem()
        if not item:
            return
        ch_name = str(item.data(Qt.UserRole) or "").strip()
        if not ch_name:
            return
        current = self.selected_channels()
        if ch_name not in current:
            current.append(ch_name)
            self.channels_input.setText(", ".join(current))

    def selected_channels(self) -> list[str]:
        raw = self.channels_input.text().strip()
        if not raw:
            return []
        return list(dict.fromkeys(part.strip() for part in raw.split(",") if part.strip()))

    def _on_reset(self):
        self.reset_requested = True
        self.accept()

    def _validate_and_accept(self):
        if self.is_custom:
            home = self.home_input.text().strip()
            away = self.away_input.text().strip()
            title = self.title_input.text().strip()
            if not title and not (home and away):
                QMessageBox.warning(self, "Falta título", "Escribe Equipo Local + Visitante, o un Título del evento.")
                return
        self.accept()


class CatalogManagerWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("TiviStream Catalog v2 Manager")
        self.resize(1120, 760)
        self.conn = sc.init_db()
        br2.init_r2_db(self.conn)
        br.init_ratings_table(self.conn)
        self.worker: ScrapeWorker | None = None
        self.r2_worker: R2SyncWorker | None = None
        self.tabs_build_worker: TabsBuildWorker | None = None
        self.sports_worker: SportsFetchWorker | None = None
        self.xtream_worker: XtreamRefreshWorker | None = None
        self.poster_loader = PosterThumbLoader(self)
        self.poster_loader.loaded.connect(self._on_poster_loaded)
        self._poster_labels_by_url: dict[str, list[QLabel]] = {}
        self.banner_loader = BannerThumbLoader(self)
        self.banner_loader.loaded.connect(self._on_banner_loaded)
        self._banner_labels_by_url: dict[str, list[QLabel]] = {}
        self._catalog_index: list[dict] = []
        self._sports_worker_events: list[dict] = []
        self._sports_generated_at: str = ""
        self._sports_loaded_once: bool = False
        self._pause_search_timer = QTimer(self)
        self._pause_search_timer.setSingleShot(True)
        self._pause_search_timer.setInterval(150)
        self._pause_search_timer.timeout.connect(self._render_catalog_search_results)
        self._sports_search_timer = QTimer(self)
        self._sports_search_timer.setSingleShot(True)
        self._sports_search_timer.setInterval(120)
        self._sports_search_timer.timeout.connect(self._render_sports_table)

        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_scrape_tab(), "Scrapear y Publicar")
        self._tabs_cfg_tab_idx = self.tabs.addTab(self._build_tabs_config_tab(), "Películas / Series / Filtros TMDB")
        self.tabs.addTab(self._build_titles_tab(), "Títulos en Español")
        self.tabs.addTab(self._build_xtream_provider_tab(), "Proveedor Xtream")
        self._sports_tab_idx = self.tabs.addTab(self._build_sports_tab(), "Eventos de hoy (Deportes)")
        self.tabs.currentChanged.connect(self._on_tab_changed)
        self.setCentralWidget(self.tabs)

        self._refresh_stats()
        self._load_titles_table()
        self._render_sports_table()
        self._refresh_tabs_cfg_sidebar()

    def _on_tab_changed(self, idx: int):
        if idx == self._sports_tab_idx and not self._sports_loaded_once:
            self._sports_loaded_once = True
            self._fetch_sports_events()

    # --- Tab 4: Eventos de hoy (Deportes) ---
    def _build_sports_tab(self) -> QWidget:
        w = QWidget()
        root = QVBoxLayout(w)

        info = QLabel(
            "Controla los eventos de /sports/today.json sin llenar todo a mano: fija finales en el Hero, "
            "ajusta duración (ej. 180 o 240 min), sube banners a R2, oculta partidos ya terminados o crea eventos manuales. "
            "Los cambios se guardan en sports_overrides.json y se aplican al pulsar 'Publicar a GitHub'."
        )
        info.setWordWrap(True)
        info.setStyleSheet("color: #888; padding: 2px 0 6px 0;")
        root.addWidget(info)

        bar = QHBoxLayout()
        self.sports_search_input = QLineEdit()
        self.sports_search_input.setPlaceholderText("Buscar equipo, liga, deporte o ID...")
        self.sports_search_input.textChanged.connect(lambda _: self._sports_search_timer.start())
        bar.addWidget(self.sports_search_input, 1)

        self.sports_filter_combo = QComboBox()
        self.sports_filter_combo.addItem("Todos los deportes", "all")
        for code, label in se.SPORT_CHOICES:
            self.sports_filter_combo.addItem(label, code.lower())
        self.sports_filter_combo.addItem("⭐ Fijados / Editados", "modified")
        self.sports_filter_combo.addItem("Solo Manuales", "custom")
        self.sports_filter_combo.addItem("Solo Ocultos", "hidden")
        self.sports_filter_combo.currentIndexChanged.connect(lambda _: self._render_sports_table())
        bar.addWidget(self.sports_filter_combo)

        self.btn_sports_reload = QPushButton("Recargar eventos")
        self.btn_sports_reload.clicked.connect(self._fetch_sports_events)
        bar.addWidget(self.btn_sports_reload)

        btn_new = QPushButton("+ Nuevo evento")
        btn_new.setStyleSheet(
            "QPushButton { background: #1D63D6; color: white; font-weight: bold; padding: 6px 12px; border-radius: 5px; }"
            "QPushButton:hover { background: #2673F0; }"
        )
        btn_new.clicked.connect(self._open_new_custom_sport_dialog)
        bar.addWidget(btn_new)

        btn_prune = QPushButton("Limpiar pasados")
        btn_prune.clicked.connect(self._prune_sports_overrides)
        bar.addWidget(btn_prune)

        btn_pub = QPushButton("Publicar a GitHub")
        btn_pub.setStyleSheet("font-weight: bold; padding: 6px 12px;")
        btn_pub.clicked.connect(self._git_push)
        bar.addWidget(btn_pub)
        root.addLayout(bar)

        xt_bar = QHBoxLayout()
        btn_xt_cfg = QPushButton("Credenciales Xtream...")
        btn_xt_cfg.clicked.connect(self._open_xtream_credentials_dialog)
        xt_bar.addWidget(btn_xt_cfg)

        self.btn_xt_refresh = QPushButton("↻ Actualizar canales Xtream")
        self.btn_xt_refresh.clicked.connect(self._refresh_xtream_channels)
        xt_bar.addWidget(self.btn_xt_refresh)

        self.xtream_cache_label = QLabel("")
        self.xtream_cache_label.setStyleSheet("font-size: 12px; color: #777;")
        xt_bar.addWidget(self.xtream_cache_label, 1)
        root.addLayout(xt_bar)
        self._update_xtream_cache_label()

        self.sports_status_label = QLabel("Abre esta pestaña o pulsa 'Recargar eventos' para cargar /sports/today.json.")
        self.sports_status_label.setStyleSheet("font-size: 12px; color: #777;")
        root.addWidget(self.sports_status_label)

        self.sports_table = QTableWidget(0, 6)
        self.sports_table.setHorizontalHeaderLabels(
            ["Banner", "Evento / Liga", "Deporte", "Hora local", "Estado / Ventana", "Acciones"]
        )
        self.sports_table.verticalHeader().setVisible(False)
        self.sports_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.sports_table.setSelectionMode(QTableWidget.NoSelection)
        hdr = self.sports_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.Fixed)
        self.sports_table.setColumnWidth(0, 100)
        hdr.setSectionResizeMode(1, QHeaderView.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(5, QHeaderView.Fixed)
        self.sports_table.setColumnWidth(5, 225)
        root.addWidget(self.sports_table, 1)
        return w

    def _make_banner_cell(self, thumb_url: str) -> QWidget:
        lbl = QLabel()
        lbl.setFixedSize(86, 48)
        lbl.setAlignment(Qt.AlignCenter)
        lbl.setStyleSheet("background: #1E1E22; border-radius: 4px; color: #666; font-size: 10px;")
        if thumb_url:
            cached = self.banner_loader.get_cached(thumb_url)
            if cached is not None:
                lbl.setPixmap(cached)
            else:
                lbl.setText("...")
                self._banner_labels_by_url.setdefault(thumb_url, []).append(lbl)
                self.banner_loader.request(thumb_url)
        else:
            lbl.setText("Sin arte")
        wrap = QWidget()
        lay = QHBoxLayout(wrap)
        lay.setContentsMargins(6, 4, 6, 4)
        lay.setAlignment(Qt.AlignCenter)
        lay.addWidget(lbl)
        return wrap

    def _on_banner_loaded(self, url: str, raw: bytes):
        pm = self.banner_loader.store_pixmap(url, raw)
        if pm is None:
            return
        labels = self._banner_labels_by_url.pop(url, [])
        for lbl in labels:
            try:
                lbl.setText("")
                lbl.setPixmap(pm)
            except RuntimeError:
                pass

    def _fetch_sports_events(self):
        if self.sports_worker is not None and self.sports_worker.isRunning():
            return
        self.btn_sports_reload.setEnabled(False)
        self.sports_status_label.setText("Cargando eventos en vivo desde el worker (/sports/today.json)...")
        self.sports_worker = SportsFetchWorker()
        self.sports_worker.loaded.connect(self._on_sports_fetched)
        self.sports_worker.failed.connect(self._on_sports_fetch_failed)
        self.sports_worker.start()

    def _on_sports_fetched(self, events: list, generated_at: str):
        self.btn_sports_reload.setEnabled(True)
        self._sports_worker_events = events
        self._sports_generated_at = generated_at
        self._render_sports_table()

    def _on_sports_fetch_failed(self, err: str):
        self.btn_sports_reload.setEnabled(True)
        self.sports_status_label.setText(f"No se pudo cargar /sports/today.json: {err} (mostrando eventos manuales locales)")
        self._render_sports_table()

    def _render_sports_table(self):
        ov_file = se.load_overrides()
        hidden_set = set(ov_file.get("hiddenIds") or [])
        pinned_list = list(ov_file.get("pinnedIds") or [])
        pinned_set = set(pinned_list)
        overrides_map = ov_file.get("overrides") or {}
        custom_events = ov_file.get("customEvents") or []

        # Merge local custom events + worker events (local overrides always reflect immediately in the UI)
        merged: list[dict] = []
        seen_ids: set[str] = set()
        for ce in custom_events:
            eid = str(ce.get("id") or "")
            if not eid:
                continue
            seen_ids.add(eid)
            merged.append({**ce, "_is_custom": True})
        for we in self._sports_worker_events:
            eid = str(we.get("id") or "")
            if not eid or eid in seen_ids:
                continue
            seen_ids.add(eid)
            merged.append({**we, "_is_custom": False})

        # Also show hidden IDs that are no longer in the worker feed (if user selects 'Solo Ocultos')
        for hid in hidden_set:
            if hid not in seen_ids:
                merged.append({
                    "id": hid,
                    "event": f"(Evento oculto #{hid})",
                    "sport": "",
                    "league": "",
                    "thumb": "",
                    "status": "",
                    "isLive": False,
                    "_is_custom": False,
                })

        query = self.sports_search_input.text().strip().lower()
        filt = self.sports_filter_combo.currentData()
        today_local = datetime.now().astimezone().date()

        rows: list[dict] = []
        for ev in merged:
            eid = str(ev.get("id") or "")
            is_custom = bool(ev.get("_is_custom"))
            is_hidden = eid in hidden_set
            is_pinned = eid in pinned_set or bool(ev.get("pinned"))
            ov = overrides_map.get(eid) or {}
            has_ov = bool(ov) or is_pinned
            local_dt = se.parse_event_local_dt(ev)

            # Only show today's local events (matching the TV app), unless viewing hidden/custom/modified or pinned
            if filt not in ("hidden", "custom", "modified") and not is_custom and not is_pinned:
                if local_dt is not None:
                    if local_dt.date() != today_local:
                        continue
                else:
                    raw_date = str(ev.get("date") or "").strip()[:10]
                    if raw_date and raw_date != today_local.isoformat():
                        continue

            if filt == "hidden":
                if not is_hidden:
                    continue
            elif filt == "custom":
                if not is_custom:
                    continue
            elif filt == "modified":
                if not (has_ov or is_custom or is_hidden):
                    continue
            elif filt != "all":
                sp = str(ev.get("sport") or "").lower()
                if filt not in sp:
                    continue

            eff_title = str(ov.get("event") or ev.get("event") or "")
            eff_league = str(ov.get("league") or ev.get("league") or "")
            if query:
                hay = " ".join([
                    eff_title,
                    eff_league,
                    str(ev.get("home") or ""),
                    str(ev.get("away") or ""),
                    str(ev.get("sport") or ""),
                    eid,
                ]).lower()
                if query not in hay:
                    continue

            rows.append({
                "ev": ev,
                "eid": eid,
                "is_custom": is_custom,
                "is_hidden": is_hidden,
                "is_pinned": is_pinned,
                "ov": ov,
                "eff_title": eff_title,
                "eff_league": eff_league,
                "eff_thumb": str(ov.get("thumb") or ev.get("thumb") or ""),
                "eff_duration": ov.get("durationMinutes") or ev.get("durationMinutes"),
                "eff_live": bool(ov.get("forceLive")) or bool(ev.get("isLive")),
            })

        # Sort: Pinned -> Manual -> Not hidden -> Live -> Has thumb -> Timestamp
        rows.sort(
            key=lambda r: (
                0 if r["is_pinned"] else 1,
                0 if r["is_custom"] else 1,
                1 if r["is_hidden"] else 0,
                0 if r["eff_live"] else 1,
                0 if r["eff_thumb"] else 1,
                str(r["ev"].get("timestamp") or r["ev"].get("date") or "9999"),
            )
        )

        shown = rows[:150]
        gen_short = self._sports_generated_at[11:19] + " UTC" if len(self._sports_generated_at) >= 19 else "local"
        self.sports_status_label.setText(
            f"Mostrando {len(shown)} de {len(rows)} eventos  •  Worker: {len(self._sports_worker_events)} ({gen_short})  •  "
            f"Manuales: {len(custom_events)}  •  Fijados: {len(pinned_set)}  •  Editados: {len(overrides_map)}  •  Ocultos: {len(hidden_set)}"
        )

        self._banner_labels_by_url.clear()
        self.sports_table.setRowCount(len(shown))
        for r_idx, item in enumerate(shown):
            self.sports_table.setRowHeight(r_idx, 62)
            self.sports_table.setCellWidget(r_idx, 0, self._make_banner_cell(item["eff_thumb"]))

            tags = []
            if item["is_pinned"]:
                tags.append("⭐ HERO")
            if item["is_custom"]:
                tags.append("MANUAL")
            if item["eff_live"]:
                tags.append("● EN VIVO")
            if item["ov"]:
                tags.append("EDITADO")
            if item["is_hidden"]:
                tags.append("OCULTO")
            tag_str = "  •  ".join(tags)
            subtitle = item["eff_league"] or item["eid"]
            if tag_str:
                title_cell = f"{item['eff_title']}\n{subtitle}  |  {tag_str}"
            else:
                title_cell = f"{item['eff_title']}\n{subtitle}"
            self.sports_table.setItem(r_idx, 1, QTableWidgetItem(title_cell))
            self.sports_table.setItem(r_idx, 2, QTableWidgetItem(str(item["ev"].get("sport") or "—")))
            self.sports_table.setItem(r_idx, 3, QTableWidgetItem(se.format_local_time_label(item["ev"])))

            dur = item["eff_duration"]
            status_raw = str(item["ev"].get("status") or "").strip()
            dur_str = f"{dur} min" if dur else "auto"
            state_str = f"{status_raw}\nVentana: {dur_str}" if status_raw else f"Ventana: {dur_str}"
            self.sports_table.setItem(r_idx, 4, QTableWidgetItem(state_str))

            # Action buttons
            act_wrap = QWidget()
            al = QHBoxLayout(act_wrap)
            al.setContentsMargins(4, 10, 4, 10)
            al.setSpacing(4)

            btn_pin = QPushButton("★" if item["is_pinned"] else "☆")
            btn_pin.setToolTip("Quitar del Hero" if item["is_pinned"] else "Fijar en el Hero")
            btn_pin.setFixedWidth(32)
            if item["is_pinned"]:
                btn_pin.setStyleSheet("QPushButton { background: #C88A00; color: white; font-weight: bold; border-radius: 4px; padding: 4px; }")
            btn_pin.clicked.connect(lambda _c=False, eid=item["eid"]: self._toggle_sport_pin(eid))
            al.addWidget(btn_pin)

            btn_edit = QPushButton("Editar")
            btn_edit.setFixedWidth(56)
            btn_edit.clicked.connect(
                lambda _c=False, it=item: self._open_edit_sport_dialog(it)
            )
            al.addWidget(btn_edit)

            if item["is_custom"]:
                btn_del = QPushButton("Borrar")
                btn_del.setFixedWidth(60)
                btn_del.setStyleSheet("QPushButton { background: #9E2A2B; color: white; border-radius: 4px; padding: 4px 6px; }")
                btn_del.clicked.connect(lambda _c=False, eid=item["eid"], t=item["eff_title"]: self._delete_custom_sport(eid, t))
                al.addWidget(btn_del)
            else:
                btn_hide = QPushButton("Mostrar" if item["is_hidden"] else "Ocultar")
                btn_hide.setFixedWidth(66)
                if item["is_hidden"]:
                    btn_hide.setStyleSheet("QPushButton { background: #1E7E34; color: white; border-radius: 4px; padding: 4px 6px; }")
                else:
                    btn_hide.setStyleSheet("QPushButton { background: #555; color: white; border-radius: 4px; padding: 4px 6px; }")
                btn_hide.clicked.connect(lambda _c=False, eid=item["eid"]: self._toggle_sport_hide(eid))
                al.addWidget(btn_hide)

            self.sports_table.setCellWidget(r_idx, 5, act_wrap)

    def _toggle_sport_pin(self, event_id: str):
        now_pinned = se.toggle_pin(event_id)
        self._render_sports_table()
        self._refresh_stats()
        self.log_box.append(f"[Deportes] {'Fijado en Hero' if now_pinned else 'Quitado del Hero'}: {event_id}")

    def _toggle_sport_hide(self, event_id: str):
        now_hidden = se.toggle_hide(event_id)
        self._render_sports_table()
        self._refresh_stats()
        self.log_box.append(f"[Deportes] {'Ocultado' if now_hidden else 'Visible de nuevo'}: {event_id}")

    def _update_xtream_cache_label(self):
        cached = se.load_cached_xtream_channels()
        cnt = len(cached.get("channels") or [])
        ts = cached.get("fetchedAt") or ""
        if cnt:
            self.xtream_cache_label.setText(f"Xtream caché local: {cnt:,} canales ({ts})")
        else:
            self.xtream_cache_label.setText("Xtream caché local: sin descargar (pulsa 'Credenciales Xtream...')")

    def _open_xtream_credentials_dialog(self):
        dlg = XtreamCredentialsDialog(self)
        if dlg.exec() == QDialog.Accepted:
            self._update_xtream_cache_label()
            if dlg.refresh_requested:
                self._refresh_xtream_channels()

    def _refresh_xtream_channels(self):
        if self.xtream_worker and self.xtream_worker.isRunning():
            return
        cfg = se.load_xtream_config()
        if not cfg.get("server") or not cfg.get("username") or not cfg.get("password"):
            self._open_xtream_credentials_dialog()
            return
        self.btn_xt_refresh.setEnabled(False)
        self.btn_xt_refresh.setText("Actualizando canales...")
        self.xtream_cache_label.setText("Consultando canales en vivo al servidor Xtream...")
        self.xtream_worker = XtreamRefreshWorker()
        self.xtream_worker.finished_ok.connect(self._on_xtream_channels_loaded)
        self.xtream_worker.failed.connect(self._on_xtream_channels_failed)
        self.xtream_worker.start()

    def _on_xtream_channels_loaded(self, payload: dict):
        self.btn_xt_refresh.setEnabled(True)
        self.btn_xt_refresh.setText("↻ Actualizar canales Xtream")
        self._update_xtream_cache_label()
        cnt = len(payload.get("channels") or [])
        self.log_box.append(f"[Deportes/Xtream] Caché local actualizada: {cnt:,} canales en vivo.")
        QMessageBox.information(self, "Xtream actualizado", f"Se guardaron {cnt:,} canales en vivo en la caché local.")

    def _on_xtream_channels_failed(self, err: str):
        self.btn_xt_refresh.setEnabled(True)
        self.btn_xt_refresh.setText("↻ Actualizar canales Xtream")
        self._update_xtream_cache_label()
        self.log_box.append(f"[Deportes/Xtream] Error actualizando canales: {err}")
        QMessageBox.warning(self, "Error Xtream", f"No se pudieron descargar los canales:\n{err}")

    def _open_new_custom_sport_dialog(self):
        dlg = SportsEventEditorDialog(self, is_custom=True)
        if dlg.exec() == QDialog.Accepted:
            local_dt = datetime.fromtimestamp(dlg.dt_edit.dateTime().toSecsSinceEpoch()).astimezone()
            entry = se.add_or_update_custom_event(
                event_id=None,
                home=dlg.home_input.text(),
                away=dlg.away_input.text(),
                title=dlg.title_input.text(),
                sport=str(dlg.sport_combo.currentData() or "Soccer"),
                league=dlg.league_input.text(),
                local_dt=local_dt,
                duration_minutes=dlg.duration_spin.value(),
                thumb=dlg.banner_input.text(),
                pinned=dlg.cb_pinned.isChecked(),
                force_live=dlg.cb_force_live.isChecked(),
                channels=dlg.selected_channels(),
            )
            self._render_sports_table()
            self._refresh_stats()
            self.log_box.append(f"[Deportes] Creado evento manual '{entry['event']}' ({entry['id']}).")

    def _open_edit_sport_dialog(self, item: dict):
        is_custom = item["is_custom"]
        dlg = SportsEventEditorDialog(
            self,
            is_custom=is_custom,
            event=item["ev"],
            override=item["ov"],
            is_pinned=item["is_pinned"],
        )
        if dlg.exec() != QDialog.Accepted:
            return
        if is_custom:
            local_dt = datetime.fromtimestamp(dlg.dt_edit.dateTime().toSecsSinceEpoch()).astimezone()
            entry = se.add_or_update_custom_event(
                event_id=item["eid"],
                home=dlg.home_input.text(),
                away=dlg.away_input.text(),
                title=dlg.title_input.text(),
                sport=str(dlg.sport_combo.currentData() or "Soccer"),
                league=dlg.league_input.text(),
                local_dt=local_dt,
                duration_minutes=dlg.duration_spin.value(),
                thumb=dlg.banner_input.text(),
                pinned=dlg.cb_pinned.isChecked(),
                force_live=dlg.cb_force_live.isChecked(),
                channels=dlg.selected_channels(),
            )
            self.log_box.append(f"[Deportes] Actualizado evento manual '{entry['event']}'.")
        elif dlg.reset_requested:
            se.clear_event_override(item["eid"])
            self.log_box.append(f"[Deportes] Restaurado evento original: {item['eid']}.")
        else:
            dur = dlg.duration_spin.value()
            se.set_event_override(
                item["eid"],
                thumb=dlg.banner_input.text(),
                duration_minutes=dur if dur > 0 else None,
                force_live=dlg.cb_force_live.isChecked(),
                event_title=dlg.title_input.text(),
                league=dlg.league_input.text(),
                pinned=dlg.cb_pinned.isChecked(),
                channels=dlg.selected_channels(),
            )
            self.log_box.append(f"[Deportes] Guardado override para '{item['eff_title']}' ({item['eid']}).")
        self._render_sports_table()
        self._refresh_stats()

    def _delete_custom_sport(self, event_id: str, title: str):
        ans = QMessageBox.question(self, "Eliminar evento manual", f"¿Eliminar '{title}'?")
        if ans != QMessageBox.Yes:
            return
        se.delete_custom_event(event_id)
        self._render_sports_table()
        self._refresh_stats()
        self.log_box.append(f"[Deportes] Eliminado evento manual '{title}'.")

    def _prune_sports_overrides(self):
        live_ids = {str(e.get("id") or "") for e in self._sports_worker_events if e.get("id")}
        removed = se.prune_stale_overrides(live_ids)
        self._render_sports_table()
        self._refresh_stats()
        QMessageBox.information(self, "Limpieza lista", f"Se limpiaron {removed} override(s)/evento(s) pasados.")

    # --- Tab 1: Scrape & Push ---
    def _build_scrape_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)

        self.stats_label = QLabel("")
        self.stats_label.setStyleSheet("font-weight: bold; padding: 4px 0;")
        layout.addWidget(self.stats_label)

        # TMDB key + MDBList key + Pool size
        row_cfg = QHBoxLayout()
        row_cfg.addWidget(QLabel("TMDB API Key:"))
        self.tmdb_input = QLineEdit(detect_default_tmdb_key())
        self.tmdb_input.setEchoMode(QLineEdit.PasswordEchoOnEdit)
        row_cfg.addWidget(self.tmdb_input, 1)

        row_cfg.addWidget(QLabel("MDBList API Key:"))
        self.mdblist_input = QLineEdit(br.detect_default_mdblist_key())
        self.mdblist_input.setEchoMode(QLineEdit.PasswordEchoOnEdit)
        row_cfg.addWidget(self.mdblist_input, 1)

        row_cfg.addWidget(QLabel("Pool Size:"))
        self.pool_spin = QSpinBox()
        self.pool_spin.setRange(30, 300)
        self.pool_spin.setValue(120)
        row_cfg.addWidget(self.pool_spin)
        layout.addLayout(row_cfg)

        # Checkboxes
        checks = QHBoxLayout()
        self.cb_home = QCheckBox("Normal: Home (80 filas)")
        self.cb_home.setChecked(True)
        self.cb_norm_cats = QCheckBox("Normal: Categorías (21 géneros)")
        self.cb_norm_cats.setChecked(True)
        self.cb_kids_home = QCheckBox("Kids: Home")
        self.cb_kids_home.setChecked(False)
        self.cb_kids_cats = QCheckBox("Kids: Categorías (17 géneros)")
        self.cb_kids_cats.setChecked(False)
        self.cb_movies_series = QCheckBox("Películas + Series + Filtros TMDB")
        self.cb_movies_series.setChecked(True)
        for cb in (self.cb_home, self.cb_norm_cats, self.cb_kids_home, self.cb_kids_cats, self.cb_movies_series):
            checks.addWidget(cb)
        layout.addLayout(checks)

        r2_row = QHBoxLayout()
        self.cb_r2_sync = QCheckBox("Subir imágenes nuevas a Cloudflare R2 (WebP) al terminar el scrapeo")
        self.cb_r2_sync.setChecked(True)
        r2_row.addWidget(self.cb_r2_sync)
        r2_row.addStretch(1)
        layout.addLayout(r2_row)

        # Action buttons
        btns = QHBoxLayout()
        self.btn_scrape = QPushButton("Scrapear / Actualizar Seleccionados")
        self.btn_scrape.setStyleSheet("padding: 8px 16px; font-weight: bold;")
        self.btn_scrape.clicked.connect(self._start_scrape)
        btns.addWidget(self.btn_scrape)

        self.btn_r2_sync = QPushButton("Sincronizar R2 (WebP)")
        self.btn_r2_sync.setStyleSheet("padding: 8px 16px;")
        self.btn_r2_sync.clicked.connect(self._start_r2_sync)
        btns.addWidget(self.btn_r2_sync)

        self.btn_push = QPushButton("Subir cambios a GitHub (tivistream-catalog)")
        self.btn_push.setStyleSheet("padding: 8px 16px;")
        self.btn_push.clicked.connect(self._git_push)
        btns.addWidget(self.btn_push)
        layout.addLayout(btns)

        # Live log
        self.log_box = QTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setStyleSheet("font-family: Menlo, monospace; font-size: 12px;")
        layout.addWidget(self.log_box, 1)
        return w

    # --- Tab 2: Spanish Titles ---
    def _build_titles_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)

        top = QHBoxLayout()
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Buscar por ID, inglés o español...")
        self.search_input.textChanged.connect(self._filter_titles_table)
        top.addWidget(self.search_input, 1)

        btn_reload = QPushButton("Recargar")
        btn_reload.clicked.connect(self._load_titles_table)
        top.addWidget(btn_reload)

        btn_save = QPushButton("Guardar y aplicar a todos los JSON")
        btn_save.setStyleSheet("font-weight: bold; padding: 6px 14px;")
        btn_save.clicked.connect(self._save_titles)
        top.addWidget(btn_save)
        layout.addLayout(top)

        self.titles_table = QTableWidget(0, 3)
        self.titles_table.setHorizontalHeaderLabels(["Row ID", "Título (Inglés)", "Título (Español - editable)"])
        hdr = self.titles_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.Stretch)
        layout.addWidget(self.titles_table, 1)
        return w

    # --- Tab 3: Paused / Stand-by Titles ---
    # --- Tab 3: Proveedor Xtream (Escáner + Mapa local por TMDB ID) ---
    def _build_xtream_provider_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setSpacing(10)

        title = QLabel("Escáner de Proveedor Xtream Codes → Mapa TMDB")
        title.setStyleSheet("font-weight: bold; font-size: 15px;")
        layout.addWidget(title)

        desc = QLabel(
            "Escanea las películas y series de tu proveedor Xtream, las cruza con tu catálogo local "
            "(tmdb_id, poster_hash y título+año) y genera la base SQLite y el mapa compacto de calidades/idiomas "
            "en .cache/xtream_provider_map.json."
        )
        desc.setWordWrap(True)
        desc.setStyleSheet("color: #aaa;")
        layout.addWidget(desc)

        creds_path = Path(__file__).resolve().parent.parent / ".cache" / "xtream_scanner_creds.json"
        saved_creds = {}
        if creds_path.exists():
            try:
                saved_creds = json.loads(creds_path.read_text(encoding="utf-8"))
            except Exception:
                saved_creds = {}

        form = QHBoxLayout()
        self.xp_server_input = QLineEdit(saved_creds.get("server", ""))
        self.xp_server_input.setPlaceholderText("http://servidor:puerto")
        self.xp_user_input = QLineEdit(saved_creds.get("user", ""))
        self.xp_user_input.setPlaceholderText("Usuario")
        self.xp_pass_input = QLineEdit(saved_creds.get("password", ""))
        self.xp_pass_input.setPlaceholderText("Contraseña")
        self.xp_pass_input.setEchoMode(QLineEdit.Password)

        form.addWidget(QLabel("Servidor:"))
        form.addWidget(self.xp_server_input, 3)
        form.addWidget(QLabel("Usuario:"))
        form.addWidget(self.xp_user_input, 1)
        form.addWidget(QLabel("Clave:"))
        form.addWidget(self.xp_pass_input, 1)
        layout.addLayout(form)

        btn_row = QHBoxLayout()
        self.xp_scan_btn = QPushButton("Escanear proveedor y actualizar mapa")
        self.xp_scan_btn.setStyleSheet("padding: 8px 16px; font-weight: bold;")
        self.xp_scan_btn.clicked.connect(self._run_xtream_provider_scan)
        self.xp_publish_btn = QPushButton("Publicar mapa al CDN")
        self.xp_publish_btn.setStyleSheet("padding: 8px 16px; font-weight: bold;")
        self.xp_publish_btn.clicked.connect(self._publish_xtream_provider_map)
        self.xp_status_label = QLabel("Listo.")
        self.xp_status_label.setStyleSheet("color: #aaa;")
        btn_row.addWidget(self.xp_scan_btn)
        btn_row.addWidget(self.xp_publish_btn)
        btn_row.addWidget(self.xp_status_label, 1)
        layout.addLayout(btn_row)

        self.xp_log = QTextEdit()
        self.xp_log.setReadOnly(True)
        self.xp_log.setStyleSheet("font-family: Menlo, monospace; font-size: 12px;")
        layout.addWidget(self.xp_log, 1)

        self._xp_scan_thread: QThread | None = None
        return w

    def _run_xtream_provider_scan(self):
        server = self.xp_server_input.text().strip()
        user = self.xp_user_input.text().strip()
        password = self.xp_pass_input.text().strip()
        if not server or not user or not password:
            QMessageBox.warning(self, "Datos incompletos", "Ingresa servidor, usuario y contraseña.")
            return

        creds_path = Path(__file__).resolve().parent.parent / ".cache" / "xtream_scanner_creds.json"
        creds_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            creds_path.write_text(
                json.dumps({"server": server, "user": user, "password": password}, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

        self.xp_scan_btn.setEnabled(False)
        self.xp_status_label.setText("Escaneando proveedor…")
        self.xp_log.clear()

        class _ScanThread(QThread):
            done = Signal(int, str)

            def run(self_t):
                try:
                    repo_root = Path(__file__).resolve().parent.parent
                    proc = subprocess.run(
                        [
                            sys.executable,
                            str(repo_root / "tools" / "scan_xtream_provider.py"),
                            "--server",
                            server,
                            "--user",
                            user,
                            "--password",
                            password,
                        ],
                        cwd=str(repo_root),
                        capture_output=True,
                        text=True,
                        timeout=180,
                    )
                    out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
                    self_t.done.emit(proc.returncode, out.strip())
                except Exception as exc:
                    self_t.done.emit(1, f"Error ejecutando escáner: {exc}")

        t = _ScanThread(self)
        t.done.connect(self._on_xtream_provider_scan_done)
        self._xp_scan_thread = t
        t.start()

    def _on_xtream_provider_scan_done(self, code: int, output: str):
        self.xp_scan_btn.setEnabled(True)
        self.xp_log.setPlainText(output)
        if code == 0:
            self.xp_status_label.setText("Escaneo completado y mapa guardado en .cache/xtream_provider_map.json")
        else:
            self.xp_status_label.setText(f"Error (código {code}). Revisa el log.")

    def _publish_xtream_provider_map(self):
        repo_root = Path(__file__).resolve().parent.parent
        src = repo_root / ".cache" / "xtream_provider_map.json"
        if not src.exists():
            QMessageBox.warning(self, "Sin mapa", "Primero ejecuta el escaneo del proveedor.")
            return
        self.xp_publish_btn.setEnabled(False)
        self.xp_status_label.setText("Publicando providers/xtream_default.json al CDN…")

        class _PublishThread(QThread):
            done = Signal(int, str)

            def run(self_t):
                try:
                    dst = repo_root / "providers" / "xtream_default.json"
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(src.read_bytes())

                    idx_path = repo_root / "index.json"
                    if idx_path.exists():
                        idx_data = json.loads(idx_path.read_text(encoding="utf-8"))
                        if idx_data.get("xtreamProviderMap") != "providers/xtream_default.json":
                            idx_data["xtreamProviderMap"] = "providers/xtream_default.json"
                            idx_path.write_text(json.dumps(idx_data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

                    subprocess.run(["git", "-C", str(repo_root), "add", "providers/xtream_default.json", "index.json"], check=True)
                    st = subprocess.run(["git", "-C", str(repo_root), "diff", "--cached", "--quiet"])
                    if st.returncode == 0:
                        self_t.done.emit(0, "Sin cambios nuevos en providers/xtream_default.json.")
                        return
                    subprocess.run(
                        ["git", "-C", str(repo_root), "commit", "-m", "chore: update xtream_default provider map"],
                        check=True,
                        capture_output=True,
                        text=True,
                    )
                    push = subprocess.run(
                        ["git", "-C", str(repo_root), "push"],
                        check=True,
                        capture_output=True,
                        text=True,
                    )
                    self_t.done.emit(0, "Publicado al CDN correctamente.\n" + (push.stdout or push.stderr or ""))
                except Exception as exc:
                    self_t.done.emit(1, f"Error al publicar: {exc}")

        t = _PublishThread(self)
        t.done.connect(self._on_xtream_provider_publish_done)
        self._xp_publish_thread = t
        t.start()

    def _on_xtream_provider_publish_done(self, code: int, msg: str):
        self.xp_publish_btn.setEnabled(True)
        self.xp_log.append("\n" + msg)
        self.xp_status_label.setText("Publicado al CDN." if code == 0 else "Error al publicar.")

    def _build_paused_tab(self) -> QWidget:
        w = QWidget()
        root = QVBoxLayout(w)

        info = QLabel(
            "Busca películas o series del catálogo y ponlas en Stand-by para ocultarlas solo en modo Xtream "
            "(Android TV, iOS y tvOS) vía index.json. En modo Addon siguen saliendo normal y rows/*.json no se toca."
        )
        info.setWordWrap(True)
        info.setStyleSheet("color: #888; padding: 2px 0 6px 0;")
        root.addWidget(info)

        splitter = QSplitter(Qt.Vertical)

        # Top pane: Search catalog titles
        top_widget = QWidget()
        top_layout = QVBoxLayout(top_widget)
        top_layout.setContentsMargins(0, 0, 0, 0)

        search_bar = QHBoxLayout()
        self.pause_search_input = QLineEdit()
        self.pause_search_input.setPlaceholderText("Buscar película o serie (título EN/ES, año o ID tt... / TMDB)...")
        self.pause_search_input.textChanged.connect(lambda _: self._pause_search_timer.start())
        search_bar.addWidget(self.pause_search_input, 1)

        self.pause_type_filter = QComboBox()
        self.pause_type_filter.addItems(["Todos", "Películas", "Series"])
        self.pause_type_filter.currentIndexChanged.connect(lambda _: self._render_catalog_search_results())
        search_bar.addWidget(self.pause_type_filter)

        btn_reload_cat = QPushButton("Recargar catálogo")
        btn_reload_cat.clicked.connect(self._reload_paused_tab)
        search_bar.addWidget(btn_reload_cat)
        top_layout.addLayout(search_bar)

        self.catalog_search_status = QLabel("")
        self.catalog_search_status.setStyleSheet("font-size: 12px; color: #777;")
        top_layout.addWidget(self.catalog_search_status)

        self.catalog_search_table = QTableWidget(0, 6)
        self.catalog_search_table.setHorizontalHeaderLabels(["Póster", "Título", "Año", "Tipo", "Filas", "Acción"])
        self.catalog_search_table.verticalHeader().setVisible(False)
        self.catalog_search_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.catalog_search_table.setSelectionMode(QTableWidget.NoSelection)
        hdr_s = self.catalog_search_table.horizontalHeader()
        hdr_s.setSectionResizeMode(0, QHeaderView.Fixed)
        self.catalog_search_table.setColumnWidth(0, 60)
        hdr_s.setSectionResizeMode(1, QHeaderView.Stretch)
        hdr_s.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hdr_s.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        hdr_s.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        hdr_s.setSectionResizeMode(5, QHeaderView.Fixed)
        self.catalog_search_table.setColumnWidth(5, 115)
        top_layout.addWidget(self.catalog_search_table, 1)

        # Bottom pane: Currently Paused (Stand-by) titles
        bot_widget = QWidget()
        bot_layout = QVBoxLayout(bot_widget)
        bot_layout.setContentsMargins(0, 6, 0, 0)

        bot_hdr = QHBoxLayout()
        self.paused_list_label = QLabel("En Stand-by — Solo Xtream (0 títulos)")
        self.paused_list_label.setStyleSheet("font-weight: bold; font-size: 13px;")
        bot_hdr.addWidget(self.paused_list_label)
        bot_hdr.addStretch(1)
        bot_layout.addLayout(bot_hdr)

        self.paused_table = QTableWidget(0, 6)
        self.paused_table.setHorizontalHeaderLabels(["Póster", "Título", "Año", "Tipo", "Pausado", "Acción"])
        self.paused_table.verticalHeader().setVisible(False)
        self.paused_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.paused_table.setSelectionMode(QTableWidget.NoSelection)
        hdr_p = self.paused_table.horizontalHeader()
        hdr_p.setSectionResizeMode(0, QHeaderView.Fixed)
        self.paused_table.setColumnWidth(0, 60)
        hdr_p.setSectionResizeMode(1, QHeaderView.Stretch)
        hdr_p.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hdr_p.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        hdr_p.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        hdr_p.setSectionResizeMode(5, QHeaderView.Fixed)
        self.paused_table.setColumnWidth(5, 115)
        bot_layout.addWidget(self.paused_table, 1)

        splitter.addWidget(top_widget)
        splitter.addWidget(bot_widget)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        root.addWidget(splitter, 1)
        return w

    def _make_poster_cell(self, poster_url: str) -> QWidget:
        lbl = QLabel()
        lbl.setFixedSize(46, 68)
        lbl.setAlignment(Qt.AlignCenter)
        lbl.setStyleSheet("background: #1E1E22; border-radius: 4px; color: #666; font-size: 10px;")
        if poster_url:
            cached = self.poster_loader.get_cached(poster_url)
            if cached is not None:
                lbl.setPixmap(cached)
            else:
                lbl.setText("...")
                self._poster_labels_by_url.setdefault(poster_url, []).append(lbl)
                self.poster_loader.request(poster_url)
        else:
            lbl.setText("N/A")
        wrap = QWidget()
        lay = QHBoxLayout(wrap)
        lay.setContentsMargins(6, 4, 6, 4)
        lay.setAlignment(Qt.AlignCenter)
        lay.addWidget(lbl)
        return wrap

    def _on_poster_loaded(self, url: str, raw: bytes):
        pm = self.poster_loader.store_pixmap(url, raw)
        if pm is None:
            return
        labels = self._poster_labels_by_url.pop(url, [])
        for lbl in labels:
            try:
                lbl.setText("")
                lbl.setPixmap(pm)
            except RuntimeError:
                pass

    def _reload_paused_tab(self):
        self._catalog_index = pt.index_catalog_titles()
        self._poster_labels_by_url.clear()
        self._render_paused_table()
        self._render_catalog_search_results()

    def _render_catalog_search_results(self):
        query = self.pause_search_input.text().strip().lower()
        type_idx = self.pause_type_filter.currentIndex()
        want_type = None if type_idx == 0 else ("movie" if type_idx == 1 else "series")
        paused_ids, paused_tids = pt.get_paused_keys()

        matches = []
        for entry in self._catalog_index:
            if pt.is_item_paused(entry, paused_ids, paused_tids):
                continue
            if want_type and entry.get("type") != want_type:
                continue
            if query:
                hay = " ".join(
                    [
                        str(entry.get("title") or ""),
                        str(entry.get("title_es") or ""),
                        str(entry.get("year") or ""),
                        str(entry.get("id") or ""),
                        str(entry.get("tmdb_id") or ""),
                    ]
                ).lower()
                if query not in hay:
                    continue
            matches.append(entry)

        shown = matches[:60]
        active_total = max(0, len(self._catalog_index) - len(paused_ids))
        self.catalog_search_status.setText(
            f"Mostrando {len(shown)} de {len(matches):,} coincidencias ({active_total:,} títulos activos en Xtream)"
        )
        self.catalog_search_table.setRowCount(len(shown))
        for r, entry in enumerate(shown):
            self.catalog_search_table.setRowHeight(r, 78)
            self.catalog_search_table.setCellWidget(r, 0, self._make_poster_cell(entry.get("poster") or ""))

            title_es = entry.get("title_es") or ""
            title_en = entry.get("title") or ""
            display = title_es if title_es else title_en
            if title_es and title_en and title_es.lower() != title_en.lower():
                display = f"{title_es}\n({title_en})  •  {entry['id']}"
            else:
                display = f"{display}\n{entry['id']}"
            self.catalog_search_table.setItem(r, 1, QTableWidgetItem(display))
            self.catalog_search_table.setItem(r, 2, QTableWidgetItem(str(entry.get("year") or "—")))
            kind_txt = "Serie" if entry.get("type") == "series" else "Película"
            self.catalog_search_table.setItem(r, 3, QTableWidgetItem(kind_txt))
            rows_list = entry.get("rows") or []
            rows_item = QTableWidgetItem(f"{len(rows_list)} fila" + ("s" if len(rows_list) != 1 else ""))
            rows_item.setToolTip(", ".join(rows_list))
            self.catalog_search_table.setItem(r, 4, rows_item)

            btn = QPushButton("Pausar")
            btn.setStyleSheet(
                "QPushButton { background: #B85D00; color: white; font-weight: bold; padding: 6px 12px; border-radius: 5px; }"
                "QPushButton:hover { background: #D46B08; }"
            )
            btn.clicked.connect(lambda _checked=False, e=entry: self._pause_catalog_title(e))
            btn_wrap = QWidget()
            bl = QHBoxLayout(btn_wrap)
            bl.setContentsMargins(8, 16, 8, 16)
            bl.addWidget(btn)
            self.catalog_search_table.setCellWidget(r, 5, btn_wrap)

    def _render_paused_table(self):
        entries = pt.load_paused_entries()
        self.paused_list_label.setText(
            f"En Stand-by — Solo Xtream ({len(entries)} título" + ("s" if len(entries) != 1 else "") + ")"
        )
        self.paused_table.setRowCount(len(entries))
        for r, entry in enumerate(entries):
            self.paused_table.setRowHeight(r, 78)
            self.paused_table.setCellWidget(r, 0, self._make_poster_cell(entry.get("poster") or ""))

            title_es = entry.get("title_es") or ""
            title_en = entry.get("title") or ""
            display = title_es if title_es else title_en
            if title_es and title_en and title_es.lower() != title_en.lower():
                display = f"{title_es}\n({title_en})  •  {entry['id']}"
            else:
                display = f"{display}\n{entry['id']}"
            self.paused_table.setItem(r, 1, QTableWidgetItem(display))
            self.paused_table.setItem(r, 2, QTableWidgetItem(str(entry.get("year") or "—")))
            kind_txt = "Serie" if entry.get("type") == "series" else "Película"
            self.paused_table.setItem(r, 3, QTableWidgetItem(kind_txt))
            paused_at = str(entry.get("paused_at") or "")[:10]
            rows_cnt = entry.get("rows_count")
            meta_txt = f"{paused_at}\n(Solo Xtream)" if not rows_cnt else f"{paused_at}\n({rows_cnt} filas • Xtream)"
            self.paused_table.setItem(r, 4, QTableWidgetItem(meta_txt))

            btn = QPushButton("Reanudar")
            btn.setStyleSheet(
                "QPushButton { background: #1E7E34; color: white; font-weight: bold; padding: 6px 12px; border-radius: 5px; }"
                "QPushButton:hover { background: #239B3E; }"
            )
            btn.clicked.connect(lambda _checked=False, iid=entry["id"], t=display.splitlines()[0]: self._resume_catalog_title(iid, t))
            btn_wrap = QWidget()
            bl = QHBoxLayout(btn_wrap)
            bl.setContentsMargins(8, 16, 8, 16)
            bl.addWidget(btn)
            self.paused_table.setCellWidget(r, 5, btn_wrap)

    def _pause_catalog_title(self, entry: dict):
        rows_cnt = pt.pause_title(entry)
        self._render_paused_table()
        self._render_catalog_search_results()
        self._refresh_stats()
        title = entry.get("title_es") or entry.get("title") or entry.get("id")
        self.log_box.append(
            f"[Stand-by Xtream] Pausado '{title}' ({entry.get('id')}) en index.json (presente en {rows_cnt} filas; Addons sin cambios)."
        )

    def _resume_catalog_title(self, item_id: str, title: str):
        pt.resume_title(item_id)
        self._render_paused_table()
        self._render_catalog_search_results()
        self._refresh_stats()
        self.log_box.append(f"[Stand-by Xtream] Reanudado '{title}' ({item_id}) en index.json.")

    def _refresh_stats(self):
        cur = self.conn.execute("SELECT COUNT(*) FROM tmdb_cache")
        cached_titles = cur.fetchone()[0]
        cur2 = self.conn.execute("SELECT COUNT(*) FROM row_titles")
        row_count = cur2.fetchone()[0]
        ratings_count = br.count_cached_ratings(self.conn)
        r2_count = br2.count_uploaded_images(self.conn)
        paused_count = len(pt.load_paused_entries())
        sports_ov_count = se.count_active_overrides()
        self.stats_label.setText(
            f"Caché SQLite: {cached_titles:,} títulos  |  {ratings_count:,} ratings RT/IMDb  |  "
            f"{row_count} filas  |  {r2_count:,} imágenes en R2  |  {paused_count} Stand-by  |  "
            f"{sports_ov_count} Deportes  |  Repo: {REPO_ROOT}"
        )

    def _start_scrape(self):
        targets = set()
        if self.cb_home.isChecked():
            targets.add("home")
        if self.cb_norm_cats.isChecked():
            targets.add("normal_categories")
        if self.cb_kids_home.isChecked():
            targets.add("kids_home")
        if self.cb_kids_cats.isChecked():
            targets.add("kids_categories")
        if self.cb_movies_series.isChecked():
            targets.add("movies_series")
        if not targets:
            QMessageBox.warning(self, "Nada seleccionado", "Selecciona al menos una sección para scrapear.")
            return

        self.btn_scrape.setEnabled(False)
        self.btn_r2_sync.setEnabled(False)
        self.log_box.clear()
        self.log_box.append(f"Iniciando scrapeo ({', '.join(sorted(targets))})...")
        self.worker = ScrapeWorker(
            tmdb_key=self.tmdb_input.text().strip(),
            mdblist_key=self.mdblist_input.text().strip(),
            targets=targets,
            pool_size=self.pool_spin.value(),
            sync_r2=self.cb_r2_sync.isChecked(),
        )
        self.worker.log.connect(self.log_box.append)
        self.worker.finished_ok.connect(self._on_scrape_done)
        self.worker.start()

    def _on_scrape_done(self, ok: bool, msg: str):
        self.btn_scrape.setEnabled(True)
        self.btn_r2_sync.setEnabled(True)
        self.log_box.append(f"\n{msg}")
        self._refresh_stats()
        self._load_titles_table()
        self._reload_paused_tab()
        if ok:
            QMessageBox.information(self, "Listo", msg)
        else:
            QMessageBox.critical(self, "Error", msg)

    def _start_r2_sync(self):
        self.btn_scrape.setEnabled(False)
        self.btn_r2_sync.setEnabled(False)
        self.log_box.clear()
        self.log_box.append("Verificando imágenes nuevas para Cloudflare R2...")
        self.r2_worker = R2SyncWorker()
        self.r2_worker.log.connect(self.log_box.append)
        self.r2_worker.finished_ok.connect(self._on_r2_sync_done)
        self.r2_worker.start()

    def _on_r2_sync_done(self, ok: bool, msg: str):
        self.btn_scrape.setEnabled(True)
        self.btn_r2_sync.setEnabled(True)
        self.log_box.append(f"\n{msg}")
        self._refresh_stats()
        if ok:
            QMessageBox.information(self, "R2", msg)
        else:
            QMessageBox.critical(self, "Error en R2", msg)

    def _load_titles_table(self):
        cur = self.conn.execute("SELECT row_id, title_en, title_es FROM row_titles ORDER BY row_id")
        rows = cur.fetchall()
        self.titles_table.setRowCount(len(rows))
        for i, (rid, ten, tes) in enumerate(rows):
            it_id = QTableWidgetItem(rid)
            it_id.setFlags(it_id.flags() & ~Qt.ItemIsEditable)
            it_en = QTableWidgetItem(ten)
            it_en.setFlags(it_en.flags() & ~Qt.ItemIsEditable)
            it_es = QTableWidgetItem(tes)
            self.titles_table.setItem(i, 0, it_id)
            self.titles_table.setItem(i, 1, it_en)
            self.titles_table.setItem(i, 2, it_es)
        self._filter_titles_table(self.search_input.text())

    def _filter_titles_table(self, query: str):
        q = query.strip().lower()
        for r in range(self.titles_table.rowCount()):
            if not q:
                self.titles_table.setRowHidden(r, False)
                continue
            vals = [self.titles_table.item(r, c).text().lower() for c in range(3)]
            self.titles_table.setRowHidden(r, not any(q in v for v in vals))

    def _save_titles(self):
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        title_map: dict[str, str] = {}
        updates = []
        for r in range(self.titles_table.rowCount()):
            rid = self.titles_table.item(r, 0).text()
            ten = self.titles_table.item(r, 1).text()
            tes = self.titles_table.item(r, 2).text().strip() or ten
            title_map[rid] = tes
            updates.append((rid, ten, tes, now))

        self.conn.executemany(
            "INSERT OR REPLACE INTO row_titles (row_id, title_en, title_es, updated_at) VALUES (?, ?, ?, ?)",
            updates,
        )
        self.conn.commit()

        # Apply updated Spanish titles to all layout JSON files in the repo
        touched = 0
        for json_path in list((REPO_ROOT / "normal").rglob("*.json")) + list((REPO_ROOT / "kids").rglob("*.json")):
            try:
                data = json.loads(json_path.read_text(encoding="utf-8"))
                changed = False
                if isinstance(data.get("rows"), list):
                    for row in data["rows"]:
                        rid = row.get("id")
                        if rid in title_map and row.get("title") != title_map[rid]:
                            row["title"] = title_map[rid]
                            changed = True
                pool_obj = data.get("pool")
                if isinstance(pool_obj, dict) and isinstance(pool_obj.get("rows"), list):
                    for row in pool_obj["rows"]:
                        rid = row.get("id")
                        if rid in title_map and row.get("title") != title_map[rid]:
                            row["title"] = title_map[rid]
                            changed = True
                if isinstance(data.get("categories"), list):
                    prefix = "kids_cat:" if "kids" in json_path.parts else "cat:"
                    for cat in data["categories"]:
                        cid = prefix + (cat.get("id") or "")
                        if cid in title_map and cat.get("title") != title_map[cid]:
                            cat["title"] = title_map[cid]
                            changed = True
                if changed:
                    json_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    touched += 1
            except Exception:
                pass

        self._refresh_stats()
        QMessageBox.information(self, "Guardado", f"Títulos guardados en SQLite y aplicados a {touched} archivos JSON.")

    def _git_push(self):
        try:
            pt.sync_exclusions_to_index()
            br.export_ratings_index(self.conn, log_fn=lambda msg: self.log_box.append(msg))
            bhh.build_all()
            bhl.build_hero_lists()
            subprocess.run(["git", "-C", str(REPO_ROOT), "add", "."], check=True)
            status = subprocess.run(
                ["git", "-C", str(REPO_ROOT), "status", "--porcelain"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            if not status:
                QMessageBox.information(self, "Sin cambios", "No hay cambios nuevos para subir a GitHub.")
                return
            msg = f"Update catalog v2 ({datetime.now().strftime('%Y-%m-%d %H:%M')})"
            subprocess.run(["git", "-C", str(REPO_ROOT), "commit", "-m", msg], check=True)
            gen_sha = subprocess.run(
                ["git", "-C", str(REPO_ROOT), "rev-parse", "--short=12", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            bhh.stamp_index_gen(gen_sha)
            subprocess.run(["git", "-C", str(REPO_ROOT), "add", "index.json"], check=True)
            subprocess.run(["git", "-C", str(REPO_ROOT), "commit", "-m", f"Stamp catalog gen {gen_sha}"], check=True)
            subprocess.run(["git", "-C", str(REPO_ROOT), "push", "origin", "main"], check=True)
            QMessageBox.information(self, "Publicado", f"Cambios subidos (gen {gen_sha}) a ivnmelendez/tivistream-catalog.")
        except Exception as e:
            QMessageBox.critical(self, "Error en Git", str(e))

    # --- Tab 2: Películas / Series / Filtros TMDB (normal/tabs_config.json) ---
    def _load_tabs_cfg(self) -> dict:
        if not TABS_CONFIG_PATH.exists():
            return {"movies": [], "series": [], "movies_us": [], "series_us": [], "tmdbFilters": {"movies": [], "series": []}}
        try:
            return json.loads(TABS_CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {"movies": [], "series": [], "movies_us": [], "series_us": [], "tmdbFilters": {"movies": [], "series": []}}

    def _save_tabs_cfg(self, data: dict) -> None:
        TABS_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        TABS_CONFIG_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def _build_tabs_config_tab(self) -> QWidget:
        w = QWidget()
        root = QVBoxLayout(w)

        info = QLabel(
            "Edita las filas de Películas, Series y cada plataforma de 'Filtros TMDB' con el mismo sistema de Fijas + Pool rotativo que Inicio. "
            "Marca las filas principales como 📌 Fija (siempre arriba) y agrega un banco de listas como 🎲 Pool (TMDB, MDBList, Trakt o GitHub Raw) "
            "para que la app elija y rote automáticamente cada N horas. Todo se guarda en normal/tabs_config.json."
        )
        info.setWordWrap(True)
        info.setStyleSheet("color: #888; padding: 2px 0 6px 0;")
        root.addWidget(info)

        splitter = QSplitter(Qt.Horizontal)

        # Left pane: Tabs + TMDB Filter platforms
        left_pane = QWidget()
        left_lay = QVBoxLayout(left_pane)
        left_lay.setContentsMargins(0, 0, 6, 0)

        lbl_sec = QLabel("Pestañas y Plataformas")
        lbl_sec.setStyleSheet("font-weight: bold; font-size: 13px;")
        left_lay.addWidget(lbl_sec)

        self.tabs_cfg_list = QListWidget()
        self.tabs_cfg_list.setMinimumWidth(240)
        self.tabs_cfg_list.setMaximumWidth(295)
        self.tabs_cfg_list.currentItemChanged.connect(self._on_tabs_cfg_section_selected)
        left_lay.addWidget(self.tabs_cfg_list, 1)

        plat_btns = QHBoxLayout()
        btn_add_plat = QPushButton("+ Plataforma")
        btn_add_plat.clicked.connect(self._add_tmdb_filter_platform)
        plat_btns.addWidget(btn_add_plat)

        self.btn_rename_plat = QPushButton("Renombrar")
        self.btn_rename_plat.clicked.connect(self._rename_tmdb_filter_platform)
        plat_btns.addWidget(self.btn_rename_plat)

        self.btn_delete_plat = QPushButton("Borrar")
        self.btn_delete_plat.clicked.connect(self._delete_tmdb_filter_platform)
        plat_btns.addWidget(self.btn_delete_plat)
        left_lay.addLayout(plat_btns)

        # Right pane: Actions + Pool settings + Rows table
        right_pane = QWidget()
        right_lay = QVBoxLayout(right_pane)
        right_lay.setContentsMargins(6, 0, 0, 0)

        bar = QHBoxLayout()
        btn_add_row = QPushButton("+ Agregar fila")
        btn_add_row.setStyleSheet(
            "QPushButton { background: #1D63D6; color: white; font-weight: bold; padding: 6px 14px; border-radius: 5px; }"
            "QPushButton:hover { background: #2673F0; }"
        )
        btn_add_row.clicked.connect(self._add_tabs_cfg_row)
        bar.addWidget(btn_add_row)

        btn_raw_json = QPushButton("Editar JSON")
        btn_raw_json.clicked.connect(self._edit_tabs_cfg_raw_json)
        bar.addWidget(btn_raw_json)

        bar.addStretch(1)

        self.btn_build_tabs = QPushButton("Generar filas ahora (sin R2)")
        self.btn_build_tabs.setToolTip("Genera los JSON de Películas, Series y Filtros TMDB sin subir imágenes a R2")
        self.btn_build_tabs.setStyleSheet(
            "QPushButton { background: #1E7E34; color: white; font-weight: bold; padding: 6px 14px; border-radius: 5px; }"
            "QPushButton:hover { background: #239B3E; }"
        )
        self.btn_build_tabs.clicked.connect(self._run_tabs_build)
        bar.addWidget(self.btn_build_tabs)

        btn_pub = QPushButton("Publicar a GitHub")
        btn_pub.setStyleSheet("font-weight: bold; padding: 6px 12px;")
        btn_pub.clicked.connect(self._git_push)
        bar.addWidget(btn_pub)
        right_lay.addLayout(bar)

        # Pool settings bar
        pool_bar = QHBoxLayout()
        pool_bar.addWidget(QLabel("🎲 Pool rotativo de esta sección:  Mostrar"))
        self.tabs_pool_slots_spin = QSpinBox()
        self.tabs_pool_slots_spin.setRange(1, 50)
        self.tabs_pool_slots_spin.setValue(6)
        self.tabs_pool_slots_spin.valueChanged.connect(self._on_tabs_pool_settings_changed)
        pool_bar.addWidget(self.tabs_pool_slots_spin)
        pool_bar.addWidget(QLabel("filas del banco cada"))
        self.tabs_pool_hours_spin = QSpinBox()
        self.tabs_pool_hours_spin.setRange(1, 168)
        self.tabs_pool_hours_spin.setSuffix(" h")
        self.tabs_pool_hours_spin.setValue(24)
        self.tabs_pool_hours_spin.valueChanged.connect(self._on_tabs_pool_settings_changed)
        pool_bar.addWidget(self.tabs_pool_hours_spin)
        pool_bar.addStretch(1)
        right_lay.addLayout(pool_bar)

        self.tabs_cfg_status = QLabel("")
        self.tabs_cfg_status.setStyleSheet("font-size: 12px; color: #777;")
        right_lay.addWidget(self.tabs_cfg_status)

        self.tabs_cfg_table = QTableWidget(0, 6)
        self.tabs_cfg_table.setHorizontalHeaderLabels(
            ["Título (ES / EN)", "Modo", "Fuente", "Parámetros / URL", "Límite", "Acciones"]
        )
        self.tabs_cfg_table.verticalHeader().setVisible(False)
        self.tabs_cfg_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.tabs_cfg_table.setSelectionMode(QTableWidget.NoSelection)
        hdr = self.tabs_cfg_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.Fixed)
        self.tabs_cfg_table.setColumnWidth(1, 96)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.Stretch)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(5, QHeaderView.Fixed)
        self.tabs_cfg_table.setColumnWidth(5, 200)
        right_lay.addWidget(self.tabs_cfg_table, 1)

        splitter.addWidget(left_pane)
        splitter.addWidget(right_pane)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 4)
        root.addWidget(splitter, 1)
        return w

    def _selected_tabs_cfg_key(self) -> tuple[str, str, str | None] | None:
        item = self.tabs_cfg_list.currentItem()
        if item is None:
            return None
        val = item.data(Qt.UserRole)
        return val if isinstance(val, tuple) else None

    def _get_section_meta(self, data: dict, key: tuple[str, str, str | None]) -> tuple[list[dict], int, int]:
        scope, kind, slug = key
        if scope == "tab":
            return bms._unpack_section_cfg(data.get(kind))
        hubs = (data.get("tmdbFilters") or {}).get(kind) or []
        for hub in hubs:
            if str(hub.get("slug") or "") == slug:
                return bms._unpack_section_cfg(hub)
        return [], 6, 24

    def _set_section_meta(
        self,
        data: dict,
        key: tuple[str, str, str | None],
        rows: list[dict],
        pool_slots: int | None = None,
        pool_hours: int | None = None,
    ) -> None:
        scope, kind, slug = key
        if scope == "tab":
            _, cur_slots, cur_hours = bms._unpack_section_cfg(data.get(kind))
            slots = cur_slots if pool_slots is None else pool_slots
            hours = cur_hours if pool_hours is None else pool_hours
            has_pool = any(str(r.get("placement") or "fixed").lower() == "pool" for r in rows)
            if has_pool or isinstance(data.get(kind), dict):
                data[kind] = {"poolSlots": slots, "poolPeriodHours": hours, "rows": rows}
            else:
                data[kind] = rows
            return
        hubs = data.setdefault("tmdbFilters", {}).setdefault(kind, [])
        for hub in hubs:
            if str(hub.get("slug") or "") == slug:
                hub["rows"] = rows
                if pool_slots is not None:
                    hub["poolSlots"] = pool_slots
                elif "poolSlots" not in hub:
                    hub["poolSlots"] = 6
                if pool_hours is not None:
                    hub["poolPeriodHours"] = pool_hours
                elif "poolPeriodHours" not in hub:
                    hub["poolPeriodHours"] = 24
                return

    def _on_tabs_pool_settings_changed(self):
        key = self._selected_tabs_cfg_key()
        if not key:
            return
        data = self._load_tabs_cfg()
        rows, _, _ = self._get_section_meta(data, key)
        self._set_section_meta(
            data,
            key,
            rows,
            pool_slots=self.tabs_pool_slots_spin.value(),
            pool_hours=self.tabs_pool_hours_spin.value(),
        )
        self._save_tabs_cfg(data)
        self._update_tabs_cfg_status_text(key, rows, self.tabs_pool_slots_spin.value(), self.tabs_pool_hours_spin.value())

    def _update_tabs_cfg_status_text(self, key: tuple[str, str, str | None], rows: list[dict], pool_slots: int, pool_hours: int):
        scope, kind, slug = key
        fixed_cnt = sum(1 for r in rows if str(r.get("placement") or "fixed").lower() != "pool")
        pool_cnt = len(rows) - fixed_cnt
        scope_txt = f"Pestaña '{kind}'" if scope == "tab" else f"Filtro TMDB ({'Películas' if kind == 'movies' else 'Series'}) → {slug}"
        if pool_cnt > 0:
            shown_pool = min(pool_slots, pool_cnt)
            detail = f"{fixed_cnt} fija(s) + {pool_cnt} en banco Pool (muestra {shown_pool} c/{pool_hours}h)"
        else:
            detail = f"{fixed_cnt} fija(s)  •  0 en Pool (cambia filas a 🎲 Pool para activar rotación)"
        self.tabs_cfg_status.setText(f"{scope_txt}  •  {detail}")

    def _refresh_tabs_cfg_sidebar(self, keep_key: tuple[str, str, str | None] | None = None):
        data = self._load_tabs_cfg()
        target = keep_key if keep_key is not None else self._selected_tabs_cfg_key()
        self.tabs_cfg_list.blockSignals(True)
        self.tabs_cfg_list.clear()

        def _cnt(cfg) -> int:
            r, _, _ = bms._unpack_section_cfg(cfg)
            return len(r)

        entries: list[tuple[str, tuple[str, str, str | None]]] = [
            (f"🎬 Pestaña Películas (MX)  ({_cnt(data.get('movies'))})", ("tab", "movies", None)),
            (f"📺 Pestaña Series (MX)  ({_cnt(data.get('series'))})", ("tab", "series", None)),
            (f"🇺🇸 Películas (US)  ({_cnt(data.get('movies_us'))})", ("tab", "movies_us", None)),
            (f"🇺🇸 Series (US)  ({_cnt(data.get('series_us'))})", ("tab", "series_us", None)),
        ]
        tf = data.get("tmdbFilters") or {}
        for hub in tf.get("movies") or []:
            slug = str(hub.get("slug") or "")
            title = str(hub.get("title") or slug)
            entries.append((f"🎬 Filtro: {title}  ({len(hub.get('rows') or [])})", ("filter", "movies", slug)))
        for hub in tf.get("series") or []:
            slug = str(hub.get("slug") or "")
            title = str(hub.get("title") or slug)
            entries.append((f"📺 Filtro: {title}  ({len(hub.get('rows') or [])})", ("filter", "series", slug)))

        sel_idx = 0
        for idx, (label, key) in enumerate(entries):
            it = QListWidgetItem(label)
            it.setData(Qt.UserRole, key)
            self.tabs_cfg_list.addItem(it)
            if target == key:
                sel_idx = idx

        if entries:
            self.tabs_cfg_list.setCurrentRow(sel_idx)
        self.tabs_cfg_list.blockSignals(False)
        self._render_tabs_cfg_table()

    def _on_tabs_cfg_section_selected(self, _cur, _prev):
        self._render_tabs_cfg_table()

    def _render_tabs_cfg_table(self):
        key = self._selected_tabs_cfg_key()
        is_filter = bool(key and key[0] == "filter")
        self.btn_rename_plat.setEnabled(is_filter)
        self.btn_delete_plat.setEnabled(is_filter)
        if not key:
            self.tabs_cfg_table.setRowCount(0)
            return

        data = self._load_tabs_cfg()
        rows, pool_slots, pool_hours = self._get_section_meta(data, key)

        self.tabs_pool_slots_spin.blockSignals(True)
        self.tabs_pool_hours_spin.blockSignals(True)
        self.tabs_pool_slots_spin.setValue(max(1, pool_slots))
        self.tabs_pool_hours_spin.setValue(max(1, pool_hours))
        self.tabs_pool_slots_spin.blockSignals(False)
        self.tabs_pool_hours_spin.blockSignals(False)
        self._update_tabs_cfg_status_text(key, rows, pool_slots, pool_hours)

        src_labels = {
            "tmdb": "TMDB",
            "mdblist": "MDBList",
            "trakt": "Trakt",
            "githubraw": "GitHub Raw",
            "existingrow": "Fila existente",
        }
        self.tabs_cfg_table.setRowCount(len(rows))
        for idx, r in enumerate(rows):
            self.tabs_cfg_table.setRowHeight(idx, 56)
            t_es = str(r.get("title") or "")
            t_en = str(r.get("titleEn") or "")
            rid = str(r.get("id") or "")
            title_cell = f"{t_es}\n{t_en}  •  {rid}" if t_en and t_en != t_es else f"{t_es}\n{rid}"
            self.tabs_cfg_table.setItem(idx, 0, QTableWidgetItem(title_cell))

            is_pool = str(r.get("placement") or "fixed").lower() == "pool"
            btn_mode = QPushButton("🎲 Pool" if is_pool else "📌 Fija")
            btn_mode.setToolTip("Clic para alternar entre Fila Fija (siempre arriba) y Pool (banco rotativo)")
            if is_pool:
                btn_mode.setStyleSheet("QPushButton { background: #2D5A27; color: white; font-weight: bold; border-radius: 4px; padding: 4px 6px; }")
            else:
                btn_mode.setStyleSheet("QPushButton { background: #3A3D45; color: white; font-weight: bold; border-radius: 4px; padding: 4px 6px; }")
            btn_mode.clicked.connect(lambda _c=False, i=idx: self._toggle_tabs_cfg_row_placement(i))
            mode_wrap = QWidget()
            ml = QHBoxLayout(mode_wrap)
            ml.setContentsMargins(6, 10, 6, 10)
            ml.addWidget(btn_mode)
            self.tabs_cfg_table.setCellWidget(idx, 1, mode_wrap)

            src_raw = str(r.get("source") or "tmdb").lower()
            src_lbl = src_labels.get(src_raw, src_raw)
            if r.get("style") == "top10":
                src_lbl += " (Top 10)"
            self.tabs_cfg_table.setItem(idx, 2, QTableWidgetItem(src_lbl))

            if src_raw in ("mdblist", "trakt", "githubraw"):
                param_txt = str(r.get("url") or "(sin URL)")
            elif src_raw == "existingrow":
                param_txt = f"Reutiliza rows/{bms._slugify(rid)}.json"
            elif r.get("endpoint"):
                param_txt = f"endpoint: {r.get('endpoint')}"
            else:
                parts = []
                if r.get("providerIds"):
                    parts.append(f"provider={r['providerIds']} ({r.get('watchRegion', 'MX')})")
                if r.get("genres"):
                    parts.append(f"genres={r['genres']}")
                if r.get("sortBy"):
                    parts.append(str(r["sortBy"]))
                if r.get("recentDays"):
                    parts.append(f"{r['recentDays']}d")
                if r.get("minVotes"):
                    parts.append(f"votos≥{r['minVotes']}")
                param_txt = "  •  ".join(parts) or "TMDB Discover"
            self.tabs_cfg_table.setItem(idx, 3, QTableWidgetItem(param_txt))
            self.tabs_cfg_table.setItem(idx, 4, QTableWidgetItem(str(r.get("limit") or 40)))

            act_wrap = QWidget()
            al = QHBoxLayout(act_wrap)
            al.setContentsMargins(4, 10, 4, 10)
            al.setSpacing(4)

            btn_up = QPushButton("▲")
            btn_up.setFixedWidth(28)
            btn_up.setEnabled(idx > 0)
            btn_up.clicked.connect(lambda _c=False, i=idx: self._move_tabs_cfg_row(i, -1))
            al.addWidget(btn_up)

            btn_dn = QPushButton("▼")
            btn_dn.setFixedWidth(28)
            btn_dn.setEnabled(idx < len(rows) - 1)
            btn_dn.clicked.connect(lambda _c=False, i=idx: self._move_tabs_cfg_row(i, 1))
            al.addWidget(btn_dn)

            btn_edit = QPushButton("Editar")
            btn_edit.setFixedWidth(56)
            btn_edit.clicked.connect(lambda _c=False, i=idx: self._edit_tabs_cfg_row(i))
            al.addWidget(btn_edit)

            btn_del = QPushButton("Borrar")
            btn_del.setFixedWidth(56)
            btn_del.setStyleSheet("QPushButton { background: #9E2A2B; color: white; border-radius: 4px; padding: 4px 6px; }")
            btn_del.clicked.connect(lambda _c=False, i=idx: self._delete_tabs_cfg_row(i))
            al.addWidget(btn_del)

            self.tabs_cfg_table.setCellWidget(idx, 5, act_wrap)

    def _toggle_tabs_cfg_row_placement(self, row_idx: int):
        key = self._selected_tabs_cfg_key()
        if not key:
            return
        data = self._load_tabs_cfg()
        rows, _, _ = self._get_section_meta(data, key)
        if not (0 <= row_idx < len(rows)):
            return
        cur = str(rows[row_idx].get("placement") or "fixed").lower()
        new_p = "fixed" if cur == "pool" else "pool"
        rows[row_idx]["placement"] = new_p
        if new_p == "pool" and not rows[row_idx].get("itemRotation"):
            rows[row_idx]["itemRotation"] = "daily"
        self._set_section_meta(data, key, rows)
        self._save_tabs_cfg(data)
        self._render_tabs_cfg_table()

    def _add_tabs_cfg_row(self):
        key = self._selected_tabs_cfg_key()
        if not key:
            return
        data = self._load_tabs_cfg()
        rows, _, _ = self._get_section_meta(data, key)
        scope, kind, _slug = key
        default_media = "tv" if "series" in kind else "movie"
        default_region = "US" if kind.endswith("_us") else "MX"
        default_prov = ""
        for existing in rows:
            if existing.get("providerIds"):
                default_prov = str(existing["providerIds"])
                default_region = str(existing.get("watchRegion") or default_region)
                break
        fixed_cnt = sum(1 for r in rows if str(r.get("placement") or "fixed").lower() != "pool")
        default_place = "pool" if (scope == "filter" and fixed_cnt >= 2) else "fixed"
        dlg = TabsConfigRowDialog(
            self,
            default_media_type=default_media,
            default_provider_ids=default_prov,
            default_region=default_region,
            default_placement=default_place,
        )
        if dlg.exec() != QDialog.Accepted:
            return
        rows.append(dlg.build_row_dict())
        self._set_section_meta(data, key, rows)
        self._save_tabs_cfg(data)
        self._refresh_tabs_cfg_sidebar(keep_key=key)

    def _edit_tabs_cfg_row(self, row_idx: int):
        key = self._selected_tabs_cfg_key()
        if not key:
            return
        data = self._load_tabs_cfg()
        rows, _, _ = self._get_section_meta(data, key)
        if not (0 <= row_idx < len(rows)):
            return
        dlg = TabsConfigRowDialog(self, row=rows[row_idx])
        if dlg.exec() != QDialog.Accepted:
            return
        rows[row_idx] = dlg.build_row_dict()
        self._set_section_meta(data, key, rows)
        self._save_tabs_cfg(data)
        self._refresh_tabs_cfg_sidebar(keep_key=key)

    def _move_tabs_cfg_row(self, row_idx: int, delta: int):
        key = self._selected_tabs_cfg_key()
        if not key:
            return
        data = self._load_tabs_cfg()
        rows, _, _ = self._get_section_meta(data, key)
        new_idx = row_idx + delta
        if not (0 <= row_idx < len(rows) and 0 <= new_idx < len(rows)):
            return
        rows[row_idx], rows[new_idx] = rows[new_idx], rows[row_idx]
        self._set_section_meta(data, key, rows)
        self._save_tabs_cfg(data)
        self._refresh_tabs_cfg_sidebar(keep_key=key)

    def _delete_tabs_cfg_row(self, row_idx: int):
        key = self._selected_tabs_cfg_key()
        if not key:
            return
        data = self._load_tabs_cfg()
        rows, _, _ = self._get_section_meta(data, key)
        if not (0 <= row_idx < len(rows)):
            return
        title = rows[row_idx].get("title") or rows[row_idx].get("id")
        if QMessageBox.question(self, "Borrar fila", f"¿Eliminar la fila '{title}'?") != QMessageBox.Yes:
            return
        rows.pop(row_idx)
        self._set_section_meta(data, key, rows)
        self._save_tabs_cfg(data)
        self._refresh_tabs_cfg_sidebar(keep_key=key)

    def _add_tmdb_filter_platform(self):
        kind_lbl, ok = QInputDialog.getItem(self, "Nueva plataforma", "¿Para qué pestaña es este filtro?", ["🎬 Películas", "📺 Series"], 0, False)
        if not ok:
            return
        kind = "series" if "Series" in kind_lbl else "movies"
        title, ok2 = QInputDialog.getText(self, "Nombre de plataforma", "Ej. Crunchyroll, Hulu, MUBI, Starz:")
        if not ok2 or not title.strip():
            return
        clean_title = title.strip()
        slug = bms._slugify(clean_title)
        data = self._load_tabs_cfg()
        hubs = data.setdefault("tmdbFilters", {}).setdefault(kind, [])
        if any(str(h.get("slug") or "") == slug for h in hubs):
            QMessageBox.warning(self, "Duplicada", f"Ya existe una plataforma con slug '{slug}'.")
            return
        hubs.append({
            "id": f"tmdb-{kind}-{slug}",
            "slug": slug,
            "title": clean_title,
            "titleEn": clean_title,
            "poolSlots": 6,
            "poolPeriodHours": 24,
            "rows": [],
        })
        self._save_tabs_cfg(data)
        self._refresh_tabs_cfg_sidebar(keep_key=("filter", kind, slug))

    def _rename_tmdb_filter_platform(self):
        key = self._selected_tabs_cfg_key()
        if not key or key[0] != "filter":
            return
        _scope, kind, slug = key
        data = self._load_tabs_cfg()
        hubs = (data.get("tmdbFilters") or {}).get(kind) or []
        hub = next((h for h in hubs if str(h.get("slug") or "") == slug), None)
        if not hub:
            return
        new_title, ok = QInputDialog.getText(self, "Renombrar plataforma", "Nuevo nombre:", text=str(hub.get("title") or ""))
        if not ok or not new_title.strip():
            return
        hub["title"] = new_title.strip()
        hub["titleEn"] = new_title.strip()
        self._save_tabs_cfg(data)
        self._refresh_tabs_cfg_sidebar(keep_key=key)

    def _delete_tmdb_filter_platform(self):
        key = self._selected_tabs_cfg_key()
        if not key or key[0] != "filter":
            return
        _scope, kind, slug = key
        data = self._load_tabs_cfg()
        hubs = (data.get("tmdbFilters") or {}).get(kind) or []
        hub = next((h for h in hubs if str(h.get("slug") or "") == slug), None)
        if not hub:
            return
        if QMessageBox.question(self, "Borrar plataforma", f"¿Eliminar la plataforma '{hub.get('title')}' y sus filas?") != QMessageBox.Yes:
            return
        data["tmdbFilters"][kind] = [h for h in hubs if str(h.get("slug") or "") != slug]
        self._save_tabs_cfg(data)
        self._refresh_tabs_cfg_sidebar(keep_key=("tab", kind, None))

    def _edit_tabs_cfg_raw_json(self):
        raw = TABS_CONFIG_PATH.read_text(encoding="utf-8") if TABS_CONFIG_PATH.exists() else "{}"
        dlg = RawJsonEditorDialog(self, initial_text=raw)
        if dlg.exec() == QDialog.Accepted and dlg.parsed_data is not None:
            self._save_tabs_cfg(dlg.parsed_data)
            self._refresh_tabs_cfg_sidebar()

    def _run_tabs_build(self):
        if self.tabs_build_worker is not None and self.tabs_build_worker.isRunning():
            return
        self.btn_build_tabs.setEnabled(False)
        self.btn_build_tabs.setText("Generando...")
        self.tabs_cfg_status.setText("Generando Películas, Series y Filtros TMDB (sin subir a R2)... revisa el log en Tab 1.")
        self.log_box.append("==> [Filtros TMDB] Ejecutando build_movies_and_series.py desde normal/tabs_config.json...")
        self.tabs_build_worker = TabsBuildWorker(
            tmdb_key=self.tmdb_input.text().strip(),
            mdblist_key=self.mdblist_input.text().strip(),
        )
        self.tabs_build_worker.log.connect(self.log_box.append)
        self.tabs_build_worker.finished_ok.connect(self._on_tabs_build_done)
        self.tabs_build_worker.start()

    def _on_tabs_build_done(self, ok: bool, msg: str):
        self.btn_build_tabs.setEnabled(True)
        self.btn_build_tabs.setText("Generar filas ahora (sin R2)")
        self.log_box.append(f"\n{msg}")
        self._refresh_stats()
        self._load_titles_table()
        self._render_tabs_cfg_table()
        if ok:
            QMessageBox.information(self, "Listo", msg)
        else:
            QMessageBox.critical(self, "Error", msg)

def main():
    app = QApplication(sys.argv)
    win = CatalogManagerWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
