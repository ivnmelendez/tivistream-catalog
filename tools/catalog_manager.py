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
POSTER_THUMB_CACHE = REPO_ROOT / ".cache" / "poster_thumbs"
SPORTS_THUMB_CACHE = REPO_ROOT / ".cache" / "sports_thumbs"
sys.path.insert(0, str(TOOLS_DIR))
import seed_catalog as sc
import build_movies_and_series as bms
import build_home_head as bhh
import build_r2_images as br2
import backfill_ratings as br
import paused_titles as pt
import sports_events as se
import channels_artwork as ca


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


class SportsEventEditorDialog(QDialog):
    """Dialog to create/edit a manual sports event OR override an existing Worker event."""

    def __init__(self, parent=None, *, is_custom: bool, event: dict | None = None, override: dict | None = None, is_pinned: bool = False):
        super().__init__(parent)
        self.is_custom = is_custom
        self.event = event or {}
        self.override = override or {}
        self.reset_requested = False

        self.setWindowTitle("Nuevo / Editar evento manual" if is_custom else "Editar override de evento")
        self.resize(540, 390 if is_custom else 310)

        layout = QVBoxLayout(self)
        form = QFormLayout()

        if is_custom:
            self.home_input = QLineEdit(str(self.event.get("home") or ""))
            self.home_input.setPlaceholderText("Ej. CD Guadalajara (opcional para UFC/F1)")
            self.away_input = QLineEdit(str(self.event.get("away") or ""))
            self.away_input.setPlaceholderText("Ej. Cruz Azul")
            self.title_input = QLineEdit(str(self.event.get("event") or ""))
            self.title_input.setPlaceholderText("Se llena solo como 'Local vs Visitante' si lo dejas vacío")
            form.addRow("Equipo Local:", self.home_input)
            form.addRow("Equipo Visitante:", self.away_input)
            form.addRow("Título del evento:", self.title_input)

            self.sport_combo = QComboBox()
            cur_sport = str(self.event.get("sport") or "Soccer")
            selected_idx = 0
            for i, (code, label) in enumerate(se.SPORT_CHOICES):
                self.sport_combo.addItem(label, code)
                if code.lower() == cur_sport.lower():
                    selected_idx = i
            self.sport_combo.setCurrentIndex(selected_idx)
            form.addRow("Deporte:", self.sport_combo)

            self.league_input = QLineEdit(str(self.event.get("league") or ""))
            self.league_input.setPlaceholderText("Ej. Mexican Liga MX, UFC, Champions League")
            form.addRow("Liga / Torneo:", self.league_input)

            self.dt_edit = QDateTimeEdit()
            self.dt_edit.setCalendarPopup(True)
            self.dt_edit.setDisplayFormat("dd/MM/yyyy hh:mm AP")
            existing_dt = se.parse_event_local_dt(self.event) if self.event else None
            if existing_dt is not None:
                self.dt_edit.setDateTime(QDateTime.fromSecsSinceEpoch(int(existing_dt.timestamp())))
            else:
                self.dt_edit.setDateTime(QDateTime.currentDateTime())
            form.addRow("Fecha y hora (local):", self.dt_edit)

            self.duration_spin = QSpinBox()
            self.duration_spin.setRange(60, 480)
            self.duration_spin.setSuffix(" min")
            default_dur = int(self.event.get("durationMinutes") or se.DEFAULT_DURATION_BY_SPORT.get(cur_sport, 180))
            self.duration_spin.setValue(default_dur)
            self.sport_combo.currentIndexChanged.connect(self._on_sport_changed)
            form.addRow("Duración EN VIVO:", self.duration_spin)
        else:
            ev_name = str(self.event.get("event") or "")
            ev_id = str(self.event.get("id") or "")
            ev_time = se.format_local_time_label(self.event)
            lbl_info = QLabel(f"<b>{ev_name}</b><br><span style='color:#888;'>ID: {ev_id}  •  {ev_time}</span>")
            lbl_info.setWordWrap(True)
            layout.addWidget(lbl_info)

            self.title_input = QLineEdit(str(self.override.get("event") or ""))
            self.title_input.setPlaceholderText(ev_name + " (dejar vacío = original)")
            form.addRow("Título custom:", self.title_input)

            self.league_input = QLineEdit(str(self.override.get("league") or ""))
            self.league_input.setPlaceholderText(str(self.event.get("league") or "") + " (dejar vacío = original)")
            form.addRow("Liga custom:", self.league_input)

            self.duration_spin = QSpinBox()
            self.duration_spin.setRange(0, 480)
            self.duration_spin.setSpecialValueText("Automático (según deporte)")
            self.duration_spin.setSuffix(" min")
            self.duration_spin.setValue(int(self.override.get("durationMinutes") or 0))
            form.addRow("Duración EN VIVO:", self.duration_spin)

        # Banner URL + R2 upload button
        banner_row = QHBoxLayout()
        init_thumb = str(self.event.get("thumb") or "") if is_custom else str(self.override.get("thumb") or "")
        self.banner_input = QLineEdit(init_thumb)
        self.banner_input.setPlaceholderText("https://... (opcional o sube imagen local a R2)")
        banner_row.addWidget(self.banner_input, 1)
        self.btn_upload_r2 = QPushButton("Subir a R2...")
        self.btn_upload_r2.clicked.connect(self._upload_banner)
        banner_row.addWidget(self.btn_upload_r2)
        form.addRow("Banner 16:9:", banner_row)

        self.cb_pinned = QCheckBox("⭐ Fijar en el Hero (arriba de todo)")
        self.cb_pinned.setChecked(bool(is_pinned or self.event.get("pinned")))
        form.addRow("", self.cb_pinned)

        self.cb_force_live = QCheckBox("● Forzar estado EN VIVO (ignora horario de inicio)")
        init_live = bool(self.event.get("isLive")) if is_custom else bool(self.override.get("forceLive"))
        self.cb_force_live.setChecked(init_live)
        form.addRow("", self.cb_force_live)

        layout.addLayout(form)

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
            slug_hint = self.title_input.text().strip() or str(self.event.get("event") or "event")
            public_url = se.upload_sports_banner_to_r2(path, slug_hint=slug_hint)
            self.banner_input.setText(public_url)
            QMessageBox.information(self, "R2", f"Banner convertido a WebP y subido a R2:\n{public_url}")
        except Exception as e:
            QMessageBox.critical(self, "Error subiendo a R2", str(e))
        finally:
            self.btn_upload_r2.setEnabled(True)
            self.btn_upload_r2.setText("Subir a R2...")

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


