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

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

TOOLS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOLS_DIR.parent
sys.path.insert(0, str(TOOLS_DIR))
import seed_catalog as sc
import build_movies_and_series as bms
import build_home_head as bhh
import build_r2_images as br2
import backfill_ratings as br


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


class CatalogManagerWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("TiviStream Catalog v2 Manager")
        self.resize(980, 680)
        self.conn = sc.init_db()
        br2.init_r2_db(self.conn)
        br.init_ratings_table(self.conn)
        self.worker: ScrapeWorker | None = None
        self.r2_worker: R2SyncWorker | None = None

        tabs = QTabWidget()
        tabs.addTab(self._build_scrape_tab(), "Scrapear y Publicar")
        tabs.addTab(self._build_titles_tab(), "Títulos en Español")
        self.setCentralWidget(tabs)

        self._refresh_stats()
        self._load_titles_table()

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

    def _refresh_stats(self):
        cur = self.conn.execute("SELECT COUNT(*) FROM tmdb_cache")
        cached_titles = cur.fetchone()[0]
        cur2 = self.conn.execute("SELECT COUNT(*) FROM row_titles")
        row_count = cur2.fetchone()[0]
        ratings_count = br.count_cached_ratings(self.conn)
        r2_count = br2.count_uploaded_images(self.conn)
        self.stats_label.setText(
            f"Caché SQLite: {cached_titles:,} títulos  |  {ratings_count:,} ratings RT/IMDb  |  "
            f"{row_count} filas  |  {r2_count:,} imágenes en R2  |  Repo: {REPO_ROOT}"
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
