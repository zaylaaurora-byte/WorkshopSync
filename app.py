"""Steam Workshop Downloader — Dark Bento Dashboard (Owned by Off-Script Studios)."""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path

from PySide6 import QtCore, QtGui, QtWidgets

from game_presets import detect_game_mod_dir, find_steam_libraries, list_preset_choices
from modpacks import (
    CustomModpack,
    decode_share_code,
    delete_saved_pack,
    encode_share_code,
    export_syncpack,
    import_syncpack,
    is_share_code,
    load_saved_packs,
    make_pack_id,
    save_custom_pack,
)
from steam_api import (
    CollectionResult,
    WorkshopItem,
    clean_mod_title,
    format_bytes,
    format_speed,
    resolve_input,
    resolve_share_code_data,
)
from steamcmd_runner import (
    DownloadSummary,
    LiveTelemetry,
    SteamCMDRunner,
    audit_installed_dependencies,
    check_items_local_status,
    compute_sync_code,
    delete_installed_mod,
    get_runtime_data_dir,
    install_existing_folder_to_game,
    parse_pz_mod_ids,
    prune_empty_dirs,
    resolve_installed_paths,
)
from updater import (
    APP_VERSION,
    UpdateInfo,
    check_for_update,
    download_update_asset,
    is_frozen_exe,
    launch_windows_self_update,
    run_git_pull_update,
)

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = get_runtime_data_dir()
SETTINGS_PATH = DATA_DIR / "settings.json"
STEAMCMD_DIR = DATA_DIR / "steamcmd"

WATERMARK_TEXT = "Owned by Off-Script Studios"
BUY_ME_A_COFFEE_URL = "https://buymeacoffee.com/zaylaaurorq"
GITHUB_URL = "https://github.com/zaylaaurora-byte/WorkshopSync"

LAYOUT_OPTIONS = [
    ("game_native", "Game-Ready (Auto)"),
    ("clean_name", "Clean Name"),
    ("name_id", "Name + ID"),
    ("id", "Workshop ID"),
    ("steam", "Steam Layout"),
]
CODE_TO_INDEX = {code: idx for idx, (code, _label) in enumerate(LAYOUT_OPTIONS)}
# Backward compatibility for old settings.json using "name"
CODE_ALIASES = {"name": "name_id"}


def _resource_path(rel_path: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", APP_DIR))
    return base / rel_path


def _apply_dark_titlebar(window: QtWidgets.QWidget) -> None:
    if os.name != "nt":
        return
    try:
        hwnd = int(window.winId())
        value = ctypes.c_int(1)
        for attr in (20, 19):
            res = ctypes.windll.dwmapi.DwmSetWindowAttribute(  # type: ignore[attr-defined]
                hwnd,
                attr,
                ctypes.byref(value),
                ctypes.sizeof(value),
            )
            if res == 0:
                break
    except Exception:
        pass


def _play_completion_sound() -> None:
    if os.name != "nt":
        return
    try:
        import winsound

        winsound.MessageBeep(winsound.MB_ICONASTERISK)
    except Exception:
        pass


class WorkerSignals(QtCore.QObject):
    """Thread-safe Qt signal bridge from background SteamCMD workers to UI."""

    status_changed = QtCore.Signal(str)
    log_received = QtCore.Signal(str)
    item_status_changed = QtCore.Signal(str, str)
    progress_changed = QtCore.Signal(int, int, str)
    telemetry_received = QtCore.Signal(object)
    fetch_succeeded = QtCore.Signal(str, object, bool)
    append_succeeded = QtCore.Signal(object)
    download_finished = QtCore.Signal(object)
    worker_failed = QtCore.Signal(str)
    update_check_finished = QtCore.Signal(object, bool)
    update_check_failed = QtCore.Signal(str, bool)


class SpeedAreaChart(QtWidgets.QWidget):
    """Antialiased smooth spline area chart for live download speed telemetry."""

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self._samples: list[float] = [0.0] * 24
        self.setMinimumHeight(124)
        self.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Expanding,
            QtWidgets.QSizePolicy.Policy.Expanding,
        )

    def set_samples(self, samples: list[float]) -> None:
        self._samples = list(samples) if samples else [0.0] * 24
        self.update()

    def push_sample(self, mbps: float) -> None:
        self._samples.append(max(0.0, float(mbps)))
        if len(self._samples) > 40:
            self._samples = self._samples[-40:]
        self.update()

    def reset(self) -> None:
        self._samples = [0.0] * 24
        self.update()

    def paintEvent(self, _event: QtGui.QPaintEvent) -> None:
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)

        rect = self.rect().adjusted(6, 10, -40, -14)
        if rect.width() <= 20 or rect.height() <= 20:
            return

        vals = self._samples if len(self._samples) >= 2 else [0.0, 0.0]
        peak = max(max(vals), 1.0)
        max_y = max(2.0, float(int(peak * 1.25) + 1))

        grid_pen = QtGui.QPen(QtGui.QColor("#1e2a3d"), 1, QtCore.Qt.PenStyle.DashLine)
        label_pen = QtGui.QPen(QtGui.QColor("#64748b"))
        painter.setFont(QtGui.QFont("Segoe UI", 8))

        for frac in (0.0, 0.5, 1.0):
            y = rect.bottom() - frac * rect.height()
            painter.setPen(grid_pen)
            painter.drawLine(QtCore.QPointF(rect.left(), y), QtCore.QPointF(rect.right(), y))
            painter.setPen(label_pen)
            lbl = f"{max_y * frac:.0f}M" if max_y >= 4 else f"{max_y * frac:.1f}M"
            painter.drawText(
                QtCore.QRectF(rect.right() + 6, y - 8, 34, 16),
                QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
                lbl,
            )

        n = len(vals)
        step_x = rect.width() / max(1, n - 1)
        points = [
            QtCore.QPointF(
                rect.left() + i * step_x,
                rect.bottom() - (min(max(v, 0.0), max_y) / max_y) * rect.height(),
            )
            for i, v in enumerate(vals)
        ]

        curve_path = QtGui.QPainterPath(points[0])
        for i in range(1, len(points)):
            p0 = points[i - 1]
            p1 = points[i]
            mid_x = (p0.x() + p1.x()) / 2.0
            curve_path.cubicTo(
                QtCore.QPointF(mid_x, p0.y()),
                QtCore.QPointF(mid_x, p1.y()),
                p1,
            )

        area_path = QtGui.QPainterPath(curve_path)
        area_path.lineTo(points[-1].x(), rect.bottom())
        area_path.lineTo(points[0].x(), rect.bottom())
        area_path.closeSubpath()

        grad = QtGui.QLinearGradient(0, rect.top(), 0, rect.bottom())
        grad.setColorAt(0.0, QtGui.QColor(56, 189, 248, 90))
        grad.setColorAt(0.75, QtGui.QColor(37, 99, 235, 24))
        grad.setColorAt(1.0, QtGui.QColor(19, 26, 38, 0))
        painter.fillPath(area_path, QtGui.QBrush(grad))

        line_pen = QtGui.QPen(QtGui.QColor("#38bdf8"), 2.2)
        line_pen.setCapStyle(QtGui.Qt.PenCapStyle.RoundCap)
        painter.setPen(line_pen)
        painter.drawPath(curve_path)

        last_pt = points[-1]
        if vals[-1] > 0.01:
            painter.setBrush(QtGui.QColor("#7dd3fc"))
            painter.setPen(QtGui.QPen(QtGui.QColor("#0b0f17"), 1.5))
            painter.drawEllipse(last_pt, 3.8, 3.8)


class BatchPillBarChart(QtWidgets.QWidget):
    """Vertical rounded pill-bar chart inspired by modern SaaS Bento analytics."""

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self._bars: list[tuple[str, float]] = [(f"B{i + 1}", 0.0) for i in range(8)]
        self.setMinimumHeight(124)
        self.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Expanding,
            QtWidgets.QSizePolicy.Policy.Expanding,
        )

    def set_bars(self, bars: list[tuple[str, float]]) -> None:
        if not bars:
            self._bars = [(f"B{i + 1}", 0.0) for i in range(8)]
        else:
            self._bars = list(bars[:12])
        self.update()

    def paintEvent(self, _event: QtGui.QPaintEvent) -> None:
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)

        rect = self.rect().adjusted(6, 10, -8, -26)
        if rect.width() <= 20 or rect.height() <= 20:
            return

        grid_pen = QtGui.QPen(QtGui.QColor("#1e2a3d"), 1, QtCore.Qt.PenStyle.DashLine)
        for frac in (0.0, 0.5, 1.0):
            y = rect.bottom() - frac * rect.height()
            painter.setPen(grid_pen)
            painter.drawLine(QtCore.QPointF(rect.left(), y), QtCore.QPointF(rect.right(), y))

        count = len(self._bars)
        slot_w = rect.width() / max(1, count)
        bar_w = min(28.0, max(10.0, slot_w * 0.54))
        radius = bar_w / 2.0

        painter.setFont(QtGui.QFont("Segoe UI", 8))

        for idx, (label, ratio) in enumerate(self._bars):
            clamped = max(0.0, min(1.0, float(ratio)))
            cx = rect.left() + idx * slot_w + slot_w / 2.0
            x = cx - bar_w / 2.0

            track_rect = QtCore.QRectF(x, rect.top(), bar_w, rect.height())
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(QtGui.QColor("#182233"))
            painter.drawRoundedRect(track_rect, radius, radius)

            if clamped > 0.01:
                fill_h = max(bar_w, rect.height() * clamped)
                fill_rect = QtCore.QRectF(x, rect.bottom() - fill_h, bar_w, fill_h)
                grad = QtGui.QLinearGradient(0, fill_rect.top(), 0, fill_rect.bottom())
                grad.setColorAt(0.0, QtGui.QColor("#7dd3fc"))
                grad.setColorAt(1.0, QtGui.QColor("#2563eb"))
                painter.setBrush(QtGui.QBrush(grad))
                painter.drawRoundedRect(fill_rect, radius, radius)

            painter.setPen(QtGui.QColor("#64748b"))
            painter.drawText(
                QtCore.QRectF(cx - slot_w / 2.0, rect.bottom() + 4, slot_w, 18),
                QtCore.Qt.AlignmentFlag.AlignCenter,
                label,
            )


class SyncCheckDialog(QtWidgets.QDialog):
    """Inspect failed, missing, or outdated mods and generate a Mate Sync Code."""

    def __init__(
        self,
        parent: QtWidgets.QWidget,
        result: CollectionResult,
        status_map: dict[str, tuple[str, list[Path]]],
        failed_reasons: dict[str, str],
        sync_code: str,
        dest_dir: Path | None = None,
        missing_deps: list[dict[str, object]] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Verify & Sync — {result.title}")
        self.resize(820, 540)
        self.setMinimumSize(660, 420)
        self.fix_items: list[WorkshopItem] = []
        self._dest_dir = Path(dest_dir) if dest_dir else None
        self._missing_deps = list(missing_deps or [])

        self.setStyleSheet(
            """
            QDialog { background-color: #0b0f17; color: #f1f5f9; font-family: "Segoe UI", sans-serif; }
            QFrame#Card { background-color: #131a26; border: 1px solid #1f2b3e; border-radius: 12px; }
            QLabel#Caption { color: #64748b; font-size: 10px; font-weight: 700; letter-spacing: 0.6px; }
            QLabel#SyncPill {
                background-color: rgba(56, 189, 248, 0.14);
                color: #7dd3fc;
                border: 1px solid rgba(56, 189, 248, 0.35);
                border-radius: 10px;
                padding: 5px 12px;
                font-size: 12px;
                font-weight: 700;
            }
            QTableWidget {
                background-color: #0d121b; color: #e2e8f0; border: 1px solid #1e293b;
                border-radius: 10px; font-size: 12px; outline: 0;
            }
            QTableWidget::item { padding: 5px 8px; border-bottom: 1px solid #141d2b; }
            QHeaderView::section {
                background-color: #131b28; color: #94a3b8; border: none;
                border-bottom: 1px solid #1f2b3e; padding: 7px 8px; font-size: 11px; font-weight: 700;
            }
            QPushButton#FixBtn {
                background-color: #2563eb; color: #ffffff; border: none; border-radius: 8px;
                padding: 7px 14px; font-size: 12px; font-weight: 700;
            }
            QPushButton#FixBtn:hover { background-color: #3b82f6; }
            QPushButton#FixBtn:disabled { background-color: #1b2842; color: #64748b; }
            QPushButton#SecBtn {
                background-color: #1a2436; color: #e2e8f0; border: 1px solid #27364f;
                border-radius: 8px; padding: 7px 12px; font-size: 12px; font-weight: 600;
            }
            QPushButton#SecBtn:hover { background-color: #233149; }
            """
        )

        installed_items: list[WorkshopItem] = []
        # (display_name, id_or_dep, reason, color, link_url)
        issue_rows: list[tuple[str, str, str, str, str]] = []
        missing_count = 0
        update_count = 0
        fix_id_set: set[str] = set()

        for it in result.items:
            state, _paths = status_map.get(it.item_id, ("missing", []))
            name_disp = clean_mod_title(it.title) or it.title
            steam_url = f"https://steamcommunity.com/sharedfiles/filedetails/?id={it.item_id}"
            if it.item_id in failed_reasons:
                missing_count += 1
                issue_rows.append(
                    (name_disp, it.item_id, f"Failed: {failed_reasons[it.item_id]}", "#fb7185", steam_url)
                )
                self.fix_items.append(it)
                fix_id_set.add(it.item_id)
            elif state == "empty_corrupted":
                missing_count += 1
                issue_rows.append(
                    (name_disp, it.item_id, "Empty / Corrupted (0 files) — will re-download", "#fb7185", steam_url)
                )
                self.fix_items.append(it)
                fix_id_set.add(it.item_id)
            elif state == "missing":
                missing_count += 1
                issue_rows.append((name_disp, it.item_id, "Missing locally", "#fb7185", steam_url))
                self.fix_items.append(it)
                fix_id_set.add(it.item_id)
            elif state == "update_available":
                update_count += 1
                issue_rows.append(
                    (name_disp, it.item_id, "Update available on Steam", "#fbbf24", steam_url)
                )
                self.fix_items.append(it)
                fix_id_set.add(it.item_id)
            else:
                installed_items.append(it)

        for dep in self._missing_deps:
            dep_id = str(dep.get("dep_id") or "")
            req_by = [str(x) for x in (dep.get("required_by") or [])]
            ws_id = str(dep.get("workshop_id") or "").strip()
            search_url = str(dep.get("search_url") or "")
            by_preview = ", ".join(req_by[:2]) + ("…" if len(req_by) > 2 else "")
            reason = f"Missing dependency (required by {by_preview})"
            issue_rows.append((dep_id, ws_id or "Lookup", reason, "#fb923c", search_url))
            if ws_id and ws_id not in fix_id_set:
                fix_id_set.add(ws_id)
                self.fix_items.append(
                    WorkshopItem(
                        item_id=ws_id,
                        title=dep_id,
                        app_id=result.app_id,
                        is_dependency=True,
                    )
                )

        root_layout = QtWidgets.QVBoxLayout(self)
        root_layout.setContentsMargins(16, 16, 16, 14)
        root_layout.setSpacing(12)

        # Header
        hdr = QtWidgets.QHBoxLayout()
        title_box = QtWidgets.QVBoxLayout()
        title_box.setSpacing(2)
        cap = QtWidgets.QLabel("COLLECTION VERIFY & MATE SYNC")
        cap.setObjectName("Caption")
        title_box.addWidget(cap)
        col_lbl = QtWidgets.QLabel(f"{result.title}  (ID: {result.source_id} · App {result.app_id})")
        col_lbl.setStyleSheet("font-size: 14px; font-weight: 700; color: #f8fafc;")
        title_box.addWidget(col_lbl)
        hdr.addLayout(title_box, stretch=1)

        self.sync_code_pill = QtWidgets.QLabel(f"Mate Sync Code: {sync_code}")
        self.sync_code_pill.setObjectName("SyncPill")
        self.sync_code_pill.setToolTip(
            "Share this code with your mate — matching codes mean identical installed mods!"
        )
        hdr.addWidget(self.sync_code_pill)
        root_layout.addLayout(hdr)

        # 3 Stat Cards
        stats_row = QtWidgets.QHBoxLayout()
        stats_row.setSpacing(10)
        for label_txt, val, color in (
            ("SYNCED / INSTALLED", str(len(installed_items)), "#34d399"),
            ("MISSING / FAILED", str(missing_count), "#fb7185"),
            ("UPDATES AVAILABLE", str(update_count), "#fbbf24"),
        ):
            card = QtWidgets.QFrame()
            card.setObjectName("Card")
            cl = QtWidgets.QVBoxLayout(card)
            cl.setContentsMargins(12, 10, 12, 10)
            cl.setSpacing(2)
            c_lbl = QtWidgets.QLabel(label_txt)
            c_lbl.setObjectName("Caption")
            v_lbl = QtWidgets.QLabel(val)
            v_lbl.setStyleSheet(f"font-size: 20px; font-weight: 700; color: {color};")
            cl.addWidget(c_lbl)
            cl.addWidget(v_lbl)
            stats_row.addWidget(card, stretch=1)
        root_layout.addLayout(stats_row)

        # Body: Issue table or all-synced banner
        if not issue_rows:
            ok_card = QtWidgets.QFrame()
            ok_card.setObjectName("Card")
            ok_layout = QtWidgets.QVBoxLayout(ok_card)
            ok_layout.setContentsMargins(20, 28, 20, 28)
            ok_lbl = QtWidgets.QLabel(
                f"✓ All {len(result.items)} mods are installed, verified, and ready for multiplayer!\n"
                f"Confirm your mate also sees {sync_code}."
            )
            ok_lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
            ok_lbl.setStyleSheet("color: #34d399; font-size: 13px; font-weight: 600;")
            ok_layout.addWidget(ok_lbl)
            root_layout.addWidget(ok_card, stretch=1)
            self.issues_table = None
        else:
            self.issues_table = QtWidgets.QTableWidget(len(issue_rows), 4)
            self.issues_table.setHorizontalHeaderLabels(
                ["Mod Name", "Workshop ID", "Issue / Failure Reason", "Steam"]
            )
            self.issues_table.verticalHeader().setVisible(False)
            self.issues_table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
            self.issues_table.setSelectionBehavior(
                QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows
            )
            self.issues_table.setShowGrid(False)
            hv = self.issues_table.horizontalHeader()
            hv.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Stretch)
            hv.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.Fixed)
            hv.setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.Fixed)
            hv.setSectionResizeMode(3, QtWidgets.QHeaderView.ResizeMode.Fixed)
            self.issues_table.setColumnWidth(1, 105)
            self.issues_table.setColumnWidth(2, 230)
            self.issues_table.setColumnWidth(3, 62)

            for r, (name_disp, id_disp, reason, color, link_url) in enumerate(issue_rows):
                c0 = QtWidgets.QTableWidgetItem(name_disp)
                c1 = QtWidgets.QTableWidgetItem(id_disp)
                c2 = QtWidgets.QTableWidgetItem(reason)
                c2.setForeground(QtGui.QColor(color))
                c3 = QtWidgets.QTableWidgetItem("↗")
                c3.setTextAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
                c3.setToolTip(link_url or "Open on Steam Workshop")
                c3.setData(QtCore.Qt.ItemDataRole.UserRole, link_url)
                self.issues_table.setItem(r, 0, c0)
                self.issues_table.setItem(r, 1, c1)
                self.issues_table.setItem(r, 2, c2)
                self.issues_table.setItem(r, 3, c3)

            self.issues_table.cellClicked.connect(self._on_issue_cell_clicked)
            self.issues_table.cellDoubleClicked.connect(self._on_issue_double_click)
            root_layout.addWidget(self.issues_table, stretch=1)

        # Bottom Actions
        btns = QtWidgets.QHBoxLayout()
        self.fix_btn = QtWidgets.QPushButton(f"⚡ Fix && Sync Issues ({len(self.fix_items)})")
        self.fix_btn.setObjectName("FixBtn")
        self.fix_btn.setEnabled(bool(self.fix_items))
        self.fix_btn.clicked.connect(self._on_fix_and_accept)
        btns.addWidget(self.fix_btn)

        self.clean_empty_btn = QtWidgets.QPushButton("🧹 Clean Empty Folders")
        self.clean_empty_btn.setObjectName("SecBtn")
        self.clean_empty_btn.setEnabled(self._dest_dir is not None)
        self.clean_empty_btn.clicked.connect(self._on_clean_empty)
        btns.addWidget(self.clean_empty_btn)

        self.copy_report_btn = QtWidgets.QPushButton("📋 Copy Report for Mate")
        self.copy_report_btn.setObjectName("SecBtn")
        self.copy_report_btn.clicked.connect(
            lambda: self._copy_report(result, sync_code, len(installed_items), issue_rows)
        )
        btns.addWidget(self.copy_report_btn)

        btns.addStretch(1)
        close_btn = QtWidgets.QPushButton("Close")
        close_btn.setObjectName("SecBtn")
        close_btn.clicked.connect(self.reject)
        btns.addWidget(close_btn)
        root_layout.addLayout(btns)

        _apply_dark_titlebar(self)

    def _on_fix_and_accept(self) -> None:
        if self._dest_dir is not None:
            prune_empty_dirs(self._dest_dir)
        self.accept()

    def _on_clean_empty(self) -> None:
        if self._dest_dir is None:
            return
        removed = prune_empty_dirs(self._dest_dir)
        self.clean_empty_btn.setText(f"✓ Cleaned ({removed})")

    def _on_issue_cell_clicked(self, row: int, col: int) -> None:
        if col == 3 and self.issues_table is not None:
            link_cell = self.issues_table.item(row, 3)
            url = link_cell.data(QtCore.Qt.ItemDataRole.UserRole) if link_cell else None
            if url:
                webbrowser.open(str(url))

    def _on_issue_double_click(self, row: int, _col: int) -> None:
        if self.issues_table is not None:
            link_cell = self.issues_table.item(row, 3)
            url = link_cell.data(QtCore.Qt.ItemDataRole.UserRole) if link_cell else None
            if url:
                webbrowser.open(str(url))

    def _copy_report(
        self,
        result: CollectionResult,
        sync_code: str,
        installed_count: int,
        issue_rows: list[tuple[str, str, str, str, str]],
    ) -> None:
        lines = [
            f"Collection: {result.title} (ID: {result.source_id} | App {result.app_id})",
            f"Mate Sync Code: {sync_code}",
            f"Installed: {installed_count}/{len(result.items)}",
        ]
        if issue_rows:
            lines.append("")
            lines.append(f"Issues ({len(issue_rows)}):")
            for name_disp, id_disp, reason, _color, link_url in issue_rows:
                lines.append(f"- {name_disp} [{id_disp}] -> {reason} ({link_url})")
        else:
            lines.append("Status: All mods synced & ready!")
        QtWidgets.QApplication.clipboard().setText("\n".join(lines))
        self.copy_report_btn.setText("✓ Copied!")