class ChannelArtworkDialog(QDialog):
    """Dialog to create or edit a Live TV channel banner (500x281 WebP on R2)."""

    def __init__(
        self,
        parent=None,
        *,
        channel: dict | None = None,
        default_category: str | None = None,
        default_name: str | None = None,
    ):
        super().__init__(parent)
        self.channel = channel or {}
        self.setWindowTitle("Editar canal" if channel else "Agregar canal")
        self.resize(520, 320)

        layout = QVBoxLayout(self)

        # Live 16:9 banner preview
        self.preview_label = QLabel("Sin banner aún (500x281)")
        self.preview_label.setFixedSize(200, 112)
        self.preview_label.setAlignment(Qt.AlignCenter)
        self.preview_label.setStyleSheet("background: #1A1A1E; border: 1px solid #333; border-radius: 6px; color: #777;")
        prev_row = QHBoxLayout()
        prev_row.addStretch(1)
        prev_row.addWidget(self.preview_label)
        prev_row.addStretch(1)
        layout.addLayout(prev_row)

        form = QFormLayout()
        self.name_input = QLineEdit(str(self.channel.get("name") or default_name or ""))
        self.name_input.setPlaceholderText("Ej. MLB Network, WWE Network, ESPN 2, Fox Sports 1")
        form.addRow("Nombre del canal:", self.name_input)

        self.category_combo = QComboBox()
        self.category_combo.setEditable(True)
        cur_cat = str(self.channel.get("category") or default_category or "Fútbol")
        existing_cats = [str(r.get("title") or "") for r in ca.get_rows() if str(r.get("title") or "").strip()]
        for idx, cat in enumerate(existing_cats):
            self.category_combo.addItem(cat)
            if cat.lower() == cur_cat.lower():
                self.category_combo.setCurrentIndex(idx)
        if not any(cat.lower() == cur_cat.lower() for cat in existing_cats):
            self.category_combo.setCurrentText(cur_cat)
        form.addRow("Fila:", self.category_combo)

        self.aliases_input = QLineEdit(", ".join(self.channel.get("aliases") or []))
        self.aliases_input.setPlaceholderText("Opcional, separados por coma: espn2, espn dos")
        form.addRow("Aliases:", self.aliases_input)

        banner_row = QHBoxLayout()
        self.banner_input = QLineEdit(str(self.channel.get("banner") or ""))
        self.banner_input.setPlaceholderText("https://... o sube tu imagen 500x281 a R2")
        banner_row.addWidget(self.banner_input, 1)
        self.btn_upload = QPushButton("Subir a R2...")
        self.btn_upload.setStyleSheet(
            "QPushButton { background: #1D63D6; color: white; font-weight: bold; padding: 5px 10px; border-radius: 4px; }"
            "QPushButton:hover { background: #2673F0; }"
        )
        self.btn_upload.clicked.connect(self._upload_banner)
        banner_row.addWidget(self.btn_upload)
        form.addRow("Banner 500x281:", banner_row)

        layout.addLayout(form)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Save).setText("Guardar")
        buttons.button(QDialogButtonBox.Cancel).setText("Cancelar")
        buttons.accepted.connect(self._validate_and_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        # Show cached preview if editing an existing channel with a URL
        existing_url = self.banner_input.text().strip()
        if existing_url and parent is not None and hasattr(parent, "banner_loader"):
            pm = parent.banner_loader.get_cached(existing_url)
            if pm is not None:
                self.preview_label.setText("")
                self.preview_label.setPixmap(pm.scaled(200, 112, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation))

    def _upload_banner(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Seleccionar banner del canal (500x281)",
            str(Path.home() / "Desktop"),
            "Imágenes (*.png *.jpg *.jpeg *.webp)",
        )
        if not path:
            return
        # Show immediate local preview
        pm = QPixmap(path)
        if not pm.isNull():
            self.preview_label.setText("")
            self.preview_label.setPixmap(pm.scaled(200, 112, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation))

        self.btn_upload.setEnabled(False)
        self.btn_upload.setText("Subiendo...")
        QApplication.processEvents()
        try:
            slug_hint = self.name_input.text().strip() or Path(path).stem
            public_url = ca.upload_channel_banner_to_r2(path, slug_hint=slug_hint)
            self.banner_input.setText(public_url)
            QMessageBox.information(self, "R2", f"Banner convertido a WebP (500x281) y subido a R2:\n{public_url}")
        except Exception as e:
            QMessageBox.critical(self, "Error subiendo a R2", str(e))
        finally:
            self.btn_upload.setEnabled(True)
            self.btn_upload.setText("Subir a R2...")

    def _validate_and_accept(self):
        if not self.name_input.text().strip():
            QMessageBox.warning(self, "Falta nombre", "Escribe el nombre del canal (ej. ESPN 2).")
            return
        if not self.banner_input.text().strip():
            QMessageBox.warning(self, "Falta banner", "Sube una imagen a R2 o pega la URL del banner.")
            return
        self.accept()


class XtreamSyncWorker(QThread):
    synced = Signal(list)
    failed = Signal(str)

    def __init__(self, host: str, username: str, password: str):
        super().__init__()
        self.host = host
        self.username = username
        self.password = password

    def run(self):
        try:
            channels = ca.sync_xtream_live_channels(self.host, self.username, self.password)
            self.synced.emit(channels)
        except Exception as e:
            self.failed.emit(str(e))


class XtreamCredsDialog(QDialog):
    """Local-only Xtream Codes credentials dialog (stored in .cache/xtream_local.json, ignored by git)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Conectar Xtream Codes (solo local)")
        self.resize(460, 210)
        creds = ca.load_xtream_creds()

        layout = QVBoxLayout(self)
        note = QLabel(
            "Tus credenciales se guardan únicamente en <b>.cache/xtream_local.json</b> (en .gitignore). "
            "Nunca se suben a GitHub."
        )
        note.setWordWrap(True)
        note.setStyleSheet("color: #888; font-size: 12px;")
        layout.addWidget(note)

        form = QFormLayout()
        self.host_input = QLineEdit(creds.get("host") or "")
        self.host_input.setPlaceholderText("http://servidor.com:8080")
        self.user_input = QLineEdit(creds.get("username") or "")
        self.user_input.setPlaceholderText("Usuario")
        self.pass_input = QLineEdit(creds.get("password") or "")
        self.pass_input.setEchoMode(QLineEdit.PasswordEchoOnEdit)
        self.pass_input.setPlaceholderText("Contraseña")
        form.addRow("Host / URL:", self.host_input)
        form.addRow("Usuario:", self.user_input)
        form.addRow("Contraseña:", self.pass_input)
        layout.addLayout(form)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Save).setText("Guardar y sincronizar")
        buttons.button(QDialogButtonBox.Cancel).setText("Cancelar")
        buttons.accepted.connect(self._validate_and_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _validate_and_accept(self):
        if not self.host_input.text().strip() or not self.user_input.text().strip() or not self.pass_input.text().strip():
            QMessageBox.warning(self, "Datos incompletos", "Completa Host, Usuario y Contraseña.")
            return
        self.accept()


class XtreamBrowserDialog(QDialog):
    """Browse real channels from the user's synced Xtream list and create banners with 1 click."""

    def __init__(self, parent=None, *, xtream_channels: list[dict], on_create_banner):
        super().__init__(parent)
        self.xtream_channels = xtream_channels
        self.on_create_banner = on_create_banner
        self.setWindowTitle(f"Mi lista Xtream ({len(xtream_channels):,} canales en vivo)")
        self.resize(860, 560)

        layout = QVBoxLayout(self)
        bar = QHBoxLayout()
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Buscar en tu lista real (ej. ESPN, MLB, WWE, TUDN, HBO)...")
        self.search_input.textChanged.connect(self._render)
        bar.addWidget(self.search_input, 1)

        self.filter_combo = QComboBox()
        self.filter_combo.addItems(["Todos", "Sin banner", "Con banner"])
        self.filter_combo.currentIndexChanged.connect(self._render)
        bar.addWidget(self.filter_combo)
        layout.addLayout(bar)

        self.status_lbl = QLabel("")
        self.status_lbl.setStyleSheet("font-size: 12px; color: #777;")
        layout.addWidget(self.status_lbl)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Canal en tu proveedor", "Categoría Xtream", "Estado / Match", "Acción"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionMode(QTableWidget.NoSelection)
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.Fixed)
        self.table.setColumnWidth(3, 125)
        layout.addWidget(self.table, 1)

        btn_close = QPushButton("Cerrar")
        btn_close.clicked.connect(self.accept)
        layout.addWidget(btn_close, alignment=Qt.AlignRight)

        self._render()

    def _render(self):
        q = self.search_input.text().strip().lower()
        mode = self.filter_combo.currentIndex()
        artwork_channels = ca.load_channels_artwork().get("channels") or []

        rows = []
        for xch in self.xtream_channels:
            name = str(xch.get("name") or "")
            cat = str(xch.get("category_name") or "")
            if q and q not in name.lower() and q not in cat.lower():
                continue
            hit = ca.match_channel_name(name, artwork_channels)
            if mode == 1 and hit is not None:
                continue
            if mode == 2 and hit is None:
                continue
            rows.append((name, cat, hit))
            if len(rows) >= 120:
                break

        self.status_lbl.setText(f"Mostrando {len(rows)} canales (máx. 120 por búsqueda)")
        self.table.setRowCount(len(rows))
        for r, (name, cat, hit) in enumerate(rows):
            self.table.setRowHeight(r, 40)
            self.table.setItem(r, 0, QTableWidgetItem(name))
            self.table.setItem(r, 1, QTableWidgetItem(cat or "—"))
            if hit:
                self.table.setItem(r, 2, QTableWidgetItem(f"✅ {hit['name']} ({hit.get('category', '')})"))
                self.table.setCellWidget(r, 3, QLabel("  Listo"))
            else:
                self.table.setItem(r, 2, QTableWidgetItem("⚪ Sin banner"))
                btn = QPushButton("+ Crear banner")
                btn.clicked.connect(lambda _c=False, raw=name: self._create_and_refresh(raw))
                wrap = QWidget()
                lay = QHBoxLayout(wrap)
                lay.setContentsMargins(6, 4, 6, 4)
                lay.addWidget(btn)
                self.table.setCellWidget(r, 3, wrap)

    def _create_and_refresh(self, raw_name: str):
        self.on_create_banner(raw_name)
        self._render()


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
        self.sports_worker: SportsFetchWorker | None = None
        self.xtream_worker: XtreamSyncWorker | None = None
        self._xtream_channels, self._xtream_synced_at = ca.load_cached_xtream_channels()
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
        self.tabs.addTab(self._build_titles_tab(), "Títulos en Español")
        self.tabs.addTab(self._build_paused_tab(), "Pausados (Solo Xtream)")
        self._sports_tab_idx = self.tabs.addTab(self._build_sports_tab(), "Eventos de hoy (Deportes)")
        self._channels_tab_idx = self.tabs.addTab(self._build_channels_tab(), "Canales (Banners)")
        self.tabs.currentChanged.connect(self._on_tab_changed)
        self.setCentralWidget(self.tabs)

        self._refresh_stats()
        self._load_titles_table()
        self._reload_paused_tab()
        self._render_sports_table()
        self._render_channels_table()

    def _on_tab_changed(self, idx: int):
        if idx == self._sports_tab_idx and not self._sports_loaded_once:
            self._sports_loaded_once = True
            self._fetch_sports_events()

    # --- Tab 5: Canales (Banners 500x281) ---
    def _build_channels_tab(self) -> QWidget:
        w = QWidget()
        root = QVBoxLayout(w)

        info = QLabel(
            "Organiza tus filas (MLB, NBA, NFL, WWE, Fútbol, Deportes 24/7, etc.) y sube el banner 500x281 de cada canal a R2. "
            "Si el proveedor IPTV del usuario no tiene un canal, no se muestra. Todo se guarda en channels_artwork.json."
        )
        info.setWordWrap(True)
        info.setStyleSheet("color: #888; padding: 2px 0 6px 0;")
        root.addWidget(info)

        # Horizontal splitter: Left = Rows list (+ Nueva fila), Right = Channels table + tester
        splitter = QSplitter(Qt.Horizontal)

        left_pane = QWidget()
        left_lay = QVBoxLayout(left_pane)
        left_lay.setContentsMargins(0, 0, 6, 0)

        lbl_rows = QLabel("Filas")
        lbl_rows.setStyleSheet("font-weight: bold; font-size: 13px;")
        left_lay.addWidget(lbl_rows)

        self.chan_rows_list = QListWidget()
        self.chan_rows_list.setMinimumWidth(210)
        self.chan_rows_list.setMaximumWidth(260)
        self.chan_rows_list.currentItemChanged.connect(self._on_channel_row_selected)
        left_lay.addWidget(self.chan_rows_list, 1)

        row_btns_top = QHBoxLayout()
        btn_new_row = QPushButton("+ Nueva fila")
        btn_new_row.clicked.connect(self._create_new_channel_row)
        row_btns_top.addWidget(btn_new_row)
        self.btn_edit_row = QPushButton("Editar")
        self.btn_edit_row.clicked.connect(self._edit_selected_channel_row)
        row_btns_top.addWidget(self.btn_edit_row)
        left_lay.addLayout(row_btns_top)

        row_btns_bot = QHBoxLayout()
        self.btn_row_up = QPushButton("▲")
        self.btn_row_up.setToolTip("Subir fila en el orden")
        self.btn_row_up.setFixedWidth(36)
        self.btn_row_up.clicked.connect(lambda: self._move_selected_channel_row(-1))
        row_btns_bot.addWidget(self.btn_row_up)

        self.btn_row_down = QPushButton("▼")
        self.btn_row_down.setToolTip("Bajar fila en el orden")
        self.btn_row_down.setFixedWidth(36)
        self.btn_row_down.clicked.connect(lambda: self._move_selected_channel_row(1))
        row_btns_bot.addWidget(self.btn_row_down)

        self.btn_delete_row = QPushButton("Borrar fila")
        self.btn_delete_row.clicked.connect(self._delete_selected_channel_row)
        row_btns_bot.addWidget(self.btn_delete_row, 1)
        left_lay.addLayout(row_btns_bot)

        right_pane = QWidget()
        right_lay = QVBoxLayout(right_pane)
        right_lay.setContentsMargins(6, 0, 0, 0)

        bar = QHBoxLayout()
        self.chan_search_input = QLineEdit()
        self.chan_search_input.setPlaceholderText("Buscar canal o alias...")
        self.chan_search_input.textChanged.connect(lambda _: self._render_channels_table(refresh_sidebar=False))
        bar.addWidget(self.chan_search_input, 1)

        self.btn_xtream_connect = QPushButton("Conectar Xtream")
        self.btn_xtream_connect.setToolTip("Guarda tus credenciales Xtream SOLO en .cache/ (nunca se suben a GitHub)")
        self.btn_xtream_connect.clicked.connect(self._open_xtream_creds_dialog)
        bar.addWidget(self.btn_xtream_connect)

        self.btn_xtream_browse = QPushButton("Mi lista Xtream")
        self.btn_xtream_browse.setToolTip("Explora tus canales reales de Xtream y crea banners con un clic")
        self.btn_xtream_browse.clicked.connect(self._open_xtream_browser_dialog)
        bar.addWidget(self.btn_xtream_browse)

        btn_add = QPushButton("+ Agregar canal")
        btn_add.setStyleSheet(
            "QPushButton { background: #1D63D6; color: white; font-weight: bold; padding: 6px 14px; border-radius: 5px; }"
            "QPushButton:hover { background: #2673F0; }"
        )
        btn_add.clicked.connect(self._open_new_channel_dialog)
        bar.addWidget(btn_add)

        btn_pub = QPushButton("Publicar a GitHub")
        btn_pub.setStyleSheet("font-weight: bold; padding: 6px 12px;")
        btn_pub.clicked.connect(self._git_push)
        bar.addWidget(btn_pub)
        right_lay.addLayout(bar)

        # Live matcher tester strip
        test_bar = QHBoxLayout()
        test_bar.addWidget(QLabel("Probar match:"))
        self.chan_test_input = QLineEdit()
        self.chan_test_input.setPlaceholderText("Pega cualquier nombre IPTV, ej. ⚾ US: MLB Network FHD o MX | ESPN 2 [VIP]")
        self.chan_test_input.textChanged.connect(self._update_channel_match_preview)
        test_bar.addWidget(self.chan_test_input, 1)
        self.chan_test_result = QLabel("Escribe un nombre para probar...")
        self.chan_test_result.setStyleSheet("font-size: 12px; color: #888; padding-left: 6px;")
        test_bar.addWidget(self.chan_test_result)
        right_lay.addLayout(test_bar)

        self.chan_status_label = QLabel("")
        self.chan_status_label.setStyleSheet("font-size: 12px; color: #777;")
        right_lay.addWidget(self.chan_status_label)

        self.channels_table = QTableWidget(0, 6)
        self.channels_table.setHorizontalHeaderLabels(
            ["Banner (500x281)", "Nombre del canal", "Fila", "Aliases", "Xtream", "Acciones"]
        )
        self.channels_table.verticalHeader().setVisible(False)
        self.channels_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.channels_table.setSelectionMode(QTableWidget.NoSelection)
        hdr = self.channels_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.Fixed)
        self.channels_table.setColumnWidth(0, 108)
        hdr.setSectionResizeMode(1, QHeaderView.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.Stretch)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(5, QHeaderView.Fixed)
        self.channels_table.setColumnWidth(5, 150)
        right_lay.addWidget(self.channels_table, 1)

        splitter.addWidget(left_pane)
        splitter.addWidget(right_pane)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 4)
        root.addWidget(splitter, 1)
        return w

    def _selected_channel_row_title(self) -> str | None:
        item = self.chan_rows_list.currentItem()
        if item is None:
            return None
        val = item.data(Qt.UserRole)
        return str(val) if val and val != "__ALL__" else None

    def _selected_channel_row_id(self) -> str | None:
        item = self.chan_rows_list.currentItem()
        if item is None:
            return None
        rid = item.data(Qt.UserRole + 1)
        return str(rid) if rid else None

    def _update_channel_row_buttons(self):
        has_row = self._selected_channel_row_id() is not None
        for btn in (self.btn_edit_row, self.btn_row_up, self.btn_row_down, self.btn_delete_row):
            btn.setEnabled(has_row)

    def _on_channel_row_selected(self, _cur, _prev):
        self._update_channel_row_buttons()
        self._render_channels_table(refresh_sidebar=False)

    def _refresh_channel_rows_sidebar(self, keep_selection: str | None = None):
        data = ca.load_channels_artwork()
        rows = data.get("rows") or []
        all_channels = data.get("channels") or []

        counts: dict[str, int] = {}
        for ch in all_channels:
            cat = str(ch.get("category") or "")
            counts[cat] = counts.get(cat, 0) + 1

        target_sel = keep_selection if keep_selection is not None else self._selected_channel_row_title()
        self.chan_rows_list.blockSignals(True)
        self.chan_rows_list.clear()

        it_all = QListWidgetItem(f"Todas las filas  ({len(all_channels)})")
        it_all.setData(Qt.UserRole, "__ALL__")
        it_all.setData(Qt.UserRole + 1, None)
        self.chan_rows_list.addItem(it_all)

        # Order: Deportes rows first, then TV en vivo rows (preserving exact JSON order within each section)
        ordered_rows = sorted(
            rows,
            key=lambda r: 0 if str(r.get("section") or "live_tv") == "sports" else 1,
        )
        sel_row_idx = 0
        for idx, r in enumerate(ordered_rows, start=1):
            rid = str(r.get("id") or "")
            title = str(r.get("title") or "")
            sec = str(r.get("section") or "live_tv")
            icon = "🏆" if sec == "sports" else "📺"
            cnt = counts.get(title, 0)
            it = QListWidgetItem(f"{icon} {title}  ({cnt})")
            it.setData(Qt.UserRole, title)
            it.setData(Qt.UserRole + 1, rid)
            self.chan_rows_list.addItem(it)
            if target_sel and title.lower() == target_sel.lower():
                sel_row_idx = idx

        self.chan_rows_list.setCurrentRow(sel_row_idx)
        self.chan_rows_list.blockSignals(False)
        self._update_channel_row_buttons()

    def _create_new_channel_row(self):
        title, ok = QInputDialog.getText(self, "Nueva fila", "Nombre de la nueva fila (ej. Boxeo, Liga MX, Anime TV):")
        if not ok or not title.strip():
            return
        sec_label, ok2 = QInputDialog.getItem(
            self,
            "Sección de la app",
            f"¿En qué pantalla de Android TV va '{title.strip()}'?",
            ["🏆 Deportes", "📺 TV en vivo"],
            0,
            False,
        )
        if not ok2:
            return
        section = "sports" if "Deportes" in sec_label else "live_tv"
        row = ca.add_row(title.strip(), section=section)
        self._refresh_channel_rows_sidebar(keep_selection=row["title"])
        self._render_channels_table(refresh_sidebar=False)
        self.log_box.append(f"[Canales] Creada fila '{row['title']}' en {sec_label}.")

    def _edit_selected_channel_row(self):
        rid = self._selected_channel_row_id()
        if not rid:
            return
        rows = ca.get_rows()
        current = next((r for r in rows if str(r.get("id") or "") == rid), None)
        if not current:
            return
        old_title = str(current.get("title") or "")
        old_sec = str(current.get("section") or "live_tv")

        new_title, ok = QInputDialog.getText(
            self,
            "Editar fila",
            "Nuevo nombre de la fila:",
            text=old_title,
        )
        if not ok or not new_title.strip():
            return
        sec_choices = ["🏆 Deportes", "📺 TV en vivo"]
        sec_idx = 0 if old_sec == "sports" else 1
        sec_label, ok2 = QInputDialog.getItem(
            self,
            "Sección de la app",
            f"¿En qué pantalla de Android TV va '{new_title.strip()}'?",
            sec_choices,
            sec_idx,
            False,
        )
        if not ok2:
            return
        new_sec = "sports" if "Deportes" in sec_label else "live_tv"
        try:
            updated = ca.update_row(rid, new_title.strip(), section=new_sec)
        except ValueError as e:
            QMessageBox.warning(self, "No se pudo editar", str(e))
            return
        self._refresh_channel_rows_sidebar(keep_selection=updated["title"])
        self._render_channels_table(refresh_sidebar=False)
        self.log_box.append(f"[Canales] Fila editada: '{old_title}' → '{updated['title']}' ({sec_label}).")

    def _move_selected_channel_row(self, delta: int):
        rid = self._selected_channel_row_id()
        title = self._selected_channel_row_title()
        if not rid or not title:
            return
        if ca.move_row(rid, delta):
            self._refresh_channel_rows_sidebar(keep_selection=title)
            self._render_channels_table(refresh_sidebar=False)
            dir_lbl = "arriba" if delta < 0 else "abajo"
            self.log_box.append(f"[Canales] Movida fila '{title}' hacia {dir_lbl}.")

    def _delete_selected_channel_row(self):
        rid = self._selected_channel_row_id()
        title = self._selected_channel_row_title()
        if not rid or not title:
            return
        data = ca.load_channels_artwork()
        in_row = [
            ch for ch in (data.get("channels") or [])
            if str(ch.get("rowId") or "").strip() == rid
            or str(ch.get("category") or "").strip().lower() == title.lower()
        ]
        msg = f"¿Eliminar la fila '{title}'?"
        if in_row:
            msg += f"\n\nEsta fila tiene {len(in_row)} canal(es) asignado(s), que también se eliminarán de channels_artwork.json."
        res = QMessageBox.question(self, "Borrar fila", msg, QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if res != QMessageBox.Yes:
            return
        ca.delete_row(rid, delete_channels=True)
        self._refresh_channel_rows_sidebar(keep_selection="__ALL__")
        self._render_channels_table(refresh_sidebar=False)
        self.log_box.append(f"[Canales] Eliminada fila '{title}' ({len(in_row)} canales).")

    def _open_xtream_creds_dialog(self):
        dlg = XtreamCredsDialog(self)
        if dlg.exec() != QDialog.Accepted:
            return
        creds = ca.save_xtream_creds(dlg.host_input.text(), dlg.user_input.text(), dlg.pass_input.text())
        if self.xtream_worker is not None and self.xtream_worker.isRunning():
            return
        self.btn_xtream_connect.setEnabled(False)
        self.btn_xtream_connect.setText("Sincronizando...")
        self.chan_status_label.setText("Descargando lista de canales en vivo de tu servidor Xtream (solo local en .cache/)...")
        self.xtream_worker = XtreamSyncWorker(creds["host"], creds["username"], creds["password"])
        self.xtream_worker.synced.connect(self._on_xtream_synced)
        self.xtream_worker.failed.connect(self._on_xtream_sync_failed)
        self.xtream_worker.start()

    def _on_xtream_synced(self, channels: list):
        self.btn_xtream_connect.setEnabled(True)
        self.btn_xtream_connect.setText("Conectar Xtream")
        self._xtream_channels, self._xtream_synced_at = ca.load_cached_xtream_channels()
        self._render_channels_table(refresh_sidebar=False)
        self.log_box.append(f"[Xtream local] Sincronizados {len(channels):,} canales en vivo en .cache/xtream_live_channels.json.")
        QMessageBox.information(
            self,
            "Xtream sincronizado",
            f"Se descargaron {len(channels):,} canales en vivo de tu proveedor (guardados solo en .cache/).\n"
            "Ya puedes ver las señales reales en la columna 'Xtream' o explorar tu lista con 'Mi lista Xtream'.",
        )

    def _on_xtream_sync_failed(self, err: str):
        self.btn_xtream_connect.setEnabled(True)
        self.btn_xtream_connect.setText("Conectar Xtream")
        self._render_channels_table(refresh_sidebar=False)
        QMessageBox.critical(self, "Error Xtream", f"No se pudo conectar con Xtream Codes:\n{err}")

    def _open_xtream_browser_dialog(self):
        if not self._xtream_channels:
            ans = QMessageBox.question(
                self,
                "Xtream no conectado",
                "Aún no has sincronizado tu lista Xtream local.\n¿Quieres ingresar tus credenciales ahora?",
            )
            if ans == QMessageBox.Yes:
                self._open_xtream_creds_dialog()
            return
        dlg = XtreamBrowserDialog(
            self,
            xtream_channels=self._xtream_channels,
            on_create_banner=self._create_banner_from_xtream_name,
        )
        dlg.exec()
        self._render_channels_table(refresh_sidebar=True)

    def _create_banner_from_xtream_name(self, raw_name: str):
        suggested = ca.suggest_clean_channel_name(raw_name)
        default_row = self._selected_channel_row_title()
        dlg = ChannelArtworkDialog(self, default_category=default_row, default_name=suggested)
        if dlg.exec() == QDialog.Accepted:
            aliases = [a.strip() for a in dlg.aliases_input.text().split(",") if a.strip()]
            entry = ca.add_or_update_channel(
                channel_id=None,
                name=dlg.name_input.text(),
                category=dlg.category_combo.currentText(),
                aliases=aliases,
                banner=dlg.banner_input.text(),
            )
            self._render_channels_table(refresh_sidebar=True)
            self._refresh_stats()
            self.log_box.append(f"[Canales] Agregado '{entry['name']}' desde Xtream ('{raw_name}').")

    def _update_channel_match_preview(self):
        raw = self.chan_test_input.text().strip()
        if not raw:
            self.chan_test_result.setText("Escribe un nombre para probar...")
            self.chan_test_result.setStyleSheet("font-size: 12px; color: #888; padding-left: 6px;")
            return
        norm = ca.normalize_channel_name(raw)
        matched = ca.match_channel_name(raw)
        if matched:
            self.chan_test_result.setText(f"✅ Match: {matched['name']} ({matched.get('category', '')})  [norm: '{norm}']")
            self.chan_test_result.setStyleSheet("font-size: 12px; color: #2DA44E; font-weight: bold; padding-left: 6px;")
        else:
            self.chan_test_result.setText(f"⚪ Sin match  [norm: '{norm}']")
            self.chan_test_result.setStyleSheet("font-size: 12px; color: #B85D00; padding-left: 6px;")

    def _render_channels_table(self, refresh_sidebar: bool = True):
        if refresh_sidebar:
            self._refresh_channel_rows_sidebar()
        data = ca.load_channels_artwork()
        all_channels = data.get("channels") or []
        q = self.chan_search_input.text().strip().lower()
        row_filt = self._selected_channel_row_title()

        provider_matches = (
            ca.compute_provider_matches(all_channels, self._xtream_channels)
            if self._xtream_channels and all_channels
            else {}
        )

        shown = []
        for ch in all_channels:
            if row_filt and str(ch.get("category") or "").lower() != row_filt.lower():
                continue
            if q:
                hay = " ".join([
                    str(ch.get("name") or ""),
                    str(ch.get("category") or ""),
                    str(ch.get("id") or ""),
                    " ".join(ch.get("aliases") or []),
                ]).lower()
                if q not in hay:
                    continue
            shown.append(ch)

        scope_label = f"en '{row_filt}'" if row_filt else "en todas las filas"
        xtream_info = (
            f"  •  Xtream local: {len(self._xtream_channels):,} canales"
            if self._xtream_channels
            else "  •  Xtream local: sin conectar"
        )
        self.chan_status_label.setText(
            f"Mostrando {len(shown)} canal" + ("es" if len(shown) != 1 else "") + f" {scope_label}  •  Total: {len(all_channels)}{xtream_info}"
        )
        self.channels_table.setRowCount(len(shown))
        for r, ch in enumerate(shown):
            self.channels_table.setRowHeight(r, 62)
            self.channels_table.setCellWidget(r, 0, self._make_banner_cell(str(ch.get("banner") or "")))
            self.channels_table.setItem(r, 1, QTableWidgetItem(f"{ch.get('name', '')}\n{ch.get('id', '')}"))
            self.channels_table.setItem(r, 2, QTableWidgetItem(str(ch.get("category") or "Deportes 24/7")))
            aliases_str = ", ".join(ch.get("aliases") or []) or "—"
            self.channels_table.setItem(r, 3, QTableWidgetItem(aliases_str))

            cid = str(ch.get("id") or "")
            if self._xtream_channels:
                hits = provider_matches.get(cid) or []
                xt_item = QTableWidgetItem(f"✅ {len(hits)} señal" + ("es" if len(hits) != 1 else "") if hits else "0 señales")
                if hits:
                    preview_lines = hits[:15]
                    if len(hits) > 15:
                        preview_lines.append(f"... y {len(hits) - 15} más")
                    xt_item.setToolTip("\n".join(preview_lines))
            else:
                xt_item = QTableWidgetItem("—")
            self.channels_table.setItem(r, 4, xt_item)

            act_wrap = QWidget()
            al = QHBoxLayout(act_wrap)
            al.setContentsMargins(6, 12, 6, 12)
            al.setSpacing(6)

            btn_edit = QPushButton("Editar")
            btn_edit.clicked.connect(lambda _c=False, entry=ch: self._open_edit_channel_dialog(entry))
            al.addWidget(btn_edit)

            btn_del = QPushButton("Borrar")
            btn_del.setStyleSheet("QPushButton { background: #9E2A2B; color: white; border-radius: 4px; padding: 4px 8px; }")
            btn_del.clicked.connect(
                lambda _c=False, cid=cid, n=str(ch.get("name") or ""): self._delete_channel_entry(cid, n)
            )
            al.addWidget(btn_del)
            self.channels_table.setCellWidget(r, 5, act_wrap)
        self._update_channel_match_preview()

    def _open_new_channel_dialog(self):
        default_row = self._selected_channel_row_title()
        dlg = ChannelArtworkDialog(self, default_category=default_row)
        if dlg.exec() == QDialog.Accepted:
            aliases = [a.strip() for a in dlg.aliases_input.text().split(",") if a.strip()]
            entry = ca.add_or_update_channel(
                channel_id=None,
                name=dlg.name_input.text(),
                category=dlg.category_combo.currentText(),
                aliases=aliases,
                banner=dlg.banner_input.text(),
            )
            self._render_channels_table(refresh_sidebar=True)
            self._refresh_stats()
            self.log_box.append(f"[Canales] Agregado '{entry['name']}' en fila '{entry['category']}'.")

    def _open_edit_channel_dialog(self, entry: dict):
        dlg = ChannelArtworkDialog(self, channel=entry)
        if dlg.exec() == QDialog.Accepted:
            aliases = [a.strip() for a in dlg.aliases_input.text().split(",") if a.strip()]
            updated = ca.add_or_update_channel(
                channel_id=str(entry.get("id") or ""),
                name=dlg.name_input.text(),
                category=dlg.category_combo.currentText(),
                aliases=aliases,
                banner=dlg.banner_input.text(),
            )
            self._render_channels_table(refresh_sidebar=True)
            self._refresh_stats()
            self.log_box.append(f"[Canales] Actualizado '{updated['name']}' en fila '{updated['category']}'.")

    def _delete_channel_entry(self, channel_id: str, name: str):
        ans = QMessageBox.question(self, "Eliminar canal", f"¿Eliminar el banner de '{name}'?")
        if ans != QMessageBox.Yes:
            return
        ca.delete_channel(channel_id)
        self._render_channels_table(refresh_sidebar=True)
        self._refresh_stats()
        self.log_box.append(f"[Canales] Eliminado '{name}'.")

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
        sports_ov_count = se.count_active_overrides()
        channels_count = ca.count_channels()
        self.stats_label.setText(
            f"Caché SQLite: {cached_titles:,} títulos  |  {ratings_count:,} ratings RT/IMDb  |  "
            f"{row_count} filas  |  {r2_count:,} imágenes en R2  |  {paused_count} Stand-by  |  "
            f"{sports_ov_count} Deportes  |  {channels_count} Canales  |  Repo: {REPO_ROOT}"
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
