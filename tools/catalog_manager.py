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

from PySide6.QtCore import QObject, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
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
POSTER_THUMB_CACHE = REPO_ROOT / ".cache" / "poster_thumbs"
sys.path.insert(0, str(TOOLS_DIR))
import seed_catalog as sc
import build_movies_and_series as bms
import build_home_head as bhh
import build_r2_images as br2
import backfill_ratings as br
import paused_titles as pt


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
                    self.log.emit("==> Actualizando Películas (pool) y Series de Plataformas (MX, últimos 365 días)...")
                    os.environ["TMDB_API_KEY"] = self.tmdb_key
                    bms.main()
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


class CatalogManagerWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("TiviStream Catalog v2 Manager")
        self.resize(1060, 740)
        self.conn = sc.init_db()
        br2.init_r2_db(self.conn)
        br.init_ratings_table(self.conn)
        self.worker: ScrapeWorker | None = None
        self.r2_worker: R2SyncWorker | None = None
        self.poster_loader = PosterThumbLoader(self)
        self.poster_loader.loaded.connect(self._on_poster_loaded)
        self._poster_labels_by_url: dict[str, list[QLabel]] = {}
        self._catalog_index: list[dict] = []
        self._pause_search_timer = QTimer(self)
        self._pause_search_timer.setSingleShot(True)
        self._pause_search_timer.setInterval(150)
        self._pause_search_timer.timeout.connect(self._render_catalog_search_results)

        tabs = QTabWidget()
        tabs.addTab(self._build_scrape_tab(), "Scrapear y Publicar")
        tabs.addTab(self._build_titles_tab(), "Títulos en Español")
        tabs.addTab(self._build_paused_tab(), "Pausados (Solo Xtream)")
        self.setCentralWidget(tabs)

        self._refresh_stats()
        self._load_titles_table()
        self._reload_paused_tab()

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
        self.cb_kids_home.setChecked(True)
        self.cb_kids_cats = QCheckBox("Kids: Categorías (17 géneros)")
        self.cb_kids_cats.setChecked(True)
        self.cb_movies_series = QCheckBox("Películas + Series Plataformas (MX)")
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
        self.stats_label.setText(
            f"Caché SQLite: {cached_titles:,} títulos  |  {ratings_count:,} ratings RT/IMDb  |  "
            f"{row_count} filas  |  {r2_count:,} imágenes en R2  |  {paused_count} en Stand-by  |  Repo: {REPO_ROOT}"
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
            bhh.build_all()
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


def main():
    app = QApplication(sys.argv)
    win = CatalogManagerWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