class InstallToGameDialog(QtWidgets.QDialog):
    """Unwrap & install existing downloaded mod folders so any Steam game detects them."""

    _finished_sig = QtCore.Signal(object)
    _error_sig = QtCore.Signal(str)
    _progress_sig = QtCore.Signal(str)

    def __init__(
        self,
        parent: QtWidgets.QWidget,
        custom_presets: dict[str, dict],
        initial_source: Path,
        initial_app_id: str = "",
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Fix / Install Existing Mods to Game")
        self.resize(640, 340)
        self._custom_presets = custom_presets
        self._preset_ids: list[str] = []
        self._is_running = False

        self.setStyleSheet(
            """
            QDialog { background-color: #0b0f17; color: #f1f5f9; font-family: "Segoe UI", sans-serif; }
            QFrame#Card { background-color: #131a26; border: 1px solid #1f2b3e; border-radius: 12px; }
            QLabel#Caption { color: #64748b; font-size: 10px; font-weight: 700; letter-spacing: 0.6px; }
            QLineEdit, QComboBox {
                background-color: #0d121b; color: #f1f5f9; border: 1px solid #223047;
                border-radius: 8px; padding: 6px 10px; min-height: 20px; font-size: 12px;
            }
            QComboBox QAbstractItemView {
                background-color: #131a26; color: #f1f5f9; border: 1px solid #223047;
                selection-background-color: #1e3a5f;
            }
            QCheckBox { color: #cbd5e1; font-size: 12px; }
            QPushButton#PriBtn {
                background-color: #2563eb; color: #ffffff; border: none; border-radius: 8px;
                padding: 7px 14px; font-size: 12px; font-weight: 700;
            }
            QPushButton#PriBtn:hover { background-color: #3b82f6; }
            QPushButton#PriBtn:disabled { background-color: #1b2842; color: #64748b; }
            QPushButton#SecBtn {
                background-color: #1a2436; color: #e2e8f0; border: 1px solid #27364f;
                border-radius: 8px; padding: 7px 12px; font-size: 12px; font-weight: 600;
            }
            QPushButton#SecBtn:hover { background-color: #233149; }
            """
        )

        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 14)
        root.setSpacing(12)

        hdr = QtWidgets.QLabel("INSTALL OR FIX EXISTING DOWNLOADED MODS")
        hdr.setObjectName("Caption")
        root.addWidget(hdr)

        desc = QtWidgets.QLabel(
            "Already downloaded numeric Workshop folders (like 1962761540) or dropped wrapped mods "
            "into a game folder? This unwraps and structures them so the game detects every mod."
        )
        desc.setWordWrap(True)
        desc.setStyleSheet("color: #94a3b8; font-size: 12px;")
        root.addWidget(desc)

        card = QtWidgets.QFrame()
        card.setObjectName("Card")
        form = QtWidgets.QFormLayout(card)
        form.setContentsMargins(14, 14, 14, 14)
        form.setSpacing(10)

        src_row = QtWidgets.QHBoxLayout()
        self.src_edit = QtWidgets.QLineEdit(str(initial_source))
        src_btn = QtWidgets.QPushButton("Browse...")
        src_btn.setObjectName("SecBtn")
        src_btn.clicked.connect(self._browse_source)
        src_row.addWidget(self.src_edit, stretch=1)
        src_row.addWidget(src_btn)
        form.addRow("Source Folder:", src_row)

        self.game_combo = QtWidgets.QComboBox()
        choices = [
            (pid, lbl) for pid, lbl in list_preset_choices(custom_presets) if pid != "custom"
        ]
        self._preset_ids = [pid for pid, _ in choices]
        for _pid, lbl in choices:
            self.game_combo.addItem(lbl)
        self.game_combo.currentIndexChanged.connect(self._on_game_changed)
        form.addRow("Target Game:", self.game_combo)

        dst_row = QtWidgets.QHBoxLayout()
        self.dst_edit = QtWidgets.QLineEdit()
        dst_btn = QtWidgets.QPushButton("Browse...")
        dst_btn.setObjectName("SecBtn")
        dst_btn.clicked.connect(self._browse_dest)
        dst_row.addWidget(self.dst_edit, stretch=1)
        dst_row.addWidget(dst_btn)
        form.addRow("Game Mods Folder:", dst_row)

        self.copy_chk = QtWidgets.QCheckBox(
            "Copy files (keeps your original downloads safe; uncheck to move instead)"
        )
        self.copy_chk.setChecked(True)
        form.addRow("", self.copy_chk)

        root.addWidget(card)

        self.status_lbl = QtWidgets.QLabel("Ready.")
        self.status_lbl.setStyleSheet("color: #7dd3fc; font-size: 11px;")
        root.addWidget(self.status_lbl)

        btns = QtWidgets.QHBoxLayout()
        self.run_btn = QtWidgets.QPushButton("⚡ Install / Fix Mods Now")
        self.run_btn.setObjectName("PriBtn")
        self.run_btn.clicked.connect(self._on_run)
        btns.addWidget(self.run_btn)
        btns.addStretch(1)
        close_btn = QtWidgets.QPushButton("Close")
        close_btn.setObjectName("SecBtn")
        close_btn.clicked.connect(self.reject)
        btns.addWidget(close_btn)
        root.addLayout(btns)

        self._progress_sig.connect(self.status_lbl.setText)
        self._finished_sig.connect(self._on_done)
        self._error_sig.connect(self._on_err)

        pick = initial_app_id if initial_app_id in self._preset_ids else (
            "108600" if "108600" in self._preset_ids else ""
        )
        if pick:
            self.game_combo.setCurrentIndex(self._preset_ids.index(pick))
        self._on_game_changed(self.game_combo.currentIndex())
        _apply_dark_titlebar(self)

    def _browse_source(self) -> None:
        chosen = QtWidgets.QFileDialog.getExistingDirectory(
            self, "Select Source Folder Containing Downloaded Mods", self.src_edit.text().strip()
        )
        if chosen:
            self.src_edit.setText(chosen)

    def _browse_dest(self) -> None:
        chosen = QtWidgets.QFileDialog.getExistingDirectory(
            self, "Select Target Game Mods Folder", self.dst_edit.text().strip()
        )
        if chosen:
            self.dst_edit.setText(chosen)

    def _on_game_changed(self, idx: int) -> None:
        if idx < 0 or idx >= len(self._preset_ids):
            return
        pid = self._preset_ids[idx]
        _gname, detected_path, _preset = detect_game_mod_dir(pid, self._custom_presets)
        if detected_path is not None:
            self.dst_edit.setText(str(detected_path))

    def _on_run(self) -> None:
        if self._is_running:
            return
        src = Path(self.src_edit.text().strip())
        dst = Path(self.dst_edit.text().strip())
        if not src.is_dir():
            QtWidgets.QMessageBox.warning(self, "Invalid Source", f"Folder not found:\n{src}")
            return
        if not str(dst).strip():
            QtWidgets.QMessageBox.warning(self, "Missing Target", "Choose a target game mods folder.")
            return

        idx = self.game_combo.currentIndex()
        pid = self._preset_ids[idx] if 0 <= idx < len(self._preset_ids) else ""
        _gname, _dpath, preset = detect_game_mod_dir(pid, self._custom_presets)
        strategy = preset.strategy if preset else ""
        unwrap = preset.unwrap_subdirs if preset else ()
        copy_mode = self.copy_chk.isChecked()

        self._is_running = True
        self.run_btn.setEnabled(False)
        self.status_lbl.setText("Scanning and installing mods...")

        def _worker() -> None:
            try:
                res = install_existing_folder_to_game(
                    src,
                    dst,
                    app_id=pid,
                    strategy=strategy,
                    unwrap_subdirs=unwrap,
                    copy_mode=copy_mode,
                    progress_cb=self._progress_sig.emit,
                )
                self._finished_sig.emit(res)
            except Exception as exc:
                self._error_sig.emit(str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    @QtCore.Slot(object)
    def _on_done(self, res: dict) -> None:
        self._is_running = False
        self.run_btn.setEnabled(True)
        installed = res.get("installed_folders", 0)
        scanned = res.get("scanned", 0)
        skipped = res.get("skipped", 0)
        errors = res.get("errors", [])
        self.status_lbl.setText(
            f"Done! Installed {installed} mod folder(s) from {scanned} source item(s)."
        )
        msg = (
            f"Scanned {scanned} folder(s)\n"
            f"Installed game-ready mod folders: {installed}\n"
            f"Already game-ready (skipped): {skipped}"
        )
        if errors:
            msg += f"\nErrors ({len(errors)}): " + "; ".join(errors[:3])
        box = QtWidgets.QMessageBox(self)
        box.setIcon(QtWidgets.QMessageBox.Icon.Information)
        box.setWindowTitle("Game Mods Installed")
        box.setText(msg)
        open_btn = box.addButton("Open Game Mods Folder", QtWidgets.QMessageBox.ButtonRole.ActionRole)
        box.addButton("OK", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        box.exec()
        if box.clickedButton() == open_btn and os.name == "nt":
            os.startfile(self.dst_edit.text().strip())  # type: ignore[attr-defined]

    @QtCore.Slot(str)
    def _on_err(self, err: str) -> None:
        self._is_running = False
        self.run_btn.setEnabled(True)
        self.status_lbl.setText(f"Error: {err}")
        QtWidgets.QMessageBox.critical(self, "Install Failed", err)


class AddModsDialog(QtWidgets.QDialog):
    """Dark modal dialog to add Workshop mods, collections, IDs, or share codes to a pack."""

    def __init__(self, parent: QtWidgets.QWidget, pack_title: str) -> None:
        super().__init__(parent)
        self.setWindowTitle("Add Mods to Pack")
        self.resize(560, 290)
        self.setStyleSheet(parent.styleSheet())
        _apply_dark_titlebar(self)

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        hdr = QtWidgets.QLabel(f"Add Mods to \"{pack_title}\"")
        hdr.setObjectName("BigTitle")
        layout.addWidget(hdr)

        hint = QtWidgets.QLabel(
            "Paste one or more Steam Workshop URLs, collection URLs, numeric IDs, or a WSYNC1 share code.\n"
            "Duplicate mods already in your queue will be skipped automatically."
        )
        hint.setObjectName("MutedSub")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self.input_edit = QtWidgets.QPlainTextEdit()
        self.input_edit.setObjectName("LogConsole")
        self.input_edit.setPlaceholderText(
            "Example:\n"
            "https://steamcommunity.com/sharedfiles/filedetails/?id=2169435993\n"
            "https://steamcommunity.com/sharedfiles/filedetails/?id=3725160942\n"
            "or paste a friend's WSYNC1:... share code"
        )
        layout.addWidget(self.input_edit, stretch=1)

        btns = QtWidgets.QHBoxLayout()
        btns.setSpacing(8)
        paste_btn = QtWidgets.QPushButton("Paste Clipboard")
        paste_btn.setObjectName("SecondaryBtn")
        paste_btn.clicked.connect(self._on_paste)
        btns.addWidget(paste_btn)
        btns.addStretch(1)

        cancel_btn = QtWidgets.QPushButton("Cancel")
        cancel_btn.setObjectName("SecondaryBtn")
        cancel_btn.clicked.connect(self.reject)
        btns.addWidget(cancel_btn)

        add_btn = QtWidgets.QPushButton("+ Resolve && Add")
        add_btn.setObjectName("PrimaryBtn")
        add_btn.clicked.connect(self.accept)
        btns.addWidget(add_btn)
        layout.addLayout(btns)

    def _on_paste(self) -> None:
        clip = QtWidgets.QApplication.clipboard().text().strip()
        if clip:
            existing = self.input_edit.toPlainText().strip()
            self.input_edit.setPlainText(f"{existing}\n{clip}".strip() if existing else clip)

    def raw_text(self) -> str:
        return self.input_edit.toPlainText().strip()


class CustomizePackDialog(QtWidgets.QDialog):
    """Customize pack name/notes, save locally, copy Discord WSYNC1 code, or export .syncpack."""

    def __init__(
        self,
        parent: QtWidgets.QWidget,
        data_dir: Path,
        pack: CustomModpack,
        checked_items: list[WorkshopItem] | None = None,
    ) -> None:
        super().__init__(parent)
        self.data_dir = Path(data_dir)
        self.base_pack = pack
        self.checked_items = (
            list(checked_items) if checked_items is not None else list(pack.items)
        )
        self.saved_pack: CustomModpack | None = None
        self.did_save = False

        self.setWindowTitle("Customize & Share Modpack")
        self.resize(620, 430)
        self.setStyleSheet(parent.styleSheet())
        _apply_dark_titlebar(self)

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        hdr = QtWidgets.QLabel("Customize & Share Modpack")
        hdr.setObjectName("BigTitle")
        layout.addWidget(hdr)

        sub = QtWidgets.QLabel(
            "Rename your pack, save it to your local Packs menu, or send a compact Discord Share Code "
            "or .syncpack file to friends so everyone downloads the exact same mods."
        )
        sub.setObjectName("MutedSub")
        sub.setWordWrap(True)
        layout.addWidget(sub)

        form = QtWidgets.QFormLayout()
        form.setSpacing(8)

        self.title_edit = QtWidgets.QLineEdit(pack.title)
        self.title_edit.setObjectName("DarkInput")
        self.title_edit.setPlaceholderText("My Custom Server Modpack")
        self.title_edit.textChanged.connect(self._update_preview)
        form.addRow("Pack Name:", self.title_edit)

        self.author_edit = QtWidgets.QLineEdit(pack.author)
        self.author_edit.setObjectName("DarkInput")
        self.author_edit.setPlaceholderText("Optional host or creator name")
        self.author_edit.textChanged.connect(self._update_preview)
        form.addRow("Creator / Host:", self.author_edit)

        self.notes_edit = QtWidgets.QLineEdit(pack.notes)
        self.notes_edit.setObjectName("DarkInput")
        self.notes_edit.setPlaceholderText("Optional note (e.g. 'Build 42 co-op, load order included')")
        self.notes_edit.textChanged.connect(self._update_preview)
        form.addRow("Notes:", self.notes_edit)
        layout.addLayout(form)

        total_cnt = len(pack.items)
        checked_cnt = len(self.checked_items)
        self.checked_only_chk = QtWidgets.QCheckBox(
            f"Include only checked mods ({checked_cnt} of {total_cnt})"
        )
        self.checked_only_chk.setObjectName("DarkCheck")
        self.checked_only_chk.setChecked(0 < checked_cnt < total_cnt)
        self.checked_only_chk.setEnabled(0 < checked_cnt < total_cnt)
        self.checked_only_chk.toggled.connect(self._update_preview)
        layout.addWidget(self.checked_only_chk)

        self.preview_pill = QtWidgets.QLabel("")
        self.preview_pill.setObjectName("InfoBadge")
        layout.addWidget(self.preview_pill)

        code_row = QtWidgets.QHBoxLayout()
        code_row.setSpacing(8)
        code_lbl = QtWidgets.QLabel("Discord Share Code:")
        code_lbl.setObjectName("MutedSub")
        code_row.addWidget(code_lbl)
        self.code_preview = QtWidgets.QLineEdit()
        self.code_preview.setObjectName("DarkInput")
        self.code_preview.setReadOnly(True)
        code_row.addWidget(self.code_preview, stretch=1)
        layout.addLayout(code_row)

        self.status_lbl = QtWidgets.QLabel("")
        self.status_lbl.setObjectName("MutedSub")
        layout.addWidget(self.status_lbl)

        btns = QtWidgets.QHBoxLayout()
        btns.setSpacing(8)

        self.save_btn = QtWidgets.QPushButton("Save to My Packs")
        self.save_btn.setObjectName("PrimaryBtn")
        self.save_btn.clicked.connect(self._on_save_clicked)
        btns.addWidget(self.save_btn)

        self.copy_code_btn = QtWidgets.QPushButton("Copy Discord Share Code")
        self.copy_code_btn.setObjectName("SecondaryBtn")
        self.copy_code_btn.clicked.connect(self._on_copy_code_clicked)
        btns.addWidget(self.copy_code_btn)

        self.export_file_btn = QtWidgets.QPushButton("Export .syncpack File")
        self.export_file_btn.setObjectName("SecondaryBtn")
        self.export_file_btn.clicked.connect(self._on_export_file_clicked)
        btns.addWidget(self.export_file_btn)

        btns.addStretch(1)

        close_btn = QtWidgets.QPushButton("Done")
        close_btn.setObjectName("SecondaryBtn")
        close_btn.clicked.connect(self.accept)
        btns.addWidget(close_btn)
        layout.addLayout(btns)

        self._update_preview()

    def build_pack(self) -> CustomModpack:
        use_checked = self.checked_only_chk.isChecked() and bool(self.checked_items)
        items = list(self.checked_items if use_checked else self.base_pack.items)
        title = self.title_edit.text().strip() or self.base_pack.title or "Custom Modpack"
        pack_id = self.base_pack.pack_id or make_pack_id(title)
        return CustomModpack(
            pack_id=pack_id,
            title=title,
            app_id=self.base_pack.app_id,
            author=self.author_edit.text().strip(),
            notes=self.notes_edit.text().strip(),
            source_id=self.base_pack.source_id,
            updated_at=self.base_pack.updated_at,
            items=items,
        )

    def _update_preview(self) -> None:
        pack = self.build_pack()
        count = len(pack.items)
        if count == 0:
            self.code_preview.setText("")
            self.preview_pill.setText("0 mods selected — check at least 1 mod to share")
            self.copy_code_btn.setEnabled(False)
            self.export_file_btn.setEnabled(False)
            return
        code = encode_share_code(
            pack.title,
            pack.app_id,
            [it.item_id for it in pack.items],
            author=pack.author,
            notes=pack.notes,
            source_id=pack.source_id,
        )
        self.code_preview.setText(code)
        self.code_preview.setCursorPosition(0)
        self.preview_pill.setText(
            f"{count} mods  ·  App {pack.app_id or 'Unknown'}  ·  "
            f"Discord Code: {len(code)} chars (ready to paste anywhere)"
        )
        self.copy_code_btn.setEnabled(True)
        self.export_file_btn.setEnabled(True)

    def _on_save_clicked(self) -> None:
        pack = self.build_pack()
        if not pack.items:
            QtWidgets.QMessageBox.information(
                self, "Empty Pack", "Add or check at least 1 mod before saving."
            )
            return
        save_custom_pack(self.data_dir, pack)
        self.saved_pack = pack
        self.did_save = True
        self.status_lbl.setText(f"Saved '{pack.title}' ({len(pack.items)} mods) to Packs ▾")

    def _on_copy_code_clicked(self) -> None:
        code = self.code_preview.text().strip()
        if not code:
            return
        QtWidgets.QApplication.clipboard().setText(code)
        self.status_lbl.setText(
            f"Copied Discord Share Code ({len(code)} chars) — friends can paste it directly into WorkshopSync!"
        )

    def _on_export_file_clicked(self) -> None:
        pack = self.build_pack()
        if not pack.items:
            return
        safe_name = "".join(c if c.isalnum() or c in " -_" else "_" for c in pack.title).strip()
        default_file = str(Path.home() / "Downloads" / f"{safe_name or 'modpack'}.syncpack")
        chosen, _ = QtWidgets.QFileDialog.getSaveFileName(
            self,
            "Export WorkshopSync Modpack",
            default_file,
            "WorkshopSync Pack (*.syncpack);;JSON Files (*.json)",
        )
        if not chosen:
            return
        if not chosen.lower().endswith(".syncpack"):
            chosen += ".syncpack"
        out = export_syncpack(pack, Path(chosen))
        self.status_lbl.setText(f"Exported {out.name} ({len(pack.items)} mods)")


class UpdateDialog(QtWidgets.QDialog):
    """Dark modal dialog displaying a newer WorkshopSync GitHub release and 1-click updater."""

    _prog_sig = QtCore.Signal(int, int)
    _done_sig = QtCore.Signal(str)
    _err_sig = QtCore.Signal(str)

    def __init__(self, parent: QtWidgets.QWidget, info: UpdateInfo) -> None:
        super().__init__(parent)
        self.info = info
        self._is_downloading = False
        self._cancel_flag = False
        self._prog_sig.connect(self._on_prog)
        self._done_sig.connect(self._on_done)
        self._err_sig.connect(self._on_err)

        self.setWindowTitle(f"WorkshopSync Update Available — v{info.latest_version}")
        self.resize(560, 390)
        self.setStyleSheet(parent.styleSheet())
        _apply_dark_titlebar(self)

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        hdr = QtWidgets.QLabel(f"Update Ready: v{info.current_version} → v{info.latest_version}")
        hdr.setObjectName("BigTitle")
        layout.addWidget(hdr)

        meta_parts = [info.release_name or f"v{info.latest_version}"]
        if info.asset_name and info.asset_size > 0:
            meta_parts.append(f"{info.asset_name} ({format_bytes(info.asset_size)})")
        sub = QtWidgets.QLabel(" · ".join(meta_parts))
        sub.setObjectName("InfoBadge")
        layout.addWidget(sub)

        self.notes_edit = QtWidgets.QPlainTextEdit()
        self.notes_edit.setObjectName("LogConsole")
        self.notes_edit.setReadOnly(True)
        self.notes_edit.setPlainText(
            info.release_notes or "New WorkshopSync release is available on GitHub."
        )
        layout.addWidget(self.notes_edit, stretch=1)

        self.progress_bar = QtWidgets.QProgressBar()
        self.progress_bar.setObjectName("SlimProgress")
        self.progress_bar.setRange(0, 1000)
        self.progress_bar.setValue(0)
        self.progress_bar.setFixedHeight(8)
        self.progress_bar.setTextVisible(False)
        layout.addWidget(self.progress_bar)

        self.status_lbl = QtWidgets.QLabel(
            "Ready to update."
            if info.asset_url
            else "Open GitHub Releases to download the latest build."
        )
        self.status_lbl.setObjectName("MutedSub")
        layout.addWidget(self.status_lbl)

        btns = QtWidgets.QHBoxLayout()
        btns.setSpacing(8)

        self.install_btn: QtWidgets.QPushButton | None = None
        if is_frozen_exe() and info.asset_url.lower().endswith(".exe"):
            self.install_btn = QtWidgets.QPushButton("Download && Install Update")
            self.install_btn.setObjectName("PrimaryBtn")
            self.install_btn.clicked.connect(self._on_download_install_exe)
            btns.addWidget(self.install_btn)
        elif (APP_DIR / ".git").exists():
            self.install_btn = QtWidgets.QPushButton("Update via Git Pull")
            self.install_btn.setObjectName("PrimaryBtn")
            self.install_btn.clicked.connect(self._on_git_pull_clicked)
            btns.addWidget(self.install_btn)
        elif info.asset_url:
            self.install_btn = QtWidgets.QPushButton("Download Latest EXE")
            self.install_btn.setObjectName("PrimaryBtn")
            self.install_btn.clicked.connect(self._on_download_only_clicked)
            btns.addWidget(self.install_btn)

        gh_btn = QtWidgets.QPushButton("Open GitHub Release")
        gh_btn.setObjectName("SecondaryBtn")
        gh_btn.clicked.connect(lambda: webbrowser.open(info.html_url))
        btns.addWidget(gh_btn)

        btns.addStretch(1)
        self.later_btn = QtWidgets.QPushButton("Later")
        self.later_btn.setObjectName("SecondaryBtn")
        self.later_btn.clicked.connect(self._on_later)
        btns.addWidget(self.later_btn)
        layout.addLayout(btns)

    def _on_later(self) -> None:
        self._cancel_flag = True
        self.reject()

    def _start_asset_download(self, dest_dir: Path, mode: str) -> None:
        if self._is_downloading:
            return
        self._is_downloading = True
        self._cancel_flag = False
        if self.install_btn is not None:
            self.install_btn.setEnabled(False)
        self.status_lbl.setText(f"Downloading {self.info.asset_name}...")

        def _worker() -> None:
            try:
                path = download_update_asset(
                    self.info,
                    dest_dir,
                    progress_cb=lambda d, t: self._prog_sig.emit(d, t),
                    cancel_check=lambda: self._cancel_flag,
                )
                self._done_sig.emit(f"{mode}|{path}")
            except Exception as exc:
                self._err_sig.emit(str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_download_install_exe(self) -> None:
        self._start_asset_download(DATA_DIR / "updates", "self_update")

    def _on_download_only_clicked(self) -> None:
        self._start_asset_download(Path.home() / "Downloads", "download_only")

    def _on_git_pull_clicked(self) -> None:
        if self.install_btn is not None:
            self.install_btn.setEnabled(False)
        ok, out = run_git_pull_update(APP_DIR)
        if self.install_btn is not None:
            self.install_btn.setEnabled(True)
        if ok:
            self.progress_bar.setValue(1000)
            self.status_lbl.setText("Source updated! Restart WorkshopSync to run the new version.")
            QtWidgets.QMessageBox.information(
                self,
                "Source Updated",
                f"{out}\n\nPlease restart WorkshopSync to launch the updated version.",
            )
            self.accept()
        else:
            QtWidgets.QMessageBox.warning(
                self,
                "Git Pull Failed",
                f"Could not fast-forward via git pull:\n\n{out}",
            )

    @QtCore.Slot(int, int)
    def _on_prog(self, downloaded: int, total: int) -> None:
        if total > 0:
            pct = max(0, min(1000, int((downloaded / total) * 1000)))
            self.progress_bar.setValue(pct)
            self.status_lbl.setText(
                f"Downloading {self.info.asset_name}: {format_bytes(downloaded)} / {format_bytes(total)}"
            )
        else:
            self.status_lbl.setText(f"Downloading {self.info.asset_name}: {format_bytes(downloaded)}")

    @QtCore.Slot(str)
    def _on_done(self, payload: str) -> None:
        self._is_downloading = False
        mode, path_str = payload.split("|", 1)
        downloaded_path = Path(path_str)
        self.progress_bar.setValue(1000)
        if mode == "self_update":
            self.status_lbl.setText("Applying update and restarting WorkshopSync...")
            try:
                launch_windows_self_update(
                    new_exe=downloaded_path,
                    target_exe=Path(sys.executable),
                    script_dir=DATA_DIR / "updates",
                    wait_pid=os.getpid(),
                )
                self.accept()
                QtCore.QTimer.singleShot(150, QtWidgets.QApplication.quit)
            except Exception as exc:
                self._on_err(f"Could not launch updater script: {exc}")
        else:
            if self.install_btn is not None:
                self.install_btn.setEnabled(True)
            self.status_lbl.setText(f"Saved to {downloaded_path}")
            if os.name == "nt" and downloaded_path.exists():
                subprocess.Popen(["explorer", f"/select,{os.path.normpath(str(downloaded_path))}"])
            self.accept()

    @QtCore.Slot(str)
    def _on_err(self, err: str) -> None:
        self._is_downloading = False
        if self.install_btn is not None:
            self.install_btn.setEnabled(True)
        self.status_lbl.setText(f"Update error: {err}")
        if not self._cancel_flag:
            QtWidgets.QMessageBox.warning(self, "Update Failed", err)


class MainWindow(QtWidgets.QMainWindow):
    """Dark Bento-dashboard GUI for Steam Workshop Downloader."""

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(f"WorkshopSync — {WATERMARK_TEXT}")
        self.resize(1300, 840)
        self.setMinimumSize(1040, 700)
        self.setAcceptDrops(True)

        icon_path = _resource_path("assets/icon.ico")
        if icon_path.is_file():
            self.setWindowIcon(QtGui.QIcon(str(icon_path)))

        self.signals = WorkerSignals()
        self._is_busy = False
        self._current_result: CollectionResult | None = None
        self._loaded_url_key: str = ""
        self._failed_ids: list[str] = []
        self._failed_reasons: dict[str, str] = {}
        self._items_by_id: dict[str, WorkshopItem] = {}
        self._row_by_id: dict[str, int] = {}
        self._status_filter: str = "ALL"
        self._last_scrolled_id: str | None = None
        self._batch_ranges: list[tuple[int, int]] = []
        self._custom_presets: dict[str, dict] = {}
        self._recent_collections: list[dict] = []
        self._saved_packs: list[CustomModpack] = load_saved_packs(DATA_DIR)
        self._active_pack_meta: dict[str, str] = {"pack_id": "", "author": "", "notes": ""}
        self._pending_share_meta: dict[str, str] | None = None
        self._known_download_dirs: list[str] = []
        self._preset_ids: list[str] = []
        self._suggested_preset_path: Path | None = None
        self._suggested_preset_code: str = ""
        self._suggested_preset_layout: str = "clean_name"
        self._latest_update: UpdateInfo | None = None
        self._checking_updates: bool = False
        self._loading_settings = False

        self.runner = SteamCMDRunner(
            steamcmd_dir=STEAMCMD_DIR,
            on_log=self.signals.log_received.emit,
            on_item_status=self.signals.item_status_changed.emit,
            on_progress=self.signals.progress_changed.emit,
            on_telemetry=self.signals.telemetry_received.emit,
        )

        self._connect_signals()
        self._build_ui()
        self._apply_stylesheet()
        self._load_settings()
        self._repopulate_presets()
        self._refresh_controls()
        self._refresh_breakdown()
        _apply_dark_titlebar(self)

        if (
            self.auto_update_chk.isChecked()
            and os.environ.get("QT_QPA_PLATFORM") != "offscreen"
            and not os.environ.get("WORKSHOPSYNC_NO_UPDATE_CHECK")
        ):
            QtCore.QTimer.singleShot(1500, lambda: self._check_updates_async(manual=False))

    def _connect_signals(self) -> None:
        self.signals.status_changed.connect(self._on_status_changed)
        self.signals.log_received.connect(self._append_log)
        self.signals.item_status_changed.connect(self._set_item_status)
        self.signals.progress_changed.connect(self._on_progress_changed)
        self.signals.telemetry_received.connect(self._on_telemetry_received)
        self.signals.fetch_succeeded.connect(self._on_fetch_succeeded)
        self.signals.append_succeeded.connect(self._on_append_succeeded)
        self.signals.download_finished.connect(self._on_download_finished)
        self.signals.worker_failed.connect(self._on_worker_failed)
        self.signals.update_check_finished.connect(self._on_update_check_finished)
        self.signals.update_check_failed.connect(self._on_update_check_failed)

    def dragEnterEvent(self, event: QtGui.QDragEnterEvent) -> None:
        if event.mimeData().hasUrls() or event.mimeData().hasText():
            event.acceptProposedAction()

    def dropEvent(self, event: QtGui.QDropEvent) -> None:
        mime = event.mimeData()
        if self._is_busy:
            return
        if mime.hasUrls():
            for url in mime.urls():
                if url.isLocalFile():
                    local_path = Path(url.toLocalFile())
                    if local_path.suffix.lower() == ".syncpack" and local_path.is_file():
                        self._load_syncpack_file(local_path)
                        return
            text = " ".join(u.toString() for u in mime.urls())
        elif mime.hasText():
            text = mime.text().strip()
        else:
            text = ""
        if text:
            self.url_edit.setText(text.strip())
            self._on_fetch_clicked()

    def _build_ui(self) -> None:
        central = QtWidgets.QWidget()
        central.setObjectName("RootShell")
        self.setCentralWidget(central)

        shell_layout = QtWidgets.QHBoxLayout(central)
        shell_layout.setContentsMargins(0, 0, 0, 0)
        shell_layout.setSpacing(0)

        # 1. Left Icon Rail
        rail = QtWidgets.QFrame()
        rail.setObjectName("LeftRail")
        rail.setFixedWidth(60)
        rail_layout = QtWidgets.QVBoxLayout(rail)
        rail_layout.setContentsMargins(10, 14, 10, 14)
        rail_layout.setSpacing(10)

        brand_badge = QtWidgets.QLabel("OS")
        brand_badge.setObjectName("BrandBadge")
        brand_badge.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        brand_badge.setFixedSize(38, 38)
        brand_badge.setToolTip(f"WorkshopSync — {WATERMARK_TEXT}")
        rail_layout.addWidget(brand_badge, alignment=QtCore.Qt.AlignmentFlag.AlignHCenter)
        rail_layout.addSpacing(8)

        self.nav_dash_btn = QtWidgets.QPushButton("⊞")
        self.nav_dash_btn.setObjectName("RailBtn")
        self.nav_dash_btn.setCheckable(True)
        self.nav_dash_btn.setChecked(True)
        self.nav_dash_btn.setFixedSize(38, 38)
        self.nav_dash_btn.setToolTip("Dashboard")
        self.nav_dash_btn.clicked.connect(lambda: self._switch_page(0))
        rail_layout.addWidget(self.nav_dash_btn, alignment=QtCore.Qt.AlignmentFlag.AlignHCenter)

        self.nav_settings_btn = QtWidgets.QPushButton("⚙")
        self.nav_settings_btn.setObjectName("RailBtn")
        self.nav_settings_btn.setCheckable(True)
        self.nav_settings_btn.setFixedSize(38, 38)
        self.nav_settings_btn.setToolTip("Settings, Presets & Steam Account")
        self.nav_settings_btn.clicked.connect(lambda: self._switch_page(1))
        rail_layout.addWidget(self.nav_settings_btn, alignment=QtCore.Qt.AlignmentFlag.AlignHCenter)

        self.nav_folder_btn = QtWidgets.QPushButton("📁")
        self.nav_folder_btn.setObjectName("RailBtn")
        self.nav_folder_btn.setFixedSize(38, 38)
        self.nav_folder_btn.setToolTip("Open Destination Folder")
        self.nav_folder_btn.clicked.connect(self._on_open_folder_clicked)
        rail_layout.addWidget(self.nav_folder_btn, alignment=QtCore.Qt.AlignmentFlag.AlignHCenter)

        rail_layout.addStretch(1)

        self.nav_coffee_btn = QtWidgets.QPushButton("☕")
        self.nav_coffee_btn.setObjectName("RailSupportBtn")
        self.nav_coffee_btn.setFixedSize(38, 38)
        self.nav_coffee_btn.setToolTip("Support Off-Script Studios — Buy Me a Coffee")
        self.nav_coffee_btn.clicked.connect(lambda: webbrowser.open(BUY_ME_A_COFFEE_URL))
        rail_layout.addWidget(self.nav_coffee_btn, alignment=QtCore.Qt.AlignmentFlag.AlignHCenter)

        bottom_avatar = QtWidgets.QLabel("OS")
        bottom_avatar.setObjectName("RailAvatar")
        bottom_avatar.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        bottom_avatar.setFixedSize(34, 34)
        bottom_avatar.setToolTip(WATERMARK_TEXT)
        rail_layout.addWidget(bottom_avatar, alignment=QtCore.Qt.AlignmentFlag.AlignHCenter)

        shell_layout.addWidget(rail)

        # Main Content Area + Bottom Footer
        content_wrap = QtWidgets.QWidget()
        content_layout = QtWidgets.QVBoxLayout(content_wrap)
        content_layout.setContentsMargins(16, 14, 16, 10)
        content_layout.setSpacing(12)

        # Top Header Bar
        header = QtWidgets.QHBoxLayout()
        header.setSpacing(8)

        filter_pill_box = QtWidgets.QFrame()
        filter_pill_box.setObjectName("SegmentedBar")
        filter_layout = QtWidgets.QHBoxLayout(filter_pill_box)
        filter_layout.setContentsMargins(4, 4, 4, 4)
        filter_layout.setSpacing(2)

        self.filter_buttons: dict[str, QtWidgets.QPushButton] = {}
        for key in ("ALL", "ACTIVE", "DONE", "FAILED"):
            btn = QtWidgets.QPushButton(key)
            btn.setObjectName("SegmentBtn")
            btn.setCheckable(True)
            btn.setChecked(key == "ALL")
            btn.clicked.connect(lambda _checked=False, k=key: self._set_status_filter(k))
            filter_layout.addWidget(btn)
            self.filter_buttons[key] = btn

        header.addWidget(filter_pill_box)

        self.title_label = QtWidgets.QLabel("WorkshopSync")
        self.title_label.setObjectName("AppTitle")
        header.addWidget(self.title_label)
        header.addStretch(1)

        self.status_pill = QtWidgets.QLabel("● Ready")
        self.status_pill.setObjectName("StatusPillIdle")
        header.addWidget(self.status_pill)

        self.update_pill_btn = QtWidgets.QPushButton("")
        self.update_pill_btn.setObjectName("UpdatePillBtn")
        self.update_pill_btn.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.update_pill_btn.setToolTip("A new WorkshopSync update is available — click to install")
        self.update_pill_btn.setVisible(False)
        self.update_pill_btn.clicked.connect(self._on_open_update_dialog)
        header.addWidget(self.update_pill_btn)

        self.layout_combo = QtWidgets.QComboBox()
        self.layout_combo.setObjectName("HeaderCombo")
        self.layout_combo.setToolTip("How downloaded mod folders are named & structured")
        for _code, label in LAYOUT_OPTIONS:
            self.layout_combo.addItem(label)
        self.layout_combo.currentIndexChanged.connect(self._on_layout_changed)
        header.addWidget(self.layout_combo)

        self.open_folder_btn = QtWidgets.QPushButton("Open Folder")
        self.open_folder_btn.setObjectName("GhostBtn")
        self.open_folder_btn.clicked.connect(self._on_open_folder_clicked)
        header.addWidget(self.open_folder_btn)

        self.support_btn = QtWidgets.QPushButton("☕ Support")
        self.support_btn.setObjectName("SupportBtn")
        self.support_btn.setToolTip("Free & open-source — support development on Buy Me a Coffee")
        self.support_btn.clicked.connect(lambda: webbrowser.open(BUY_ME_A_COFFEE_URL))
        header.addWidget(self.support_btn)

        content_layout.addLayout(header)

        # Stacked Pages (0 = Dashboard, 1 = Settings)
        self.pages = QtWidgets.QStackedWidget()
        self.pages.addWidget(self._build_dashboard_page())
        self.pages.addWidget(self._build_settings_page())
        content_layout.addWidget(self.pages, stretch=1)

        # Bottom Watermark / GitHub / Status Footer
        footer = QtWidgets.QHBoxLayout()
        footer.setContentsMargins(2, 2, 2, 0)
        footer.setSpacing(12)
        self.footer_status_label = QtWidgets.QLabel("Ready — SteamCMD autonomous engine")
        self.footer_status_label.setObjectName("FooterMuted")
        footer.addWidget(self.footer_status_label)
        footer.addStretch(1)

        self.version_btn = QtWidgets.QPushButton(f"v{APP_VERSION}")
        self.version_btn.setObjectName("LinkBtn")
        self.version_btn.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.version_btn.setToolTip("Click to check for WorkshopSync updates")
        self.version_btn.clicked.connect(lambda: self._check_updates_async(manual=True))
        footer.addWidget(self.version_btn)

        sep_ver = QtWidgets.QLabel("·")
        sep_ver.setObjectName("FooterMuted")
        footer.addWidget(sep_ver)

        self.github_link_btn = QtWidgets.QPushButton("GitHub")
        self.github_link_btn.setObjectName("LinkBtn")
        self.github_link_btn.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.github_link_btn.setToolTip(GITHUB_URL)
        self.github_link_btn.clicked.connect(lambda: webbrowser.open(GITHUB_URL))
        footer.addWidget(self.github_link_btn)

        sep_lbl = QtWidgets.QLabel("·")
        sep_lbl.setObjectName("FooterMuted")
        footer.addWidget(sep_lbl)

        self.watermark_label = QtWidgets.QLabel(WATERMARK_TEXT)
        self.watermark_label.setObjectName("WatermarkLabel")
        footer.addWidget(self.watermark_label)
        content_layout.addLayout(footer)

        shell_layout.addWidget(content_wrap, stretch=1)

    def _build_dashboard_page(self) -> QtWidgets.QWidget:
        page = QtWidgets.QWidget()
        grid = QtWidgets.QHBoxLayout(page)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(12)

        # Left Main Column (~68%)
        left_col = QtWidgets.QVBoxLayout()
        left_col.setSpacing(12)

        # Control Card
        ctrl_card = QtWidgets.QFrame()
        ctrl_card.setObjectName("BentoCard")
        ctrl_layout = QtWidgets.QVBoxLayout(ctrl_card)
        ctrl_layout.setContentsMargins(14, 12, 14, 12)
        ctrl_layout.setSpacing(8)

        # Row 1: URL + Primary Actions
        row1 = QtWidgets.QHBoxLayout()
        row1.setSpacing(8)
        self.url_edit = QtWidgets.QLineEdit()
        self.url_edit.setObjectName("DarkInput")
        self.url_edit.setMinimumWidth(240)
        self.url_edit.setPlaceholderText(
            "Paste Steam Workshop URL, mod IDs, or WSYNC1:... share code (or drop a .syncpack file)"
        )
        self.url_edit.returnPressed.connect(self._on_fetch_clicked)
        row1.addWidget(self.url_edit, stretch=1)

        self.paste_btn = QtWidgets.QPushButton("Paste")
        self.paste_btn.setObjectName("SecondaryBtn")
        self.paste_btn.clicked.connect(self._on_paste_clicked)
        row1.addWidget(self.paste_btn)

        self.packs_btn = QtWidgets.QPushButton("Packs ▾")
        self.packs_btn.setObjectName("SecondaryBtn")
        self.packs_btn.setToolTip(
            "Open Saved Custom Packs, import a .syncpack file, or reload Recent Collections"
        )
        self.packs_btn.clicked.connect(self._on_packs_clicked)
        row1.addWidget(self.packs_btn)

        self.fetch_btn = QtWidgets.QPushButton("Fetch Info")
        self.fetch_btn.setObjectName("SecondaryBtn")
        self.fetch_btn.clicked.connect(self._on_fetch_clicked)
        row1.addWidget(self.fetch_btn)

        self.download_btn = QtWidgets.QPushButton("Download All")
        self.download_btn.setObjectName("PrimaryBtn")
        self.download_btn.clicked.connect(self._on_download_clicked)
        row1.addWidget(self.download_btn)

        self.stop_btn = QtWidgets.QPushButton("Stop")
        self.stop_btn.setObjectName("DangerBtn")
        self.stop_btn.clicked.connect(self._on_stop_clicked)
        row1.addWidget(self.stop_btn)

        self.retry_btn = QtWidgets.QPushButton("Retry Failed")
        self.retry_btn.setObjectName("SecondaryBtn")
        self.retry_btn.clicked.connect(self._on_retry_clicked)
        row1.addWidget(self.retry_btn)

        ctrl_layout.addLayout(row1)

        # Row 2: Game Preset + Destination + Browse + Save Preset + Skip existing
        row2 = QtWidgets.QHBoxLayout()
        row2.setSpacing(8)

        self.preset_combo = QtWidgets.QComboBox()
        self.preset_combo.setObjectName("HeaderCombo")
        self.preset_combo.setMinimumWidth(185)
        self.preset_combo.setToolTip("Auto-detect mod folder for supported games")
        self.preset_combo.currentIndexChanged.connect(self._on_preset_selected)
        row2.addWidget(self.preset_combo)

        self.dest_edit = QtWidgets.QLineEdit()
        self.dest_edit.setObjectName("DarkInput")
        self.dest_edit.setMinimumWidth(220)
        self.dest_edit.setPlaceholderText("Destination folder for downloaded mods...")
        row2.addWidget(self.dest_edit, stretch=1)

        self.browse_btn = QtWidgets.QPushButton("Browse...")
        self.browse_btn.setObjectName("SecondaryBtn")
        self.browse_btn.clicked.connect(self._on_browse_clicked)
        row2.addWidget(self.browse_btn)

        self.save_preset_btn = QtWidgets.QPushButton("+ Save Preset")
        self.save_preset_btn.setObjectName("SecondaryBtn")
        self.save_preset_btn.setToolTip("Save this folder as a reusable 1-click preset for any game")
        self.save_preset_btn.clicked.connect(self._on_save_preset_clicked)
        row2.addWidget(self.save_preset_btn)

        self.fix_folder_btn = QtWidgets.QPushButton("Fix / Install Folder")
        self.fix_folder_btn.setObjectName("SecondaryBtn")
        self.fix_folder_btn.setToolTip(
            "Unwrap or copy already-downloaded Workshop folders into a game's mods folder"
        )
        self.fix_folder_btn.clicked.connect(self._on_fix_folder_clicked)
        row2.addWidget(self.fix_folder_btn)

        self.skip_chk = QtWidgets.QCheckBox("Skip existing")
        self.skip_chk.setObjectName("DarkCheck")
        self.skip_chk.setChecked(True)
        self.skip_chk.toggled.connect(self._save_settings)
        row2.addWidget(self.skip_chk)

        ctrl_layout.addLayout(row2)

        # Row 3: Collection Summary Strip + 1-Click Auto-Match Pill
        row3 = QtWidgets.QHBoxLayout()
        row3.setSpacing(8)
        self.collection_badge = QtWidgets.QLabel("No collection loaded — paste a link above or drag & drop from browser")
        self.collection_badge.setObjectName("InfoBadge")
        row3.addWidget(self.collection_badge, stretch=1)

        self.auto_preset_btn = QtWidgets.QPushButton("")
        self.auto_preset_btn.setObjectName("AutoPresetBtn")
        self.auto_preset_btn.setVisible(False)
        self.auto_preset_btn.clicked.connect(self._on_apply_suggested_preset)
        row3.addWidget(self.auto_preset_btn)
        ctrl_layout.addLayout(row3)

        left_col.addWidget(ctrl_card)

        # Telemetry Row (2 Bento chart cards)
        charts_row = QtWidgets.QHBoxLayout()
        charts_row.setSpacing(12)

        # Card A: Live Download Speed
        speed_card = QtWidgets.QFrame()
        speed_card.setObjectName("BentoCard")
        speed_layout = QtWidgets.QVBoxLayout(speed_card)
        speed_layout.setContentsMargins(14, 12, 14, 10)
        speed_layout.setSpacing(4)

        speed_hdr = QtWidgets.QHBoxLayout()
        lbl_speed_cap = QtWidgets.QLabel("LIVE DOWNLOAD SPEED")
        lbl_speed_cap.setObjectName("CardCaption")
        speed_hdr.addWidget(lbl_speed_cap)
        speed_hdr.addStretch(1)
        self.speed_badge = QtWidgets.QLabel("IDLE")
        self.speed_badge.setObjectName("DeltaPillNeutral")
        speed_hdr.addWidget(self.speed_badge)
        speed_layout.addLayout(speed_hdr)

        speed_val_row = QtWidgets.QHBoxLayout()
        self.speed_value_label = QtWidgets.QLabel("0.0 MB/s")
        self.speed_value_label.setObjectName("BigMetric")
        speed_val_row.addWidget(self.speed_value_label)
        speed_val_row.addSpacing(8)
        self.speed_sub_label = QtWidgets.QLabel("waiting for download")
        self.speed_sub_label.setObjectName("MetricSub")
        speed_val_row.addWidget(self.speed_sub_label)
        speed_val_row.addStretch(1)
        speed_layout.addLayout(speed_val_row)

        self.speed_chart = SpeedAreaChart()
        speed_layout.addWidget(self.speed_chart)
        charts_row.addWidget(speed_card, stretch=1)

        # Card B: Collection Progress
        prog_card = QtWidgets.QFrame()
        prog_card.setObjectName("BentoCard")
        prog_layout = QtWidgets.QVBoxLayout(prog_card)
        prog_layout.setContentsMargins(14, 12, 14, 10)
        prog_layout.setSpacing(4)

        prog_hdr = QtWidgets.QHBoxLayout()
        lbl_prog_cap = QtWidgets.QLabel("COLLECTION PROGRESS")
        lbl_prog_cap.setObjectName("CardCaption")
        prog_hdr.addWidget(lbl_prog_cap)
        prog_hdr.addStretch(1)
        self.prog_pct_badge = QtWidgets.QLabel("0%")
        self.prog_pct_badge.setObjectName("DeltaPillGreen")
        prog_hdr.addWidget(self.prog_pct_badge)
        prog_layout.addLayout(prog_hdr)

        prog_val_row = QtWidgets.QHBoxLayout()
        self.prog_value_label = QtWidgets.QLabel("0 / 0")
        self.prog_value_label.setObjectName("BigMetric")
        prog_val_row.addWidget(self.prog_value_label)
        prog_val_row.addSpacing(8)
        self.prog_sub_label = QtWidgets.QLabel("mods ready")
        self.prog_sub_label.setObjectName("MetricSub")
        prog_val_row.addWidget(self.prog_sub_label)
        prog_val_row.addStretch(1)
        prog_layout.addLayout(prog_val_row)

        self.batch_chart = BatchPillBarChart()
        prog_layout.addWidget(self.batch_chart)
        charts_row.addWidget(prog_card, stretch=1)

        left_col.addLayout(charts_row)

        # Bottom Wide Card: Mods Queue Table
        table_card = QtWidgets.QFrame()
        table_card.setObjectName("BentoCard")
        table_layout = QtWidgets.QVBoxLayout(table_card)
        table_layout.setContentsMargins(14, 12, 14, 12)
        table_layout.setSpacing(8)

        table_hdr = QtWidgets.QHBoxLayout()
        table_hdr.setSpacing(6)
        lbl_queue_cap = QtWidgets.QLabel("MODS QUEUE")
        lbl_queue_cap.setObjectName("CardCaption")
        table_hdr.addWidget(lbl_queue_cap)
        table_hdr.addSpacing(6)

        self.search_edit = QtWidgets.QLineEdit()
        self.search_edit.setObjectName("SearchInput")
        self.search_edit.setPlaceholderText("Filter mod or ID...")
        self.search_edit.setFixedWidth(160)
        self.search_edit.textChanged.connect(self._apply_table_filter)
        table_hdr.addWidget(self.search_edit)

        self.sel_all_btn = QtWidgets.QPushButton("All")
        self.sel_all_btn.setObjectName("GhostBtnSmall")
        self.sel_all_btn.clicked.connect(lambda: self._bulk_select("all"))
        table_hdr.addWidget(self.sel_all_btn)

        self.sel_none_btn = QtWidgets.QPushButton("None")
        self.sel_none_btn.setObjectName("GhostBtnSmall")
        self.sel_none_btn.clicked.connect(lambda: self._bulk_select("none"))
        table_hdr.addWidget(self.sel_none_btn)

        self.sel_updates_btn = QtWidgets.QPushButton("Pending/Updates")
        self.sel_updates_btn.setObjectName("GhostBtnSmall")
        self.sel_updates_btn.clicked.connect(lambda: self._bulk_select("updates"))
        table_hdr.addWidget(self.sel_updates_btn)

        self.add_mods_btn = QtWidgets.QPushButton("+ Add Mods")
        self.add_mods_btn.setObjectName("GhostBtnSmall")
        self.add_mods_btn.setToolTip(
            "Add individual mods, collections, or share codes into the current pack"
        )
        self.add_mods_btn.clicked.connect(self._on_add_mods_clicked)
        table_hdr.addWidget(self.add_mods_btn)

        self.customize_share_btn = QtWidgets.QPushButton("Customize && Share")
        self.customize_share_btn.setObjectName("GhostBtnSmall")
        self.customize_share_btn.setToolTip(
            "Rename pack, save locally, copy a WSYNC1 Discord Share Code, or export a .syncpack file"
        )
        self.customize_share_btn.clicked.connect(self._on_customize_share_clicked)
        table_hdr.addWidget(self.customize_share_btn)

        self.export_list_btn = QtWidgets.QPushButton("Export List")
        self.export_list_btn.setObjectName("GhostBtnSmall")
        self.export_list_btn.setToolTip("Copy mod names & WorkshopItems=... IDs to clipboard")
        self.export_list_btn.clicked.connect(self._on_export_list)
        table_hdr.addWidget(self.export_list_btn)

        self.verify_sync_btn = QtWidgets.QPushButton("Verify && Sync")
        self.verify_sync_btn.setObjectName("GhostBtnSmall")
        self.verify_sync_btn.setToolTip(
            "Check which mods are missing/failed/outdated & generate a Mate Sync Code"
        )
        self.verify_sync_btn.clicked.connect(self._on_verify_sync_clicked)
        table_hdr.addWidget(self.verify_sync_btn)

        table_hdr.addStretch(1)

        self.queue_summary_label = QtWidgets.QLabel("0 mods")
        self.queue_summary_label.setObjectName("MetricSub")
        table_hdr.addWidget(self.queue_summary_label)
        table_layout.addLayout(table_hdr)

        self.overall_progress = QtWidgets.QProgressBar()
        self.overall_progress.setObjectName("SlimProgress")
        self.overall_progress.setRange(0, 1000)
        self.overall_progress.setValue(0)
        self.overall_progress.setTextVisible(False)
        self.overall_progress.setFixedHeight(6)
        table_layout.addWidget(self.overall_progress)

        self.mods_table = QtWidgets.QTableWidget(0, 7)
        self.mods_table.setObjectName("ModsTable")
        self.mods_table.setHorizontalHeaderLabels(
            ["", "#", "Workshop ID", "Mod Name", "Size", "Status", "Open"]
        )
        self.mods_table.verticalHeader().setVisible(False)
        self.mods_table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.mods_table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.mods_table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.mods_table.setShowGrid(False)
        self.mods_table.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        self.mods_table.customContextMenuRequested.connect(self._on_table_context_menu)
        self.mods_table.cellClicked.connect(self._on_table_cell_clicked)
        self.mods_table.cellDoubleClicked.connect(self._on_table_double_click)
        self.mods_table.itemChanged.connect(self._on_table_item_changed)

        hdr_view = self.mods_table.horizontalHeader()
        hdr_view.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Fixed)
        hdr_view.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.Fixed)
        hdr_view.setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.Fixed)
        hdr_view.setSectionResizeMode(3, QtWidgets.QHeaderView.ResizeMode.Stretch)
        hdr_view.setSectionResizeMode(4, QtWidgets.QHeaderView.ResizeMode.Fixed)
        hdr_view.setSectionResizeMode(5, QtWidgets.QHeaderView.ResizeMode.Fixed)
        hdr_view.setSectionResizeMode(6, QtWidgets.QHeaderView.ResizeMode.Fixed)
        self.mods_table.setColumnWidth(0, 34)
        self.mods_table.setColumnWidth(1, 40)
        self.mods_table.setColumnWidth(2, 102)
        self.mods_table.setColumnWidth(4, 80)
        self.mods_table.setColumnWidth(5, 225)
        self.mods_table.setColumnWidth(6, 48)

        table_layout.addWidget(self.mods_table, stretch=1)
        left_col.addWidget(table_card, stretch=1)

        grid.addLayout(left_col, stretch=68)

        # Right Column (~32%)
        right_col = QtWidgets.QVBoxLayout()
        right_col.setSpacing(12)

        # Top Right Card: Active Download
        active_card = QtWidgets.QFrame()
        active_card.setObjectName("BentoCard")
        active_layout = QtWidgets.QVBoxLayout(active_card)
        active_layout.setContentsMargins(14, 12, 14, 12)
        active_layout.setSpacing(8)

        active_hdr = QtWidgets.QHBoxLayout()
        lbl_active_cap = QtWidgets.QLabel("ACTIVE DOWNLOAD")
        lbl_active_cap.setObjectName("CardCaption")
        active_hdr.addWidget(lbl_active_cap)
        active_hdr.addStretch(1)
        self.active_batch_pill = QtWidgets.QLabel("Batch —")
        self.active_batch_pill.setObjectName("DeltaPillNeutral")
        active_hdr.addWidget(self.active_batch_pill)
        active_layout.addLayout(active_hdr)

        self.active_collection_label = QtWidgets.QLabel("Collection: —")
        self.active_collection_label.setObjectName("ActiveStat")
        self.active_collection_label.setWordWrap(True)
        active_layout.addWidget(self.active_collection_label)

        self.active_title_label = QtWidgets.QLabel("No active download")
        self.active_title_label.setObjectName("ActiveTitle")
        self.active_title_label.setWordWrap(True)
        active_layout.addWidget(self.active_title_label)

        self.active_meta_label = QtWidgets.QLabel("ID: —   ·   Elapsed: 0s")
        self.active_meta_label.setObjectName("MetricSub")
        active_layout.addWidget(self.active_meta_label)

        self.active_progress = QtWidgets.QProgressBar()
        self.active_progress.setObjectName("ActiveProgress")
        self.active_progress.setRange(0, 100)
        self.active_progress.setValue(0)
        self.active_progress.setTextVisible(False)
        self.active_progress.setFixedHeight(8)
        active_layout.addWidget(self.active_progress)

        active_stats_row = QtWidgets.QHBoxLayout()
        self.active_bytes_label = QtWidgets.QLabel("0 B / —")
        self.active_bytes_label.setObjectName("ActiveStat")
        active_stats_row.addWidget(self.active_bytes_label)
        active_stats_row.addStretch(1)
        self.session_volume_label = QtWidgets.QLabel("Session: 0 B")
        self.session_volume_label.setObjectName("MetricSub")
        active_stats_row.addWidget(self.session_volume_label)
        active_layout.addLayout(active_stats_row)

        right_col.addWidget(active_card)

        # Bottom Right Card: LIVESTREAM | BREAKDOWN Tabbed Card
        side_card = QtWidgets.QFrame()
        side_card.setObjectName("BentoCard")
        side_layout = QtWidgets.QVBoxLayout(side_card)
        side_layout.setContentsMargins(14, 12, 14, 12)
        side_layout.setSpacing(10)

        tab_bar = QtWidgets.QFrame()
        tab_bar.setObjectName("SegmentedBar")
        tab_bar_layout = QtWidgets.QHBoxLayout(tab_bar)
        tab_bar_layout.setContentsMargins(3, 3, 3, 3)
        tab_bar_layout.setSpacing(2)

        self.tab_livestream_btn = QtWidgets.QPushButton("LIVESTREAM")
        self.tab_livestream_btn.setObjectName("SegmentBtn")
        self.tab_livestream_btn.setCheckable(True)
        self.tab_livestream_btn.setChecked(True)
        self.tab_livestream_btn.clicked.connect(lambda: self._switch_side_tab(0))
        tab_bar_layout.addWidget(self.tab_livestream_btn, stretch=1)

        self.tab_breakdown_btn = QtWidgets.QPushButton("BREAKDOWN")
        self.tab_breakdown_btn.setObjectName("SegmentBtn")
        self.tab_breakdown_btn.setCheckable(True)
        self.tab_breakdown_btn.clicked.connect(lambda: self._switch_side_tab(1))
        tab_bar_layout.addWidget(self.tab_breakdown_btn, stretch=1)

        side_layout.addWidget(tab_bar)

        self.side_stack = QtWidgets.QStackedWidget()

        # Tab 0: LIVESTREAM (live SteamCMD log)
        live_widget = QtWidgets.QWidget()
        live_layout = QtWidgets.QVBoxLayout(live_widget)
        live_layout.setContentsMargins(0, 0, 0, 0)
        live_layout.setSpacing(6)

        self.log_console = QtWidgets.QPlainTextEdit()
        self.log_console.setObjectName("LogConsole")
        self.log_console.setReadOnly(True)
        self.log_console.setMaximumBlockCount(1500)
        self.log_console.setPlaceholderText("Live SteamCMD stream will appear here...")
        live_layout.addWidget(self.log_console, stretch=1)

        live_actions = QtWidgets.QHBoxLayout()
        clear_log_btn = QtWidgets.QPushButton("Clear Log")
        clear_log_btn.setObjectName("GhostBtnSmall")
        clear_log_btn.clicked.connect(self.log_console.clear)
        live_actions.addStretch(1)
        live_actions.addWidget(clear_log_btn)
        live_layout.addLayout(live_actions)

        self.side_stack.addWidget(live_widget)

        # Tab 1: BREAKDOWN
        bd_widget = QtWidgets.QWidget()
        bd_layout = QtWidgets.QVBoxLayout(bd_widget)
        bd_layout.setContentsMargins(2, 2, 2, 2)
        bd_layout.setSpacing(0)

        self.breakdown_values: dict[str, QtWidgets.QLabel] = {}
        breakdown_rows = [
            ("total", "Total Mods", "#f1f5f9"),
            ("downloaded", "Installed / Done", "#34d399"),
            ("updates", "Updates Available", "#fbbf24"),
            ("active", "Active", "#38bdf8"),
            ("queued", "Queued", "#94a3b8"),
            ("retrying", "Retrying", "#fbbf24"),
            ("failed", "Failed", "#fb7185"),
            ("app_id", "Steam App ID", "#7dd3fc"),
            ("batch", "Batch Progress", "#cbd5e1"),
        ]
        for key, label_text, color in breakdown_rows:
            row_frame = QtWidgets.QFrame()
            row_frame.setObjectName("BreakdownRow")
            r_layout = QtWidgets.QHBoxLayout(row_frame)
            r_layout.setContentsMargins(6, 9, 6, 9)
            name_lbl = QtWidgets.QLabel(label_text)
            name_lbl.setObjectName("BreakdownKey")
            val_lbl = QtWidgets.QLabel("0")
            val_lbl.setStyleSheet(
                f"color: {color}; font-weight: 600; font-size: 12px; background: transparent;"
            )
            r_layout.addWidget(name_lbl)
            r_layout.addStretch(1)
            r_layout.addWidget(val_lbl)
            bd_layout.addWidget(row_frame)
            self.breakdown_values[key] = val_lbl
        bd_layout.addStretch(1)

        self.side_stack.addWidget(bd_widget)
        side_layout.addWidget(self.side_stack, stretch=1)

        right_col.addWidget(side_card, stretch=1)
        grid.addLayout(right_col, stretch=32)

        return page

    def _build_settings_page(self) -> QtWidgets.QWidget:
        page = QtWidgets.QWidget()
        outer = QtWidgets.QVBoxLayout(page)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(12)

        # Card 1: Engine Settings
        eng_card = QtWidgets.QFrame()
        eng_card.setObjectName("BentoCard")
        eng_layout = QtWidgets.QFormLayout(eng_card)
        eng_layout.setContentsMargins(18, 16, 18, 16)
        eng_layout.setSpacing(12)

        hdr1 = QtWidgets.QLabel("DOWNLOAD ENGINE & QOL SETTINGS")
        hdr1.setObjectName("CardCaption")
        eng_layout.addRow(hdr1)

        self.batch_spin = QtWidgets.QSpinBox()
        self.batch_spin.setObjectName("DarkSpin")
        self.batch_spin.setRange(5, 100)
        self.batch_spin.setSingleStep(5)
        self.batch_spin.setValue(25)
        self.batch_spin.setFixedWidth(120)
        self.batch_spin.valueChanged.connect(self._save_settings)
        eng_layout.addRow(self._make_form_label("Mods per SteamCMD batch:"), self.batch_spin)

        self.retries_spin = QtWidgets.QSpinBox()
        self.retries_spin.setObjectName("DarkSpin")
        self.retries_spin.setRange(1, 10)
        self.retries_spin.setValue(3)
        self.retries_spin.setFixedWidth(120)
        self.retries_spin.valueChanged.connect(self._save_settings)
        eng_layout.addRow(self._make_form_label("Automatic retry attempts:"), self.retries_spin)

        self.sound_chk = QtWidgets.QCheckBox("Play subtle notification sound when collection finishes")
        self.sound_chk.setObjectName("DarkCheck")
        self.sound_chk.setChecked(True)
        self.sound_chk.toggled.connect(self._save_settings)
        eng_layout.addRow(self.sound_chk)

        self.auto_setup_chk = QtWidgets.QCheckBox(
            "Auto-configure detected game mods folder & Game-Ready layout on fetch"
        )
        self.auto_setup_chk.setObjectName("DarkCheck")
        self.auto_setup_chk.setChecked(True)
        self.auto_setup_chk.toggled.connect(self._save_settings)
        eng_layout.addRow(self.auto_setup_chk)

        self.auto_update_chk = QtWidgets.QCheckBox(
            "Automatically check for WorkshopSync updates on launch"
        )
        self.auto_update_chk.setObjectName("DarkCheck")
        self.auto_update_chk.setChecked(True)
        self.auto_update_chk.toggled.connect(self._save_settings)
        eng_layout.addRow(self.auto_update_chk)

        self.steam_api_key_edit = QtWidgets.QLineEdit()
        self.steam_api_key_edit.setObjectName("DarkInput")
        self.steam_api_key_edit.setEchoMode(QtWidgets.QLineEdit.EchoMode.Password)
        self.steam_api_key_edit.setFixedWidth(320)
        self.steam_api_key_edit.setPlaceholderText(
            "Optional (steamcommunity.com/dev/apikey) — resolves deps on 100+ mod packs"
        )
        self.steam_api_key_edit.editingFinished.connect(self._save_settings)
        eng_layout.addRow(self._make_form_label("Steam Web API Key (optional):"), self.steam_api_key_edit)

        outer.addWidget(eng_card)

        # Card 2: Optional Steam Account
        acc_card = QtWidgets.QFrame()
        acc_card.setObjectName("BentoCard")
        acc_layout = QtWidgets.QFormLayout(acc_card)
        acc_layout.setContentsMargins(18, 16, 18, 16)
        acc_layout.setSpacing(12)

        hdr2 = QtWidgets.QLabel("OPTIONAL STEAM ACCOUNT LOGIN")
        hdr2.setObjectName("CardCaption")
        acc_layout.addRow(hdr2)

        self.use_login_chk = QtWidgets.QCheckBox(
            "Use Steam Account instead of anonymous login (only needed for games blocking anonymous downloads)"
        )
        self.use_login_chk.setObjectName("DarkCheck")
        self.use_login_chk.toggled.connect(self._refresh_controls)
        acc_layout.addRow(self.use_login_chk)

        self.username_edit = QtWidgets.QLineEdit()
        self.username_edit.setObjectName("DarkInput")
        self.username_edit.setPlaceholderText("Steam username (never required for Project Zomboid)")
        self.username_edit.setFixedWidth(320)
        acc_layout.addRow(self._make_form_label("Steam Username:"), self.username_edit)

        self.password_edit = QtWidgets.QLineEdit()
        self.password_edit.setObjectName("DarkInput")
        self.password_edit.setEchoMode(QtWidgets.QLineEdit.EchoMode.Password)
        self.password_edit.setPlaceholderText("Steam password (never saved to disk)")
        self.password_edit.setFixedWidth(320)
        acc_layout.addRow(self._make_form_label("Password:"), self.password_edit)

        outer.addWidget(acc_card)

        # Card 3: Free & Open-Source + SteamCMD Runtime
        support_card = QtWidgets.QFrame()
        support_card.setObjectName("BentoCard")
        support_layout = QtWidgets.QVBoxLayout(support_card)
        support_layout.setContentsMargins(18, 16, 18, 16)
        support_layout.setSpacing(10)

        hdr3 = QtWidgets.QLabel("FREE & OPEN-SOURCE — OFF-SCRIPT STUDIOS")
        hdr3.setObjectName("CardCaption")
        support_layout.addWidget(hdr3)

        about_lbl = QtWidgets.QLabel(
            "This tool is 100% free and open-source to make bulk Steam Workshop downloading effortless. "
            "If it saved you time managing modpacks, consider supporting future updates!"
        )
        about_lbl.setWordWrap(True)
        about_lbl.setStyleSheet("color: #cbd5e1; font-size: 12px; background: transparent;")
        support_layout.addWidget(about_lbl)

        self.steamcmd_path_label = QtWidgets.QLabel(
            f"Version: v{APP_VERSION}  ·  SteamCMD Location: {STEAMCMD_DIR}"
        )
        self.steamcmd_path_label.setObjectName("MetricSub")
        support_layout.addWidget(self.steamcmd_path_label)

        diag_btns = QtWidgets.QHBoxLayout()
        coffee_btn = QtWidgets.QPushButton("☕ Buy Me a Coffee")
        coffee_btn.setObjectName("SupportBtn")
        coffee_btn.clicked.connect(lambda: webbrowser.open(BUY_ME_A_COFFEE_URL))
        diag_btns.addWidget(coffee_btn)

        self.check_update_btn = QtWidgets.QPushButton("Check for Updates")
        self.check_update_btn.setObjectName("SecondaryBtn")
        self.check_update_btn.clicked.connect(lambda: self._check_updates_async(manual=True))
        diag_btns.addWidget(self.check_update_btn)

        gh_btn = QtWidgets.QPushButton("GitHub Repository")
        gh_btn.setObjectName("SecondaryBtn")
        gh_btn.clicked.connect(lambda: webbrowser.open(GITHUB_URL))
        diag_btns.addWidget(gh_btn)

        open_logs_btn = QtWidgets.QPushButton("Open SteamCMD Logs")
        open_logs_btn.setObjectName("SecondaryBtn")
        open_logs_btn.clicked.connect(self._open_steamcmd_logs)
        diag_btns.addWidget(open_logs_btn)

        back_btn = QtWidgets.QPushButton("Back to Dashboard")
        back_btn.setObjectName("PrimaryBtn")
        back_btn.clicked.connect(lambda: self._switch_page(0))
        diag_btns.addWidget(back_btn)
        diag_btns.addStretch(1)
        support_layout.addLayout(diag_btns)

        outer.addWidget(support_card)
        outer.addStretch(1)
        return page

    @staticmethod
    def _make_form_label(text: str) -> QtWidgets.QLabel:
        lbl = QtWidgets.QLabel(text)
        lbl.setStyleSheet("color: #cbd5e1; font-size: 12px; background: transparent;")
        return lbl

    def _apply_stylesheet(self) -> None:
        self.setStyleSheet(
            """
            QWidget#RootShell {
                background-color: #0b0f17;
                color: #f1f5f9;
                font-family: "Segoe UI", sans-serif;
            }
            QFrame#LeftRail {
                background-color: #0f1520;
                border-right: 1px solid #1b2537;
            }
            QLabel#BrandBadge {
                background-color: #1d4ed8;
                color: #ffffff;
                border-radius: 10px;
                font-weight: 700;
                font-size: 13px;
            }
            QLabel#RailAvatar {
                background-color: #162032;
                color: #7dd3fc;
                border: 1px solid #26354d;
                border-radius: 17px;
                font-weight: 700;
                font-size: 11px;
            }
            QPushButton#RailBtn {
                background-color: transparent;
                color: #64748b;
                border: 1px solid transparent;
                border-radius: 10px;
                font-size: 16px;
            }
            QPushButton#RailBtn:hover {
                background-color: #172030;
                color: #cbd5e1;
            }
            QPushButton#RailBtn:checked {
                background-color: #18253a;
                color: #38bdf8;
                border: 1px solid #263a57;
            }
            QPushButton#RailSupportBtn {
                background-color: rgba(245, 158, 11, 0.12);
                color: #fbbf24;
                border: 1px solid rgba(245, 158, 11, 0.28);
                border-radius: 10px;
                font-size: 15px;
            }
            QPushButton#RailSupportBtn:hover {
                background-color: rgba(245, 158, 11, 0.24);
            }
            QLabel#AppTitle {
                color: #f1f5f9;
                font-size: 14px;
                font-weight: 700;
                padding-left: 4px;
            }
            QFrame#SegmentedBar {
                background-color: #0f1520;
                border: 1px solid #1e293b;
                border-radius: 9px;
            }
            QPushButton#SegmentBtn {
                background-color: transparent;
                color: #94a3b8;
                border: none;
                border-radius: 6px;
                padding: 5px 12px;
                font-size: 11px;
                font-weight: 600;
            }
            QPushButton#SegmentBtn:hover {
                color: #e2e8f0;
            }
            QPushButton#SegmentBtn:checked {
                background-color: #1e2b40;
                color: #38bdf8;
            }
            QLabel#StatusPillIdle {
                background-color: #131c2b;
                color: #94a3b8;
                border: 1px solid #223047;
                border-radius: 12px;
                padding: 4px 12px;
                font-size: 11px;
                font-weight: 600;
            }
            QLabel#StatusPillActive {
                background-color: rgba(56, 189, 248, 0.14);
                color: #7dd3fc;
                border: 1px solid rgba(56, 189, 248, 0.35);
                border-radius: 12px;
                padding: 4px 12px;
                font-size: 11px;
                font-weight: 600;
            }
            QLabel#StatusPillDone {
                background-color: rgba(52, 211, 153, 0.14);
                color: #6ee7b7;
                border: 1px solid rgba(52, 211, 153, 0.35);
                border-radius: 12px;
                padding: 4px 12px;
                font-size: 11px;
                font-weight: 600;
            }
            QLabel#StatusPillError {
                background-color: rgba(251, 113, 133, 0.14);
                color: #fda4af;
                border: 1px solid rgba(251, 113, 133, 0.35);
                border-radius: 12px;
                padding: 4px 12px;
                font-size: 11px;
                font-weight: 600;
            }
            QFrame#BentoCard {
                background-color: #131a26;
                border: 1px solid #1f2b3e;
                border-radius: 14px;
            }
            QLabel#CardCaption {
                color: #64748b;
                font-size: 10px;
                font-weight: 700;
                letter-spacing: 0.7px;
                background: transparent;
            }
            QLabel#BigMetric {
                color: #f8fafc;
                font-size: 24px;
                font-weight: 700;
                background: transparent;
            }
            QLabel#MetricSub {
                color: #94a3b8;
                font-size: 11px;
                background: transparent;
            }
            QLabel#ActiveTitle {
                color: #f1f5f9;
                font-size: 13px;
                font-weight: 600;
                background: transparent;
            }
            QLabel#ActiveStat {
                color: #7dd3fc;
                font-size: 11px;
                font-weight: 600;
                background: transparent;
            }
            QLabel#DeltaPillGreen {
                background-color: rgba(52, 211, 153, 0.14);
                color: #34d399;
                border-radius: 8px;
                padding: 2px 8px;
                font-size: 10px;
                font-weight: 700;
            }
            QLabel#DeltaPillBlue {
                background-color: rgba(56, 189, 248, 0.14);
                color: #38bdf8;
                border-radius: 8px;
                padding: 2px 8px;
                font-size: 10px;
                font-weight: 700;
            }
            QLabel#DeltaPillNeutral {
                background-color: #1b2537;
                color: #94a3b8;
                border-radius: 8px;
                padding: 2px 8px;
                font-size: 10px;
                font-weight: 700;
            }
            QLabel#InfoBadge {
                background-color: #0d121b;
                color: #7dd3fc;
                border: 1px solid #1e2c42;
                border-radius: 8px;
                padding: 5px 10px;
                min-height: 18px;
                font-size: 11px;
                font-weight: 600;
            }
            QLineEdit#DarkInput, QLineEdit#SearchInput {
                background-color: #0d121b;
                color: #f1f5f9;
                border: 1px solid #223047;
                border-radius: 8px;
                padding: 5px 10px;
                min-height: 22px;
                font-size: 12px;
                selection-background-color: #2563eb;
            }
            QLineEdit#DarkInput:focus, QLineEdit#SearchInput:focus {
                border: 1px solid #38bdf8;
            }
            QComboBox#HeaderCombo, QSpinBox#DarkSpin {
                background-color: #131a26;
                color: #e2e8f0;
                border: 1px solid #223047;
                border-radius: 8px;
                padding: 5px 10px;
                font-size: 11px;
            }
            QComboBox#HeaderCombo QAbstractItemView {
                background-color: #131a26;
                color: #f1f5f9;
                border: 1px solid #223047;
                selection-background-color: #1e3a5f;
            }
            QCheckBox#DarkCheck {
                color: #cbd5e1;
                font-size: 12px;
                spacing: 6px;
                background: transparent;
            }
            QCheckBox#DarkCheck::indicator {
                width: 15px;
                height: 15px;
                border-radius: 4px;
                border: 1px solid #334155;
                background-color: #0d121b;
            }
            QCheckBox#DarkCheck::indicator:checked {
                background-color: #2563eb;
                border-color: #38bdf8;
            }
            QPushButton#PrimaryBtn {
                background-color: #2563eb;
                color: #ffffff;
                border: none;
                border-radius: 8px;
                padding: 6px 14px;
                min-height: 20px;
                font-size: 12px;
                font-weight: 700;
            }
            QPushButton#PrimaryBtn:hover {
                background-color: #3b82f6;
            }
            QPushButton#PrimaryBtn:disabled {
                background-color: #1b2842;
                color: #64748b;
            }
            QPushButton#SecondaryBtn {
                background-color: #1a2436;
                color: #e2e8f0;
                border: 1px solid #27364f;
                border-radius: 8px;
                padding: 6px 12px;
                min-height: 18px;
                font-size: 12px;
                font-weight: 600;
            }
            QPushButton#SecondaryBtn:hover {
                background-color: #233149;
            }
            QPushButton#SecondaryBtn:disabled {
                background-color: #121824;
                color: #475569;
                border-color: #1b2434;
            }
            QPushButton#DangerBtn {
                background-color: #be123c;
                color: #ffffff;
                border: none;
                border-radius: 8px;
                padding: 6px 14px;
                min-height: 20px;
                font-size: 12px;
                font-weight: 700;
            }
            QPushButton#DangerBtn:hover {
                background-color: #e11d48;
            }
            QPushButton#DangerBtn:disabled {
                background-color: #2c1720;
                color: #6b4752;
            }
            QPushButton#GhostBtn {
                background-color: #131a26;
                color: #cbd5e1;
                border: 1px solid #223047;
                border-radius: 8px;
                padding: 5px 12px;
                font-size: 11px;
                font-weight: 600;
            }
            QPushButton#GhostBtn:hover {
                background-color: #1c2638;
                color: #ffffff;
            }
            QPushButton#SupportBtn {
                background-color: rgba(245, 158, 11, 0.14);
                color: #fbbf24;
                border: 1px solid rgba(245, 158, 11, 0.35);
                border-radius: 8px;
                padding: 5px 12px;
                font-size: 11px;
                font-weight: 700;
            }
            QPushButton#SupportBtn:hover {
                background-color: rgba(245, 158, 11, 0.25);
                color: #fde68a;
            }
            QPushButton#AutoPresetBtn {
                background-color: rgba(52, 211, 153, 0.15);
                color: #6ee7b7;
                border: 1px solid rgba(52, 211, 153, 0.40);
                border-radius: 8px;
                padding: 5px 12px;
                font-size: 11px;
                font-weight: 700;
            }
            QPushButton#AutoPresetBtn:hover {
                background-color: rgba(52, 211, 153, 0.26);
                color: #a7f3d0;
            }
            QPushButton#UpdatePillBtn {
                background-color: rgba(56, 189, 248, 0.16);
                color: #7dd3fc;
                border: 1px solid rgba(56, 189, 248, 0.45);
                border-radius: 12px;
                padding: 4px 12px;
                font-size: 11px;
                font-weight: 700;
            }
            QPushButton#UpdatePillBtn:hover {
                background-color: rgba(56, 189, 248, 0.28);
                color: #bae6fd;
            }
            QPushButton#GhostBtnSmall {
                background-color: #182233;
                color: #94a3b8;
                border: 1px solid #223047;
                border-radius: 6px;
                padding: 3px 9px;
                font-size: 11px;
            }
            QPushButton#GhostBtnSmall:hover {
                color: #f1f5f9;
                background-color: #212e44;
            }
            QPushButton#LinkBtn {
                background: transparent;
                border: none;
                color: #7dd3fc;
                font-size: 11px;
                font-weight: 600;
                padding: 0;
            }
            QPushButton#LinkBtn:hover {
                text-decoration: underline;
                color: #bae6fd;
            }
            QProgressBar#SlimProgress, QProgressBar#ActiveProgress {
                background-color: #0d121b;
                border: none;
                border-radius: 4px;
            }
            QProgressBar#SlimProgress::chunk, QProgressBar#ActiveProgress::chunk {
                background: qlineargradient(
                    x1: 0, y1: 0, x2: 1, y2: 0,
                    stop: 0 #2563eb, stop: 1 #38bdf8
                );
                border-radius: 4px;
            }
            QTableWidget#ModsTable {
                background-color: #0d121b;
                color: #e2e8f0;
                border: 1px solid #1e293b;
                border-radius: 10px;
                font-size: 12px;
                outline: 0;
            }
            QTableWidget#ModsTable::item {
                padding: 5px 8px;
                border-bottom: 1px solid #141d2b;
            }
            QTableWidget#ModsTable::item:selected {
                background-color: #1b2c44;
                color: #ffffff;
            }
            QHeaderView::section {
                background-color: #131b28;
                color: #94a3b8;
                border: none;
                border-bottom: 1px solid #1f2b3e;
                padding: 7px 8px;
                font-size: 11px;
                font-weight: 700;
            }
            QPlainTextEdit#LogConsole {
                background-color: #0b1018;
                color: #cbd5e1;
                border: 1px solid #1e293b;
                border-radius: 10px;
                font-family: "Consolas", "Cascadia Mono", monospace;
                font-size: 11px;
                padding: 6px;
            }
            QFrame#BreakdownRow {
                border-bottom: 1px solid #1d2738;
                background: transparent;
            }
            QLabel#BreakdownKey {
                color: #94a3b8;
                font-size: 12px;
                background: transparent;
            }
            QLabel#FooterMuted {
                color: #64748b;
                font-size: 11px;
            }
            QLabel#WatermarkLabel {
                color: #64748b;
                font-size: 11px;
                font-weight: 600;
                letter-spacing: 0.4px;
            }
            """
        )

    def _switch_page(self, index: int) -> None:
        self.pages.setCurrentIndex(index)
        self.nav_dash_btn.setChecked(index == 0)
        self.nav_settings_btn.setChecked(index == 1)

    def _switch_side_tab(self, index: int) -> None:
        self.side_stack.setCurrentIndex(index)
        self.tab_livestream_btn.setChecked(index == 0)
        self.tab_breakdown_btn.setChecked(index == 1)

    def _repopulate_presets(self, select_id: str | None = None) -> None:
        self._loading_settings = True
        try:
            choices = list_preset_choices(self._custom_presets)
            self._preset_ids = [pid for pid, _lbl in choices]
            self.preset_combo.clear()
            for _pid, lbl in choices:
                self.preset_combo.addItem(lbl)
            if select_id and select_id in self._preset_ids:
                self.preset_combo.setCurrentIndex(self._preset_ids.index(select_id))
        finally:
            self._loading_settings = False

    def _load_settings(self) -> None:
        self._loading_settings = True
        try:
            default_dest = str(Path.home() / "Downloads" / "WorkshopMods")
            self.dest_edit.setText(default_dest)
            if not SETTINGS_PATH.is_file():
                return
            try:
                data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            except Exception:
                return
            if isinstance(data.get("dest_dir"), str) and data["dest_dir"].strip():
                self.dest_edit.setText(data["dest_dir"].strip())
            layout_code = str(data.get("layout") or "")
            layout_code = CODE_ALIASES.get(layout_code, layout_code)
            if layout_code in CODE_TO_INDEX:
                self.layout_combo.setCurrentIndex(CODE_TO_INDEX[layout_code])
            if isinstance(data.get("skip_existing"), bool):
                self.skip_chk.setChecked(data["skip_existing"])
            if isinstance(data.get("batch_size"), int) and 5 <= data["batch_size"] <= 100:
                self.batch_spin.setValue(data["batch_size"])
            if isinstance(data.get("max_retries"), int) and 1 <= data["max_retries"] <= 10:
                self.retries_spin.setValue(data["max_retries"])
            if isinstance(data.get("play_sound"), bool):
                self.sound_chk.setChecked(data["play_sound"])
            if isinstance(data.get("auto_setup_game"), bool):
                self.auto_setup_chk.setChecked(data["auto_setup_game"])
            if isinstance(data.get("auto_check_updates"), bool):
                self.auto_update_chk.setChecked(data["auto_check_updates"])
            if isinstance(data.get("steam_api_key"), str):
                self.steam_api_key_edit.setText(data["steam_api_key"].strip())
            if isinstance(data.get("last_url"), str):
                self.url_edit.setText(data["last_url"])
            if isinstance(data.get("custom_presets"), dict):
                self._custom_presets = data["custom_presets"]
            if isinstance(data.get("recent_collections"), list):
                self._recent_collections = [
                    r for r in data["recent_collections"] if isinstance(r, dict)
                ][:15]
            if isinstance(data.get("known_download_dirs"), list):
                self._known_download_dirs = [
                    str(p) for p in data["known_download_dirs"] if isinstance(p, str) and p.strip()
                ]
        finally:
            self._loading_settings = False
        self._record_known_dir(str(Path.home() / "Downloads" / "WorkshopMods"))
        self._record_known_dir(self.dest_edit.text().strip())

    def _current_layout_code(self) -> str:
        idx = max(0, self.layout_combo.currentIndex())
        return LAYOUT_OPTIONS[idx][0] if idx < len(LAYOUT_OPTIONS) else "game_native"

    def _save_settings(self) -> None:
        if self._loading_settings:
            return
        payload = {
            "dest_dir": self.dest_edit.text().strip(),
            "layout": self._current_layout_code(),
            "skip_existing": bool(self.skip_chk.isChecked()),
            "batch_size": int(self.batch_spin.value()),
            "max_retries": int(self.retries_spin.value()),
            "play_sound": bool(self.sound_chk.isChecked()),
            "auto_setup_game": bool(self.auto_setup_chk.isChecked()),
            "auto_check_updates": bool(self.auto_update_chk.isChecked()),
            "steam_api_key": self.steam_api_key_edit.text().strip(),
            "last_url": self.url_edit.text().strip(),
            "custom_presets": self._custom_presets,
            "recent_collections": self._recent_collections[:15],
            "known_download_dirs": self._known_download_dirs[:25],
        }
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            SETTINGS_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except OSError:
            pass

    def _on_layout_changed(self) -> None:
        self._save_settings()
        self._refresh_local_statuses()

    def _on_preset_selected(self, index: int) -> None:
        if self._loading_settings or index < 0 or index >= len(self._preset_ids):
            return
        pid = self._preset_ids[index]
        if pid == "custom":
            return
        game_name, detected_path, preset = detect_game_mod_dir(pid, self._custom_presets)
        if preset and preset.default_layout in CODE_TO_INDEX:
            self._loading_settings = True
            self.layout_combo.setCurrentIndex(CODE_TO_INDEX[preset.default_layout])
            self._loading_settings = False
        if detected_path is not None:
            self.dest_edit.setText(str(detected_path))
            self.footer_status_label.setText(f"Preset applied: {game_name} → {detected_path}")
        else:
            self.footer_status_label.setText(
                f"{game_name} preset selected (auto-detect didn't find local install — click Browse... to point to its mods folder)"
            )
        self._save_settings()
        self._refresh_local_statuses()
        self._update_suggested_preset_banner()

    def _on_save_preset_clicked(self) -> None:
        dest_text = self.dest_edit.text().strip()
        if not dest_text:
            QtWidgets.QMessageBox.information(
                self, "Destination Needed", "Choose a destination folder first."
            )
            return
        default_app = self._current_result.app_id if self._current_result else ""
        app_id, ok1 = QtWidgets.QInputDialog.getText(
            self,
            "Save Game Preset",
            "Enter Steam App ID for this game (e.g. 108600 for Project Zomboid):",
            text=default_app,
        )
        if not ok1 or not app_id.strip():
            return
        game_name, ok2 = QtWidgets.QInputDialog.getText(
            self,
            "Save Game Preset",
            "Enter a friendly name for this game preset:",
            text=f"Game {app_id.strip()}",
        )
        if not ok2 or not game_name.strip():
            return
        clean_id = app_id.strip()
        self._custom_presets[clean_id] = {
            "name": game_name.strip(),
            "dest_dir": dest_text,
            "layout": self._current_layout_code(),
            "unwrap_subdirs": ["mods"] if clean_id == "108600" else [],
        }
        self._save_settings()
        self._repopulate_presets(select_id=clean_id)
        self.footer_status_label.setText(f"Saved preset '{game_name.strip()}' ({clean_id}).")

    def _update_suggested_preset_banner(self) -> None:
        if not self._current_result:
            self.auto_preset_btn.setVisible(False)
            return
        game_name, detected_path, preset = detect_game_mod_dir(
            self._current_result.app_id, self._custom_presets
        )
        if not detected_path or not preset:
            self.auto_preset_btn.setVisible(False)
            return
        current_norm = os.path.normcase(os.path.normpath(self.dest_edit.text().strip() or ""))
        detected_norm = os.path.normcase(os.path.normpath(str(detected_path)))
        if current_norm == detected_norm and self._current_layout_code() == preset.default_layout:
            self.auto_preset_btn.setVisible(False)
            return
        self._suggested_preset_path = detected_path
        self._suggested_preset_code = preset.app_id
        self._suggested_preset_layout = preset.default_layout
        self.auto_preset_btn.setText(f"⚡ Use {game_name} Mods Folder")
        self.auto_preset_btn.setToolTip(str(detected_path))
        self.auto_preset_btn.setVisible(True)

    def _on_apply_suggested_preset(self) -> None:
        if not self._suggested_preset_path:
            return
        self._loading_settings = True
        self.dest_edit.setText(str(self._suggested_preset_path))
        if self._suggested_preset_layout in CODE_TO_INDEX:
            self.layout_combo.setCurrentIndex(CODE_TO_INDEX[self._suggested_preset_layout])
        if self._suggested_preset_code in self._preset_ids:
            self.preset_combo.setCurrentIndex(self._preset_ids.index(self._suggested_preset_code))
        self._loading_settings = False
        self._save_settings()
        self.auto_preset_btn.setVisible(False)
        self._refresh_local_statuses()
        self.footer_status_label.setText(
            f"Switched destination to {self._suggested_preset_path}"
        )

    def _set_status_pill(self, text: str, tone: str = "idle") -> None:
        obj_map = {
            "idle": "StatusPillIdle",
            "active": "StatusPillActive",
            "done": "StatusPillDone",
            "error": "StatusPillError",
        }
        self.status_pill.setObjectName(obj_map.get(tone, "StatusPillIdle"))
        self.status_pill.setText(f"● {text}")
        self.status_pill.style().unpolish(self.status_pill)
        self.status_pill.style().polish(self.status_pill)

    def _refresh_controls(self) -> None:
        idle = not self._is_busy
        self.url_edit.setEnabled(idle)
        self.paste_btn.setEnabled(idle)
        self.packs_btn.setEnabled(idle)
        self.fetch_btn.setEnabled(idle)
        self.preset_combo.setEnabled(idle)
        self.dest_edit.setEnabled(idle)
        self.browse_btn.setEnabled(idle)
        self.save_preset_btn.setEnabled(idle)
        self.fix_folder_btn.setEnabled(idle)
        self.skip_chk.setEnabled(idle)
        self.layout_combo.setEnabled(idle)
        self.batch_spin.setEnabled(idle)
        self.retries_spin.setEnabled(idle)
        self.sound_chk.setEnabled(idle)
        self.auto_setup_chk.setEnabled(idle)
        self.steam_api_key_edit.setEnabled(idle)
        self.use_login_chk.setEnabled(idle)
        self.username_edit.setEnabled(idle and self.use_login_chk.isChecked())
        self.password_edit.setEnabled(idle and self.use_login_chk.isChecked())
        self.download_btn.setEnabled(idle)
        self.stop_btn.setEnabled(self._is_busy)
        self.retry_btn.setEnabled(idle and bool(self._failed_ids))
        self.sel_all_btn.setEnabled(idle)
        self.sel_none_btn.setEnabled(idle)
        self.sel_updates_btn.setEnabled(idle)
        self.add_mods_btn.setEnabled(idle)
        has_items = self._current_result is not None and bool(self._current_result.items)
        self.customize_share_btn.setEnabled(idle and has_items)
        self.verify_sync_btn.setEnabled(idle and self._current_result is not None)
        self._update_download_button_label()

    def _selected_item_ids(self) -> list[str]:
        if not self._current_result:
            return []
        selected: list[str] = []
        for item in self._current_result.items:
            row = self._row_by_id.get(item.item_id)
            if row is None:
                continue
            chk_item = self.mods_table.item(row, 0)
            if chk_item is not None and chk_item.checkState() == QtCore.Qt.CheckState.Checked:
                selected.append(item.item_id)
        return selected

    def _update_download_button_label(self) -> None:
        if not self._current_result or not self._current_result.items:
            self.download_btn.setText("Download All")
            return
        total = len(self._current_result.items)
        sel = len(self._selected_item_ids())
        if sel == total:
            self.download_btn.setText("Download All")
        else:
            self.download_btn.setText(f"Download ({sel})")

    def _on_paste_clicked(self) -> None:
        clip = QtWidgets.QApplication.clipboard().text().strip()
        if clip:
            self.url_edit.setText(clip)
            self._on_fetch_clicked()

    def _on_browse_clicked(self) -> None:
        initial = self.dest_edit.text().strip() or str(Path.home() / "Downloads")
        chosen = QtWidgets.QFileDialog.getExistingDirectory(
            self,
            "Select Folder to Save Workshop Mods",
            initial if Path(initial).exists() else str(Path.home()),
        )
        if chosen:
            self.dest_edit.setText(chosen)
            self._save_settings()
            self._refresh_local_statuses()
            self._update_suggested_preset_banner()

    def _on_open_folder_clicked(self) -> None:
        dest = Path(self.dest_edit.text().strip() or str(Path.home() / "Downloads" / "WorkshopMods"))
        dest.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            os.startfile(str(dest))  # type: ignore[attr-defined]

    def _open_steamcmd_logs(self) -> None:
        logs_dir = STEAMCMD_DIR / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            os.startfile(str(logs_dir))  # type: ignore[attr-defined]

    def _open_item_location(self, item_id: str) -> None:
        if not self._current_result or item_id not in self._items_by_id:
            return
        dest_dir = Path(self.dest_edit.text().strip() or str(Path.home() / "Downloads" / "WorkshopMods"))
        paths = resolve_installed_paths(
            dest_dir,
            self._current_result.app_id,
            self._items_by_id[item_id],
            self._current_layout_code(),
        )
        if not paths:
            self.footer_status_label.setText(f"Mod {item_id} is not downloaded yet.")
            return
        target = os.path.normpath(str(paths[0]))
        if os.name == "nt":
            subprocess.Popen(["explorer", f"/select,{target}"])
        else:
            webbrowser.open(Path(target).parent.as_uri())

    def _on_table_cell_clicked(self, row: int, col: int) -> None:
        if col != 6:
            return
        id_cell = self.mods_table.item(row, 2)
        if id_cell is not None:
            self._open_item_location(id_cell.text())

    def _on_table_double_click(self, row: int, col: int) -> None:
        if col in (0, 6):
            return
        id_cell = self.mods_table.item(row, 2)
        if id_cell is not None:
            webbrowser.open(f"https://steamcommunity.com/sharedfiles/filedetails/?id={id_cell.text()}")

    def _on_table_item_changed(self, item: QtWidgets.QTableWidgetItem) -> None:
        if item.column() == 0:
            self._update_download_button_label()

    def _on_table_context_menu(self, pos: QtCore.QPoint) -> None:
        row = self.mods_table.rowAt(pos.y())
        if row < 0:
            return
        id_cell = self.mods_table.item(row, 2)
        if id_cell is None:
            return
        item_id = id_cell.text()
        item_obj = self._items_by_id.get(item_id)
        if item_obj is None or self._current_result is None:
            return

        dest_dir = Path(self.dest_edit.text().strip() or str(Path.home() / "Downloads" / "WorkshopMods"))
        paths = resolve_installed_paths(
            dest_dir,
            self._current_result.app_id,
            item_obj,
            self._current_layout_code(),
        )

        menu = QtWidgets.QMenu(self)
        menu.setStyleSheet(
            "QMenu { background-color: #131a26; color: #f1f5f9; border: 1px solid #26354d; padding: 4px; }"
            "QMenu::item { padding: 6px 16px; border-radius: 5px; }"
            "QMenu::item:selected { background-color: #1e3a5f; }"
            "QMenu::item:disabled { color: #475569; }"
        )
        act_open_loc = menu.addAction("Open File Location")
        act_open_loc.setEnabled(bool(paths))
        act_dl_one = menu.addAction("Download / Update This Mod")
        act_dl_one.setEnabled(not self._is_busy)
        menu.addSeparator()
        act_move_up = menu.addAction("Move Up in Pack")
        act_move_up.setEnabled(not self._is_busy and row > 0)
        act_move_down = menu.addAction("Move Down in Pack")
        act_move_down.setEnabled(
            not self._is_busy and row < (len(self._current_result.items) - 1)
        )
        act_remove = menu.addAction("Remove from Pack")
        act_remove.setEnabled(not self._is_busy)
        menu.addSeparator()
        act_steam = menu.addAction("Open on Steam Workshop")
        act_copy_id = menu.addAction("Copy Workshop ID")
        act_copy_url = menu.addAction("Copy Workshop URL")
        menu.addSeparator()
        act_delete = menu.addAction("Delete Mod Folder")
        act_delete.setEnabled(bool(paths) and not self._is_busy)

        chosen = menu.exec(self.mods_table.viewport().mapToGlobal(pos))
        if chosen is None:
            return
        if chosen == act_open_loc:
            self._open_item_location(item_id)
        elif chosen == act_dl_one:
            self._start_download(
                raw_input=self.url_edit.text().strip(),
                retry_only=False,
                explicit_items=[item_obj],
            )
        elif chosen == act_move_up:
            self._move_item_in_pack(item_id, -1)
        elif chosen == act_move_down:
            self._move_item_in_pack(item_id, 1)
        elif chosen == act_remove:
            self._remove_item_from_pack(item_id)
        elif chosen == act_steam:
            webbrowser.open(f"https://steamcommunity.com/sharedfiles/filedetails/?id={item_id}")
        elif chosen == act_copy_id:
            QtWidgets.QApplication.clipboard().setText(item_id)
            self.footer_status_label.setText(f"Copied Workshop ID {item_id}")
        elif chosen == act_copy_url:
            url = f"https://steamcommunity.com/sharedfiles/filedetails/?id={item_id}"
            QtWidgets.QApplication.clipboard().setText(url)
            self.footer_status_label.setText(f"Copied URL for {item_id}")
        elif chosen == act_delete:
            confirm = QtWidgets.QMessageBox.question(
                self,
                "Delete Mod Folder",
                f"Delete local files for '{clean_mod_title(item_obj.title)}'?\n\n"
                + "\n".join(str(p) for p in paths),
            )
            if confirm == QtWidgets.QMessageBox.StandardButton.Yes:
                try:
                    delete_installed_mod(dest_dir, item_id, paths)
                    self._set_item_status(item_id, "Queued")
                    self.footer_status_label.setText(f"Deleted {item_id}.")
                except OSError as exc:
                    QtWidgets.QMessageBox.warning(self, "Delete Failed", str(exc))

    def _bulk_select(self, mode: str) -> None:
        if not self._current_result:
            return
        self.mods_table.blockSignals(True)
        try:
            for item in self._current_result.items:
                row = self._row_by_id.get(item.item_id)
                if row is None:
                    continue
                chk = self.mods_table.item(row, 0)
                if chk is None:
                    continue
                if mode == "all":
                    chk.setCheckState(QtCore.Qt.CheckState.Checked)
                elif mode == "none":
                    chk.setCheckState(QtCore.Qt.CheckState.Unchecked)
                elif mode == "updates":
                    low = item.status.lower()
                    need = (
                        not low.startswith("installed")
                        and low not in ("done", "downloaded")
                        and not low.startswith("skipped")
                    )
                    chk.setCheckState(
                        QtCore.Qt.CheckState.Checked if need else QtCore.Qt.CheckState.Unchecked
                    )
        finally:
            self.mods_table.blockSignals(False)
        self._update_download_button_label()

    def _on_export_list(self) -> None:
        if not self._current_result or not self._current_result.items:
            return
        ids_csv = ";".join(it.item_id for it in self._current_result.items)
        lines = [
            f"# {self._current_result.title} (App ID: {self._current_result.app_id})",
            f"WorkshopItems={ids_csv}",
        ]
        if self._current_result.app_id == "108600":
            dest_dir = Path(
                self.dest_edit.text().strip() or str(Path.home() / "Downloads" / "WorkshopMods")
            )
            pz_ids: list[str] = []
            seen_pz: set[str] = set()
            if dest_dir.is_dir():
                for folder in sorted(p for p in dest_dir.iterdir() if p.is_dir()):
                    for mid in parse_pz_mod_ids(folder):
                        if mid not in seen_pz:
                            seen_pz.add(mid)
                            pz_ids.append(mid)
            if pz_ids:
                lines.append(f"Mods={';'.join(pz_ids)}")
        lines.append("")
        lines.extend(
            f"{it.item_id}\t{clean_mod_title(it.title)}" for it in self._current_result.items
        )
        QtWidgets.QApplication.clipboard().setText("\n".join(lines))
        self.footer_status_label.setText(
            f"Copied {len(self._current_result.items)} mod IDs & config lines to clipboard."
        )

    def _resolve_any_input(
        self, raw_input: str, progress_cb=None, api_key: str = ""
    ) -> tuple[CollectionResult, dict[str, str]]:
        """Resolve a Steam Workshop URL/ID, multi-line IDs, or WSYNC1 share code."""
        if is_share_code(raw_input):
            decoded = decode_share_code(raw_input)
            res = resolve_share_code_data(
                decoded,
                progress_cb=progress_cb,
                api_key=api_key,
            )
            meta = {
                "pack_id": make_pack_id(res.title),
                "author": str(decoded.get("by") or ""),
                "notes": str(decoded.get("note") or ""),
            }
            return res, meta
        res = resolve_input(
            raw_input,
            progress_cb=progress_cb,
            api_key=api_key,
        )
        return res, {"pack_id": "", "author": "", "notes": ""}

    def _on_fetch_clicked(self) -> None:
        raw_input = self.url_edit.text().strip()
        if not raw_input:
            QtWidgets.QMessageBox.information(
                self, "Missing Link", "Paste a Steam Workshop collection, mod link, or WSYNC1 code first."
            )
            return
        if self._is_busy:
            return

        self._save_settings()
        self._is_busy = True
        self._failed_ids = []
        self._set_status_pill("Fetching...", "active")
        self.footer_status_label.setText(
            "Resolving shared modpack..."
            if is_share_code(raw_input)
            else "Fetching collection details from Steam..."
        )
        self._refresh_controls()

        api_key = self.steam_api_key_edit.text().strip()

        def _worker() -> None:
            try:
                res, meta = self._resolve_any_input(
                    raw_input,
                    progress_cb=self.signals.status_changed.emit,
                    api_key=api_key,
                )
                self._pending_share_meta = meta
                self.signals.fetch_succeeded.emit(raw_input, res, True)
            except Exception as exc:
                self.signals.worker_failed.emit(str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_download_clicked(self) -> None:
        raw_input = self.url_edit.text().strip()
        dest_text = self.dest_edit.text().strip()
        if not raw_input and self._current_result and self._current_result.items:
            raw_input = self._loaded_url_key or self._current_result.source_id
        if not raw_input:
            QtWidgets.QMessageBox.information(
                self, "Missing Link", "Paste a Steam Workshop collection, mod link, or WSYNC1 code first."
            )
            return
        if not dest_text:
            QtWidgets.QMessageBox.information(
                self, "Missing Folder", "Choose a destination folder for your mods."
            )
            return
        if self._is_busy:
            return

        explicit_items: list[WorkshopItem] | None = None
        if self._current_result and (
            self._loaded_url_key == raw_input or self._current_result.source_id == raw_input
        ):
            selected_ids = set(self._selected_item_ids())
            if not selected_ids:
                QtWidgets.QMessageBox.information(
                    self,
                    "No Mods Selected",
                    "Check at least one mod in the queue (or click 'All') to download.",
                )
                return
            if len(selected_ids) < len(self._current_result.items):
                explicit_items = [
                    it for it in self._current_result.items if it.item_id in selected_ids
                ]

        self._save_settings()
        self._start_download(
            raw_input=raw_input,
            retry_only=False,
            explicit_items=explicit_items,
        )

    def _on_retry_clicked(self) -> None:
        if self._is_busy or not self._current_result or not self._failed_ids:
            return
        self._save_settings()
        self._start_download(raw_input=self.url_edit.text().strip(), retry_only=True)

    def _start_download(
        self,
        raw_input: str,
        retry_only: bool,
        explicit_items: list[WorkshopItem] | None = None,
    ) -> None:
        use_login = self.use_login_chk.isChecked()
        username = self.username_edit.text().strip() if use_login else "anonymous"
        password = self.password_edit.text() if use_login else ""
        if use_login and not username:
            QtWidgets.QMessageBox.information(
                self,
                "Steam Username Required",
                "Enter your Steam username or disable 'Use Steam Account' to download anonymously.",
            )
            return

        dest_dir = Path(self.dest_edit.text().strip())
        layout_code = self._current_layout_code()
        skip_existing = self.skip_chk.isChecked()
        batch_size = int(self.batch_spin.value())
        max_retries = int(self.retries_spin.value())

        self._is_busy = True
        self._last_scrolled_id = None
        self._failed_reasons = {}
        self.speed_chart.reset()
        self.speed_badge.setText("STARTING")
        self.speed_badge.setObjectName("DeltaPillBlue")
        self.speed_badge.style().unpolish(self.speed_badge)
        self.speed_badge.style().polish(self.speed_badge)
        self.stop_btn.setText("Stop")
        self._set_status_pill("Downloading", "active")
        self.footer_status_label.setText("Preparing SteamCMD download...")
        self._refresh_controls()

        existing_result = self._current_result
        needs_resolve = (
            not retry_only
            and explicit_items is None
            and (
                existing_result is None
                or (
                    self._loaded_url_key != raw_input
                    and existing_result.source_id != raw_input
                )
            )
        )
        retry_ids = set(self._failed_ids)
        api_key = self.steam_api_key_edit.text().strip()

        def _worker() -> None:
            try:
                result = existing_result
                if needs_resolve or result is None:
                    result, meta = self._resolve_any_input(
                        raw_input,
                        progress_cb=self.signals.status_changed.emit,
                        api_key=api_key,
                    )
                    self._pending_share_meta = meta
                    self.signals.fetch_succeeded.emit(raw_input, result, False)

                if explicit_items is not None:
                    target_items = list(explicit_items)
                elif retry_only:
                    target_items = [it for it in result.items if it.item_id in retry_ids]
                else:
                    target_items = list(result.items)

                _gname, detected_path, preset = detect_game_mod_dir(
                    result.app_id, self._custom_presets
                )
                unwrap = preset.unwrap_subdirs if preset else ()
                strategy = preset.strategy if preset else ""

                effective_dest = dest_dir
                effective_layout = layout_code
                default_dest_norm = os.path.normcase(
                    os.path.normpath(str(Path.home() / "Downloads" / "WorkshopMods"))
                )
                cur_dest_norm = os.path.normcase(os.path.normpath(str(dest_dir)))
                if (
                    self.auto_setup_chk.isChecked()
                    and detected_path is not None
                    and preset is not None
                    and cur_dest_norm == default_dest_norm
                ):
                    effective_dest = detected_path
                    effective_layout = preset.default_layout

                search_dirs: list[Path] = [Path(p) for p in self._known_download_dirs]
                default_dl = Path.home() / "Downloads" / "WorkshopMods"
                search_dirs.append(default_dl)
                search_dirs.append(dest_dir)
                search_dirs.extend(find_steam_libraries())

                summary = self.runner.download_items(
                    app_id=result.app_id,
                    items=target_items,
                    dest_dir=effective_dest,
                    layout=effective_layout,
                    skip_existing=(
                        False if (retry_only or explicit_items is not None) else skip_existing
                    ),
                    batch_size=batch_size,
                    max_retries=max_retries,
                    username=username or "anonymous",
                    password=password,
                    unwrap_subdirs=unwrap,
                    all_items_for_collision=result.items,
                    strategy=strategy,
                    local_search_dirs=search_dirs,
                )
                self.signals.download_finished.emit(summary)
            except Exception as exc:
                self.signals.worker_failed.emit(str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_stop_clicked(self) -> None:
        if not self._is_busy:
            return
        self.stop_btn.setEnabled(False)
        self.stop_btn.setText("Stopping...")
        self._set_status_pill("Stopping...", "error")
        self.footer_status_label.setText("Stopping SteamCMD...")
        self.runner.cancel()

    def _refresh_local_statuses(self) -> None:
        if not self._current_result or not self._current_result.items or self._is_busy:
            return
        dest_text = self.dest_edit.text().strip()
        if not dest_text:
            return
        status_map = check_items_local_status(
            Path(dest_text),
            self._current_result.app_id,
            self._current_result.items,
            self._current_layout_code(),
        )
        installed_cnt = 0
        updates_cnt = 0
        for item in self._current_result.items:
            state, _paths = status_map.get(item.item_id, ("missing", []))
            if state == "installed":
                installed_cnt += 1
                self._set_item_status(item.item_id, "Installed")
            elif state == "update_available":
                updates_cnt += 1
                self._set_item_status(item.item_id, "Update available")
            elif state == "empty_corrupted":
                self._set_item_status(item.item_id, "Empty / Corrupted")
            else:
                self._set_item_status(item.item_id, "Queued")
        self._update_collection_banner(installed_cnt, updates_cnt)

    def _update_collection_banner(self, installed_cnt: int = 0, updates_cnt: int = 0) -> None:
        if not self._current_result:
            return
        total_bytes = sum(it.file_size for it in self._current_result.items)
        kind_lbl = "Collection" if self._current_result.is_collection else "Single Mod"
        parts = [
            self._current_result.title,
            kind_lbl,
            f"App {self._current_result.app_id}",
            f"{len(self._current_result.items)} mods",
            format_bytes(total_bytes),
        ]
        if installed_cnt > 0:
            parts.append(f"{installed_cnt} installed")
        if updates_cnt > 0:
            parts.append(f"{updates_cnt} updates")
        self.collection_badge.setText(" · ".join(parts))

    def _populate_table(self, result: CollectionResult) -> None:
        self._current_result = result
        self._items_by_id = {it.item_id: it for it in result.items}
        self._row_by_id = {}
        self._failed_ids = []
        self._failed_reasons = {}

        self.setWindowTitle(f"{result.title} — WorkshopSync — {WATERMARK_TEXT}")
        self.active_collection_label.setText(
            f"Collection: {result.title} ({result.source_id})"
        )
        self.prog_sub_label.setText(f"mods ready · {result.title}")

        self.mods_table.blockSignals(True)
        self.mods_table.setUpdatesEnabled(False)
        self.mods_table.setRowCount(len(result.items))
        for row, item in enumerate(result.items):
            self._row_by_id[item.item_id] = row

            c0 = QtWidgets.QTableWidgetItem()
            c0.setFlags(
                QtCore.Qt.ItemFlag.ItemIsUserCheckable
                | QtCore.Qt.ItemFlag.ItemIsEnabled
                | QtCore.Qt.ItemFlag.ItemIsSelectable
            )
            c0.setCheckState(QtCore.Qt.CheckState.Checked)

            c1 = QtWidgets.QTableWidgetItem(str(row + 1))
            c1.setTextAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)

            c2 = QtWidgets.QTableWidgetItem(item.item_id)

            display_name = clean_mod_title(item.title) or item.title
            if item.is_dependency:
                display_name = f"{display_name} [Dep]"
            c3 = QtWidgets.QTableWidgetItem(display_name)
            if display_name != item.title:
                c3.setToolTip(f"Original Steam title: {item.title}")

            c4 = QtWidgets.QTableWidgetItem(format_bytes(item.file_size))
            c4.setTextAlignment(
                QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter
            )

            c5 = QtWidgets.QTableWidgetItem(item.status)
            c5.setForeground(QtGui.QColor(self._color_for_status(item.status)))

            c6 = QtWidgets.QTableWidgetItem("📂")
            c6.setTextAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
            c6.setToolTip("Open file location in Explorer")

            self.mods_table.setItem(row, 0, c0)
            self.mods_table.setItem(row, 1, c1)
            self.mods_table.setItem(row, 2, c2)
            self.mods_table.setItem(row, 3, c3)
            self.mods_table.setItem(row, 4, c4)
            self.mods_table.setItem(row, 5, c5)
            self.mods_table.setItem(row, 6, c6)
        self.mods_table.setUpdatesEnabled(True)
        self.mods_table.blockSignals(False)

        self._update_collection_banner()
        self._recompute_batch_bars()
        self._apply_table_filter()
        self._refresh_breakdown()
        self._refresh_controls()
        self.prog_value_label.setText(f"0 / {len(result.items)}")
        self.prog_pct_badge.setText("0%")

    def _on_verify_sync_clicked(self) -> None:
        if not self._current_result or self._is_busy:
            return
        dest_dir = Path(self.dest_edit.text().strip() or str(Path.home() / "Downloads" / "WorkshopMods"))
        status_map = check_items_local_status(
            dest_dir,
            self._current_result.app_id,
            self._current_result.items,
            self._current_layout_code(),
        )
        sync_code = compute_sync_code(self._current_result.items, status_map)
        missing_deps = audit_installed_dependencies(dest_dir, self._current_result.app_id)
        dlg = SyncCheckDialog(
            self,
            self._current_result,
            status_map,
            self._failed_reasons,
            sync_code,
            dest_dir=dest_dir,
            missing_deps=missing_deps,
        )
        if dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted and dlg.fix_items:
            self._start_download(
                raw_input=self.url_edit.text().strip(),
                retry_only=False,
                explicit_items=dlg.fix_items,
            )

    def _recompute_batch_bars(self) -> None:
        if not self._current_result or not self._current_result.items:
            self._batch_ranges = []
            self.batch_chart.set_bars([])
            return
        n = len(self._current_result.items)
        batch_sz = max(1, int(self.batch_spin.value()))
        raw_ranges = [(s, min(n, s + batch_sz)) for s in range(0, n, batch_sz)]
        if len(raw_ranges) > 10:
            group = (len(raw_ranges) + 9) // 10
            merged: list[tuple[int, int]] = []
            for i in range(0, len(raw_ranges), group):
                chunk = raw_ranges[i : i + group]
                merged.append((chunk[0][0], chunk[-1][1]))
            self._batch_ranges = merged
        else:
            self._batch_ranges = raw_ranges
        self._update_batch_chart()

    def _update_batch_chart(self) -> None:
        if not self._current_result or not self._batch_ranges:
            self.batch_chart.set_bars([])
            return
        items = self._current_result.items
        bars: list[tuple[str, float]] = []
        for idx, (s, e) in enumerate(self._batch_ranges, start=1):
            slice_items = items[s:e]
            ready = sum(
                1
                for it in slice_items
                if it.status.lower() in ("done", "downloaded")
                or it.status.lower().startswith("installed")
                or it.status.lower().startswith("skipped")
            )
            ratio = ready / max(1, len(slice_items))
            bars.append((f"B{idx}", ratio))
        self.batch_chart.set_bars(bars)

    @staticmethod
    def _color_for_status(status: str) -> str:
        low = status.lower()
        if low in ("done", "downloaded") or low.startswith("installed"):
            return "#34d399"
        if low.startswith("skipped"):
            return "#60a5fa"
        if low.startswith("downloading"):
            return "#38bdf8"
        if (
            low.startswith("retry")
            or low.startswith("timeout")
            or low.startswith("missing")
            or low.startswith("update")
            or "update)" in low
        ):
            return "#fbbf24"
        if low.startswith("failed") or low.startswith("stopped") or low.startswith("empty"):
            return "#fb7185"
        return "#94a3b8"

    @staticmethod
    def _bucket_for_status(status: str) -> str:
        low = status.lower()
        if (
            low in ("done", "downloaded")
            or low.startswith("installed")
            or low.startswith("skipped")
        ):
            return "DONE"
        if low.startswith("downloading") or low.startswith("retry"):
            return "ACTIVE"
        if (
            low.startswith("failed")
            or low.startswith("stopped")
            or low.startswith("timeout")
            or low.startswith("empty")
        ):
            return "FAILED"
        return "QUEUED"

    def _set_status_filter(self, key: str) -> None:
        self._status_filter = key
        for k, btn in self.filter_buttons.items():
            btn.setChecked(k == key)
        self._apply_table_filter()

    def _apply_table_filter(self) -> None:
        if not self._current_result:
            self.queue_summary_label.setText("0 mods")
            return
        query = self.search_edit.text().strip().lower()
        visible_count = 0
        for item in self._current_result.items:
            row = self._row_by_id.get(item.item_id)
            if row is None:
                continue
            bucket = self._bucket_for_status(item.status)
            matches_filter = self._status_filter == "ALL" or bucket == self._status_filter
            clean_name = clean_mod_title(item.title).lower()
            matches_search = (
                not query
                or query in item.title.lower()
                or query in clean_name
                or query in item.item_id.lower()
            )
            show = matches_filter and matches_search
            self.mods_table.setRowHidden(row, not show)
            if show:
                visible_count += 1
        total = len(self._current_result.items)
        self.queue_summary_label.setText(
            f"Showing {visible_count} of {total} mods" if visible_count != total else f"{total} mods"
        )

    @QtCore.Slot(str)
    def _on_status_changed(self, text: str) -> None:
        self.footer_status_label.setText(text)

    @QtCore.Slot(str)
    def _append_log(self, line: str) -> None:
        self.log_console.appendPlainText(line)
        sb = self.log_console.verticalScrollBar()
        sb.setValue(sb.maximum())

    @QtCore.Slot(str, str)
    def _set_item_status(self, item_id: str, status: str) -> None:
        if item_id in self._items_by_id:
            self._items_by_id[item_id].status = status
        row = self._row_by_id.get(item_id)
        if row is not None:
            cell = self.mods_table.item(row, 5)
            if cell is not None:
                cell.setText(status)
                cell.setForeground(QtGui.QColor(self._color_for_status(status)))
            if status.lower().startswith("downloading") and self._last_scrolled_id != item_id:
                self._last_scrolled_id = item_id
                if not self.mods_table.isRowHidden(row):
                    self.mods_table.scrollToItem(
                        cell, QtWidgets.QAbstractItemView.ScrollHint.PositionAtCenter
                    )
        self._update_batch_chart()
        self._refresh_breakdown()
        if self._status_filter != "ALL":
            self._apply_table_filter()

    @QtCore.Slot(int, int, str)
    def _on_progress_changed(self, done: int, total: int, message: str) -> None:
        pct = int((done / total) * 1000) if total > 0 else 0
        self.overall_progress.setValue(max(0, min(1000, pct)))
        self.prog_value_label.setText(f"{done} / {total}")
        pct_str = f"{(done / total * 100):.0f}%" if total > 0 else "0%"
        self.prog_pct_badge.setText(pct_str)
        self.footer_status_label.setText(message)

    @QtCore.Slot(object)
    def _on_telemetry_received(self, tel: LiveTelemetry) -> None:
        speed_str = format_speed(tel.speed_bps)
        self.speed_value_label.setText(speed_str)
        mbps = tel.speed_bps / (1024.0 * 1024.0)
        self.speed_chart.push_sample(mbps)

        if tel.active_id:
            self.speed_badge.setText("ACTIVE")
            self.speed_sub_label.setText(f"elapsed {int(tel.elapsed_sec)}s")
            self.active_title_label.setText(
                clean_mod_title(tel.active_title) or tel.active_title or f"Item {tel.active_id}"
            )
            self.active_meta_label.setText(
                f"ID: {tel.active_id}   ·   Elapsed: {int(tel.elapsed_sec)}s"
            )
            if tel.active_expected_bytes > 0 and tel.active_bytes > 0:
                pct = min(99, int((tel.active_bytes / tel.active_expected_bytes) * 100))
                self.active_progress.setValue(pct)
                self.active_bytes_label.setText(
                    f"{format_bytes(tel.active_bytes)} / {format_bytes(tel.active_expected_bytes)} ({pct}%)"
                )
            elif tel.active_bytes > 0:
                self.active_progress.setValue(50)
                self.active_bytes_label.setText(format_bytes(tel.active_bytes))
            else:
                self.active_progress.setValue(8)
                self.active_bytes_label.setText("Connecting / preallocating...")
        else:
            self.speed_badge.setText("STREAMING" if self._is_busy else "IDLE")
            self.speed_sub_label.setText(
                f"elapsed {int(tel.elapsed_sec)}s" if self._is_busy else "idle"
            )
            if not self._is_busy:
                self.active_progress.setValue(0)

        if tel.batch_num > 0 and tel.total_batches > 0:
            self.active_batch_pill.setText(
                f"Batch {tel.batch_num}/{tel.total_batches} · Try {tel.attempt}/{tel.max_retries}"
            )
        self.session_volume_label.setText(
            f"Session: {format_bytes(tel.total_downloaded_bytes)}"
        )
        self._refresh_breakdown(tel)

    def _refresh_breakdown(self, tel: LiveTelemetry | None = None) -> None:
        items = self._current_result.items if self._current_result else []
        total = len(items)
        downloaded = sum(
            1
            for it in items
            if it.status.lower() in ("done", "downloaded")
            or it.status.lower().startswith("installed")
            or it.status.lower().startswith("skipped")
        )
        updates = sum(1 for it in items if it.status.lower().startswith("update"))
        active = sum(1 for it in items if it.status.lower().startswith("downloading"))
        retrying = sum(
            1
            for it in items
            if it.status.lower().startswith("retry")
            or it.status.lower().startswith("timeout")
            or it.status.lower().startswith("missing")
        )
        failed = sum(
            1
            for it in items
            if it.status.lower().startswith("failed") or it.status.lower().startswith("stopped")
        )
        queued = max(0, total - downloaded - updates - active - retrying - failed)

        self.breakdown_values["total"].setText(str(total))
        self.breakdown_values["downloaded"].setText(str(downloaded))
        self.breakdown_values["updates"].setText(str(updates))
        self.breakdown_values["active"].setText(str(active))
        self.breakdown_values["queued"].setText(str(queued))
        self.breakdown_values["retrying"].setText(str(retrying))
        self.breakdown_values["failed"].setText(str(failed))
        self.breakdown_values["app_id"].setText(
            self._current_result.app_id if self._current_result else "—"
        )
        if tel and tel.total_batches > 0:
            self.breakdown_values["batch"].setText(f"{tel.batch_num} / {tel.total_batches}")
        else:
            self.breakdown_values["batch"].setText("—")

    def _record_known_dir(self, path_str: str) -> None:
        clean = (path_str or "").strip()
        if not clean:
            return
        norm = os.path.normcase(os.path.normpath(clean))
        for existing in self._known_download_dirs:
            if os.path.normcase(os.path.normpath(existing)) == norm:
                return
        self._known_download_dirs.insert(0, clean)
        self._known_download_dirs = self._known_download_dirs[:25]

    def _record_collection(self, raw_input: str, result: CollectionResult, dest_dir: str) -> None:
        clean_raw = (raw_input or "").strip()
        if is_share_code(clean_raw) or clean_raw.startswith("pack:") or clean_raw.startswith("file:"):
            url = clean_raw
        elif "steamcommunity.com" in clean_raw:
            url = clean_raw
        else:
            url = f"https://steamcommunity.com/sharedfiles/filedetails/?id={result.source_id}"
        entry = {
            "source_id": result.source_id,
            "url": url,
            "title": result.title,
            "app_id": result.app_id,
            "item_count": len(result.items),
            "last_dest_dir": dest_dir,
        }
        self._recent_collections = [
            entry,
            *[
                r
                for r in self._recent_collections
                if str(r.get("source_id") or "") != result.source_id
            ],
        ][:15]
        self._record_known_dir(dest_dir)
        self._save_settings()

    def _on_packs_clicked(self) -> None:
        self._saved_packs = load_saved_packs(DATA_DIR)
        menu = QtWidgets.QMenu(self)
        menu.setStyleSheet(
            "QMenu { background-color: #131a26; color: #f1f5f9; border: 1px solid #26354d; padding: 4px; }"
            "QMenu::item { padding: 6px 14px; border-radius: 5px; }"
            "QMenu::item:selected { background-color: #1e3a5f; }"
            "QMenu::item:disabled { color: #64748b; }"
        )

        hdr_saved = menu.addAction("SAVED CUSTOM PACKS")
        hdr_saved.setEnabled(False)
        if not self._saved_packs:
            none_saved = menu.addAction("  (None yet — click Customize & Share)")
            none_saved.setEnabled(False)
        else:
            for pack in self._saved_packs:
                act = menu.addAction(
                    f"★  {pack.title}  ({len(pack.items)} mods · App {pack.app_id or '?'})"
                )
                act.setData(("load_pack", pack.pack_id))

            del_sub = menu.addMenu("Delete a Saved Pack")
            del_sub.setStyleSheet(menu.styleSheet())
            for pack in self._saved_packs:
                d_act = del_sub.addAction(f"Delete '{pack.title}'")
                d_act.setData(("delete_pack", pack.pack_id))

        menu.addSeparator()
        act_import = menu.addAction("Import .syncpack File...")
        act_import.setData(("import_syncpack", ""))
        act_blank = menu.addAction("New Custom Pack from Links...")
        act_blank.setData(("new_blank", ""))

        menu.addSeparator()
        hdr_recent = menu.addAction("RECENT COLLECTIONS")
        hdr_recent.setEnabled(False)
        if not self._recent_collections:
            empty_act = menu.addAction("  (No recent collections yet)")
            empty_act.setEnabled(False)
        else:
            for rec in self._recent_collections:
                title = str(rec.get("title") or rec.get("source_id") or "Collection")
                cnt = rec.get("item_count", 0)
                aid = rec.get("app_id", "")
                act = menu.addAction(f"{title}  ({cnt} mods · App {aid})")
                act.setData(("recent", rec))

        chosen = menu.exec(
            self.packs_btn.mapToGlobal(QtCore.QPoint(0, self.packs_btn.height()))
        )
        if chosen is None or not chosen.data():
            return
        kind, payload = chosen.data()
        if kind == "load_pack":
            match = next((p for p in self._saved_packs if p.pack_id == payload), None)
            if match is not None:
                self._load_custom_pack_result(match, f"pack:{match.pack_id}")
        elif kind == "delete_pack":
            self._saved_packs = delete_saved_pack(DATA_DIR, payload)
            self.footer_status_label.setText("Removed saved custom pack.")
        elif kind == "import_syncpack":
            chosen_path, _ = QtWidgets.QFileDialog.getOpenFileName(
                self,
                "Import WorkshopSync .syncpack File",
                str(Path.home() / "Downloads"),
                "WorkshopSync Pack (*.syncpack);;JSON Files (*.json)",
            )
            if chosen_path:
                self._load_syncpack_file(Path(chosen_path))
        elif kind == "new_blank":
            self._on_add_mods_clicked(start_fresh=True)
        elif kind == "recent":
            rec = payload
            self.url_edit.setText(str(rec.get("url") or rec.get("source_id") or ""))
            self._on_fetch_clicked()

    def _load_syncpack_file(self, path: Path) -> None:
        try:
            pack = import_syncpack(path)
        except Exception as exc:
            QtWidgets.QMessageBox.warning(self, "Invalid .syncpack File", str(exc))
            return
        self._load_custom_pack_result(pack, f"file:{path}")

    def _load_custom_pack_result(self, pack: CustomModpack, source_key: str) -> None:
        res = pack.to_collection_result()
        self._loaded_url_key = source_key
        self._active_pack_meta = {
            "pack_id": pack.pack_id,
            "author": pack.author,
            "notes": pack.notes,
        }
        if pack.source_id and pack.source_id.isdigit():
            self.url_edit.setText(
                f"https://steamcommunity.com/sharedfiles/filedetails/?id={pack.source_id}"
            )
        else:
            self.url_edit.setText(
                encode_share_code(
                    pack.title,
                    pack.app_id,
                    [it.item_id for it in pack.items],
                    author=pack.author,
                    notes=pack.notes,
                    source_id=pack.source_id,
                )
                if pack.items
                else ""
            )
        self._loaded_url_key = self.url_edit.text().strip() or source_key
        self._populate_table(res)
        auto_msg = self._try_auto_configure_game(res.app_id)
        self._refresh_local_statuses()
        self._update_suggested_preset_banner()
        self._set_status_pill("Ready", "done")
        self.footer_status_label.setText(
            auto_msg or f"Loaded pack '{pack.title}' ({len(res.items)} mods)."
        )
        self._refresh_controls()

    def _sync_table_rows_with_current_result(
        self, checked_ids: set[str] | None = None
    ) -> None:
        """Rebuild table cells & index maps cleanly after reordering, adding, or removing mods."""
        if not self._current_result:
            return
        if checked_ids is None:
            checked_ids = set(self._selected_item_ids())

        res = self._current_result
        self._items_by_id = {it.item_id: it for it in res.items}
        self._row_by_id = {}

        self.mods_table.blockSignals(True)
        self.mods_table.setUpdatesEnabled(False)
        self.mods_table.setRowCount(len(res.items))
        for row, item in enumerate(res.items):
            self._row_by_id[item.item_id] = row

            c0 = QtWidgets.QTableWidgetItem()
            c0.setFlags(
                QtCore.Qt.ItemFlag.ItemIsUserCheckable
                | QtCore.Qt.ItemFlag.ItemIsEnabled
                | QtCore.Qt.ItemFlag.ItemIsSelectable
            )
            c0.setCheckState(
                QtCore.Qt.CheckState.Checked
                if item.item_id in checked_ids
                else QtCore.Qt.CheckState.Unchecked
            )

            c1 = QtWidgets.QTableWidgetItem(str(row + 1))
            c1.setTextAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
            c2 = QtWidgets.QTableWidgetItem(item.item_id)

            display_name = clean_mod_title(item.title) or item.title
            if item.is_dependency:
                display_name = f"{display_name} [Dep]"
            c3 = QtWidgets.QTableWidgetItem(display_name)
            if display_name != item.title:
                c3.setToolTip(f"Original Steam title: {item.title}")

            c4 = QtWidgets.QTableWidgetItem(format_bytes(item.file_size))
            c4.setTextAlignment(
                QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter
            )
            c5 = QtWidgets.QTableWidgetItem(item.status)
            c5.setForeground(QtGui.QColor(self._color_for_status(item.status)))
            c6 = QtWidgets.QTableWidgetItem("📂")
            c6.setTextAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
            c6.setToolTip("Open file location in Explorer")

            self.mods_table.setItem(row, 0, c0)
            self.mods_table.setItem(row, 1, c1)
            self.mods_table.setItem(row, 2, c2)
            self.mods_table.setItem(row, 3, c3)
            self.mods_table.setItem(row, 4, c4)
            self.mods_table.setItem(row, 5, c5)
            self.mods_table.setItem(row, 6, c6)
        self.mods_table.setUpdatesEnabled(True)
        self.mods_table.blockSignals(False)

        self.setWindowTitle(f"{res.title} — WorkshopSync — {WATERMARK_TEXT}")
        self.active_collection_label.setText(f"Collection: {res.title} ({res.source_id})")
        self.prog_sub_label.setText(f"mods ready · {res.title}")
        self._update_collection_banner()
        self._recompute_batch_bars()
        self._apply_table_filter()
        self._refresh_breakdown()
        self._refresh_controls()

    def _move_item_in_pack(self, item_id: str, delta: int) -> None:
        if not self._current_result or self._is_busy:
            return
        items = self._current_result.items
        idx = next((i for i, it in enumerate(items) if it.item_id == item_id), -1)
        new_idx = idx + delta
        if idx < 0 or not (0 <= new_idx < len(items)):
            return
        checked_ids = set(self._selected_item_ids())
        items[idx], items[new_idx] = items[new_idx], items[idx]
        self._sync_table_rows_with_current_result(checked_ids)
        self.mods_table.selectRow(new_idx)
        self.footer_status_label.setText(
            f"Moved '{clean_mod_title(items[new_idx].title)}' to #{new_idx + 1}."
        )

    def _remove_item_from_pack(self, item_id: str) -> None:
        if not self._current_result or self._is_busy:
            return
        checked_ids = set(self._selected_item_ids())
        checked_ids.discard(item_id)
        removed = self._items_by_id.get(item_id)
        self._current_result.items = [
            it for it in self._current_result.items if it.item_id != item_id
        ]
        self._failed_ids = [fid for fid in self._failed_ids if fid != item_id]
        self._sync_table_rows_with_current_result(checked_ids)
        self._refresh_local_statuses()
        label = clean_mod_title(removed.title) if removed else item_id
        self.footer_status_label.setText(
            f"Removed '{label}' from pack ({len(self._current_result.items)} left)."
        )

    def _on_add_mods_clicked(self, start_fresh: bool = False) -> None:
        if self._is_busy:
            return
        title = (
            "New Custom Pack"
            if (start_fresh or not self._current_result)
            else self._current_result.title
        )
        dlg = AddModsDialog(self, title)
        if dlg.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return
        raw_add = dlg.raw_text()
        if not raw_add:
            return

        if start_fresh:
            self._current_result = None
            self._items_by_id = {}
            self._row_by_id = {}
            self._active_pack_meta = {"pack_id": "", "author": "", "notes": ""}

        self._is_busy = True
        self._set_status_pill("Adding...", "active")
        self.footer_status_label.setText("Resolving mods to add to your pack...")
        self._refresh_controls()
        api_key = self.steam_api_key_edit.text().strip()

        def _worker() -> None:
            try:
                res, _meta = self._resolve_any_input(
                    raw_add,
                    progress_cb=self.signals.status_changed.emit,
                    api_key=api_key,
                )
                self.signals.append_succeeded.emit(res)
            except Exception as exc:
                self.signals.worker_failed.emit(str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    @QtCore.Slot(object)
    def _on_append_succeeded(self, incoming: CollectionResult) -> None:
        self._is_busy = False
        if self._current_result is None:
            self._loaded_url_key = incoming.source_id
            self._populate_table(incoming)
            auto_msg = self._try_auto_configure_game(incoming.app_id)
            self._refresh_local_statuses()
            self._update_suggested_preset_banner()
            self._set_status_pill("Ready", "done")
            self.footer_status_label.setText(
                auto_msg or f"Created pack with {len(incoming.items)} mod(s)."
            )
            self._refresh_controls()
            return

        checked_ids = set(self._selected_item_ids())
        existing_ids = {it.item_id for it in self._current_result.items}
        added_count = 0
        skipped_dups = 0
        for item in incoming.items:
            if item.item_id in existing_ids:
                skipped_dups += 1
                continue
            existing_ids.add(item.item_id)
            self._current_result.items.append(item)
            checked_ids.add(item.item_id)
            added_count += 1
        if added_count > 0:
            self._current_result.is_collection = True
            self._sync_table_rows_with_current_result(checked_ids)
            self._refresh_local_statuses()
        self._set_status_pill("Ready", "done")
        dup_note = f" ({skipped_dups} already in pack)" if skipped_dups else ""
        self.footer_status_label.setText(
            f"Added {added_count} mod(s) to '{self._current_result.title}'{dup_note}."
        )
        self._refresh_controls()

    def _on_customize_share_clicked(self) -> None:
        if not self._current_result or not self._current_result.items or self._is_busy:
            return
        res = self._current_result
        checked_set = set(self._selected_item_ids())
        checked_items = [it for it in res.items if it.item_id in checked_set]
        pack = CustomModpack(
            pack_id=self._active_pack_meta.get("pack_id") or "",
            title=res.title,
            app_id=res.app_id,
            author=self._active_pack_meta.get("author") or "",
            notes=self._active_pack_meta.get("notes") or "",
            source_id=res.source_id,
            items=list(res.items),
        )
        dlg = CustomizePackDialog(self, DATA_DIR, pack, checked_items=checked_items)
        dlg.exec()

        edited = dlg.saved_pack or dlg.build_pack()
        if edited.title and edited.title != res.title:
            res.title = edited.title
            self.setWindowTitle(f"{res.title} — WorkshopSync — {WATERMARK_TEXT}")
            self.active_collection_label.setText(f"Collection: {res.title} ({res.source_id})")
            self.prog_sub_label.setText(f"mods ready · {res.title}")
            self._update_collection_banner()
        self._active_pack_meta = {
            "pack_id": edited.pack_id,
            "author": edited.author,
            "notes": edited.notes,
        }
        if dlg.did_save:
            self._saved_packs = load_saved_packs(DATA_DIR)
            self.footer_status_label.setText(
                f"Saved '{edited.title}' to Packs ▾ ({len(edited.items)} mods)."
            )

    def _on_fix_folder_clicked(self) -> None:
        if self._is_busy:
            return
        default_dl = Path.home() / "Downloads" / "WorkshopMods"
        cur_dest = Path(self.dest_edit.text().strip() or str(default_dl))
        initial_src = (
            default_dl
            if default_dl.is_dir() and any(p.is_dir() for p in default_dl.iterdir())
            else cur_dest
        )
        initial_app = self._current_result.app_id if self._current_result else ""
        dlg = InstallToGameDialog(
            self,
            self._custom_presets,
            initial_source=initial_src,
            initial_app_id=initial_app,
        )
        dlg.exec()
        self._refresh_local_statuses()

    def _try_auto_configure_game(self, app_id: str) -> str:
        if not self.auto_setup_chk.isChecked():
            return ""
        game_name, detected_path, preset = detect_game_mod_dir(app_id, self._custom_presets)
        if not detected_path or not preset:
            return ""
        default_norm = os.path.normcase(
            os.path.normpath(str(Path.home() / "Downloads" / "WorkshopMods"))
        )
        cur_norm = os.path.normcase(os.path.normpath(self.dest_edit.text().strip() or ""))
        if cur_norm not in ("", default_norm):
            return ""
        self._loading_settings = True
        self.dest_edit.setText(str(detected_path))
        if preset.default_layout in CODE_TO_INDEX:
            self.layout_combo.setCurrentIndex(CODE_TO_INDEX[preset.default_layout])
        if preset.app_id in self._preset_ids:
            self.preset_combo.setCurrentIndex(self._preset_ids.index(preset.app_id))
        self._loading_settings = False
        self._save_settings()
        return f"Auto-configured for {game_name} → {detected_path}"

    @QtCore.Slot(str, object, bool)
    def _on_fetch_succeeded(
        self, raw_input: str, result: CollectionResult, standalone: bool
    ) -> None:
        self._loaded_url_key = raw_input
        self._active_pack_meta = (
            dict(self._pending_share_meta)
            if self._pending_share_meta
            else {"pack_id": "", "author": "", "notes": ""}
        )
        self._pending_share_meta = None
        self._record_known_dir(self.dest_edit.text().strip())
        self._populate_table(result)
        auto_msg = self._try_auto_configure_game(result.app_id)
        self._record_collection(raw_input, result, self.dest_edit.text().strip())
        if standalone:
            self._is_busy = False
            self._refresh_local_statuses()
            self._update_suggested_preset_banner()
            self._set_status_pill("Ready", "done")
            self.footer_status_label.setText(
                auto_msg or f"Loaded {len(result.items)} mod(s). Ready to download."
            )
            self._refresh_controls()

    @QtCore.Slot(object)
    def _on_download_finished(self, summary: DownloadSummary) -> None:
        self._is_busy = False
        self._failed_ids = list(summary.failed_ids)
        self._failed_reasons = dict(summary.failed_reasons)
        self.stop_btn.setText("Stop")
        self.speed_value_label.setText("0.0 MB/s")
        self.speed_badge.setText("COMPLETE" if not summary.failed_ids else "FINISHED")
        self._refresh_controls()
        self._refresh_breakdown()

        if summary.cancelled:
            self._set_status_pill("Stopped", "error")
            self.active_title_label.setText("Download stopped")
            self.footer_status_label.setText("Stopped by user.")
            return

        if self.sound_chk.isChecked():
            _play_completion_sound()

        if summary.needs_steam_login:
            self._set_status_pill("Login Needed", "error")
            QtWidgets.QMessageBox.warning(
                self,
                "Steam Login Required",
                "Some items failed with 'No subscription' or 'Access Denied'.\n\n"
                "Open Settings (gear icon on the left rail), enable 'Use Steam Account', "
                "enter an account that owns the game, and click 'Retry Failed'.",
            )
            return

        if not summary.failed_ids:
            self._set_status_pill("Complete", "done")
            self.active_title_label.setText("All mods ready!")
            self.active_progress.setValue(100)
            self._show_completion_dialog(summary)
        else:
            self._set_status_pill(f"{len(summary.failed_ids)} Failed", "error")
            self.active_title_label.setText(f"{len(summary.failed_ids)} mod(s) need retry")
            self._show_failure_dialog(summary)

    def _show_failure_dialog(self, summary: DownloadSummary) -> None:
        col_name = self._current_result.title if self._current_result else "Workshop Collection"
        preview_lines: list[str] = []
        for fid in summary.failed_ids[:5]:
            item = self._items_by_id.get(fid)
            title = clean_mod_title(item.title) if item else f"Workshop Item {fid}"
            reason = summary.failed_reasons.get(fid, "Download failed")
            preview_lines.append(f"• {title} [{fid}] — {reason}")
        if len(summary.failed_ids) > 5:
            preview_lines.append(f"…and {len(summary.failed_ids) - 5} more.")

        box = QtWidgets.QMessageBox(self)
        box.setIcon(QtWidgets.QMessageBox.Icon.Warning)
        box.setWindowTitle("Finished With Some Failures")
        box.setText(
            f"Collection: {col_name}\n"
            f"Downloaded: {summary.downloaded}  ·  Skipped: {summary.skipped}  ·  "
            f"Failed: {len(summary.failed_ids)}\n\n"
            + "\n".join(preview_lines)
        )
        inspect_btn = box.addButton(
            "🔍 Verify && Sync / View All", QtWidgets.QMessageBox.ButtonRole.ActionRole
        )
        retry_btn = box.addButton("Retry Failed Now", QtWidgets.QMessageBox.ButtonRole.ActionRole)
        box.addButton("Close", QtWidgets.QMessageBox.ButtonRole.RejectRole)
        box.exec()
        clicked = box.clickedButton()
        if clicked == inspect_btn:
            self._on_verify_sync_clicked()
        elif clicked == retry_btn:
            self._on_retry_clicked()

    def _show_completion_dialog(self, summary: DownloadSummary) -> None:
        box = QtWidgets.QMessageBox(self)
        box.setIcon(QtWidgets.QMessageBox.Icon.Information)
        box.setWindowTitle("Download Complete")
        text = (
            f"All {summary.total} mod(s) are ready!\n\n"
            f"Downloaded: {summary.downloaded}\n"
            f"Skipped (already up to date): {summary.skipped}"
        )
        if summary.downloaded >= 3:
            text += (
                "\n\nFree & open-source by Off-Script Studios — "
                "if this saved you time, consider buying a coffee!"
            )
        box.setText(text)
        open_btn = box.addButton("Open Folder", QtWidgets.QMessageBox.ButtonRole.ActionRole)
        coffee_btn = None
        if summary.downloaded >= 3:
            coffee_btn = box.addButton(
                "☕ Buy Me a Coffee", QtWidgets.QMessageBox.ButtonRole.ActionRole
            )
        box.addButton("OK", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        box.exec()
        clicked = box.clickedButton()
        if clicked == open_btn:
            self._on_open_folder_clicked()
        elif coffee_btn is not None and clicked == coffee_btn:
            webbrowser.open(BUY_ME_A_COFFEE_URL)

    @QtCore.Slot(str)
    def _on_worker_failed(self, error_msg: str) -> None:
        self._is_busy = False
        self.stop_btn.setText("Stop")
        self._set_status_pill("Error", "error")
        self.footer_status_label.setText(f"Error: {error_msg}")
        self._refresh_controls()
        QtWidgets.QMessageBox.critical(self, "Error", error_msg)

    def _check_updates_async(self, manual: bool = False) -> None:
        if self._checking_updates:
            return
        self._checking_updates = True
        if manual:
            self.footer_status_label.setText("Checking GitHub Releases for WorkshopSync updates...")

        def _worker() -> None:
            try:
                info = check_for_update(current_version=APP_VERSION)
                self.signals.update_check_finished.emit(info, manual)
            except Exception as exc:
                self.signals.update_check_failed.emit(str(exc), manual)

        threading.Thread(target=_worker, daemon=True).start()

    @QtCore.Slot(object, bool)
    def _on_update_check_finished(self, info: UpdateInfo | None, manual: bool) -> None:
        self._checking_updates = False
        if info is None:
            return
        if info.is_available:
            self._latest_update = info
            self.update_pill_btn.setText(f"Update v{info.latest_version}")
            self.update_pill_btn.setVisible(True)
            self.footer_status_label.setText(
                f"WorkshopSync v{info.latest_version} is available! Click 'Update v{info.latest_version}' above."
            )
            if manual:
                self._on_open_update_dialog()
        else:
            self.update_pill_btn.setVisible(False)
            if manual:
                self.footer_status_label.setText(
                    f"WorkshopSync v{APP_VERSION} is up to date."
                )
                QtWidgets.QMessageBox.information(
                    self,
                    "Up to Date",
                    f"WorkshopSync is already up to date (v{APP_VERSION}).",
                )

    @QtCore.Slot(str, bool)
    def _on_update_check_failed(self, error_msg: str, manual: bool) -> None:
        self._checking_updates = False
        if not manual:
            return
        self.footer_status_label.setText(f"Update check failed: {error_msg}")
        box = QtWidgets.QMessageBox(self)
        box.setIcon(QtWidgets.QMessageBox.Icon.Warning)
        box.setWindowTitle("Update Check Failed")
        box.setText(f"Could not check GitHub Releases for updates:\n\n{error_msg}")
        open_btn = box.addButton("Open Releases Page", QtWidgets.QMessageBox.ButtonRole.ActionRole)
        box.addButton("OK", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        box.exec()
        if box.clickedButton() == open_btn:
            webbrowser.open(f"{GITHUB_URL}/releases")

    def _on_open_update_dialog(self) -> None:
        if self._latest_update is None:
            self._check_updates_async(manual=True)
            return
        dlg = UpdateDialog(self, self._latest_update)
        dlg.exec()

    def closeEvent(self, event: QtGui.QCloseEvent) -> None:
        if self._is_busy:
            reply = QtWidgets.QMessageBox.question(
                self,
                "Download in Progress",
                "SteamCMD is currently running. Stop the download and exit?",
                QtWidgets.QMessageBox.StandardButton.Yes
                | QtWidgets.QMessageBox.StandardButton.No,
            )
            if reply != QtWidgets.QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self.runner.cancel()
        self._save_settings()
        event.accept()


def main() -> None:
    QtWidgets.QApplication.setHighDpiScaleFactorRoundingPolicy(
        QtCore.Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QtWidgets.QApplication(sys.argv)
    app.setStyle("Fusion")
    window = MainWindow()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
