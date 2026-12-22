"""Desktop Angry Birds (Windows Desktop Overlay).

Launch on Windows with:
    python main.py           # Play directly on top of your real Windows desktop
    python main.py --demo    # Safe mock desktop mode (does not hide real icons)
    python main.py --restore # Emergency helper to re-show real desktop icons

Features:
- Dual-factor launch power: pull distance + mouse hold duration (0 ~ 2.0s).
- Tight visual-matched OBB hitboxes (optional toggle via `H` or toolbar button).
- Per-shot scoring, precision/combo/overcharge/clear bonuses, persistent score
  history (`~/.desktop_angry_birds_scores.json`), and new high-score celebration.
"""

from __future__ import annotations

import argparse
import atexit
import math
from pathlib import Path
import signal
import sys
import time
from typing import Dict

from PyQt6.QtCore import QFileInfo, QPointF, QRectF, Qt, QTimer
from PyQt6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QRadialGradient,
)
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
    QFileIconProvider,
)

from physics import (
    DesktopIconBody,
    LaunchParams,
    PhysicsWorld,
    load_score_history,
    save_score_history,
)
from win_desktop import (
    DesktopIconInfo,
    build_fallback_desktop_icons,
    find_desktop_listview,
    get_work_area,
    is_windows,
    read_real_desktop_icons,
    set_desktop_icons_visible,
)

SCORE_FILE = Path.home() / ".desktop_angry_birds_scores.json"


def _lerp_color(a: QColor, b: QColor, t: float) -> QColor:
    x = max(0.0, min(1.0, t))
    return QColor(
        int(a.red() + (b.red() - a.red()) * x),
        int(a.green() + (b.green() - a.green()) * x),
        int(a.blue() + (b.blue() - a.blue()) * x),
        int(a.alpha() + (b.alpha() - a.alpha()) * x),
    )


class DesktopBirdOverlay(QWidget):
    """Frameless transparent overlay that turns desktop icons into physics bodies."""

    def __init__(self, demo_mode: bool = False) -> None:
        super().__init__()
        self.demo_mode = demo_mode or (not is_windows())
        self._desktop_hwnd = 0
        self._icons_hidden = False
        self._slingshot_on_right = True
        self._show_hitboxes = False
        self._last_saved_count = 0

        screen = QGuiApplication.primaryScreen()
        geo = screen.geometry()
        dpr = screen.devicePixelRatio() or 1.0
        self._screen_w = float(geo.width())
        self._screen_h = float(geo.height())

        if is_windows() and not self.demo_mode:
            _wl, _wt, _wr, wb = get_work_area()
            floor_y = (wb - geo.top()) / max(0.5, dpr)
            floor_y = max(self._screen_h - 120.0, min(self._screen_h - 4.0, floor_y))
        else:
            floor_y = self._screen_h - 48.0

        slingshot_x = self._screen_w - 220.0
        slingshot_y = floor_y - 128.0
        self.world = PhysicsWorld(
            width=self._screen_w,
            height=self._screen_h,
            floor_y=floor_y,
            slingshot_x=slingshot_x,
            slingshot_y=slingshot_y,
        )

        # Load persisted score history.
        best, hist = load_score_history(SCORE_FILE)
        self.world.set_history(best, hist)
        self._last_saved_count = len(self.world.history)

        self._dragging = False
        self._drag_start_time = 0.0
        self._drag_bird_x = slingshot_x
        self._drag_bird_y = slingshot_y
        self._live_params: LaunchParams | None = None
        self._last_frame_time = time.monotonic()

        self._icon_provider = QFileIconProvider()
        self._pixmaps: Dict[int, QPixmap] = {}

        icon_infos: list[DesktopIconInfo] = []
        if is_windows() and not self.demo_mode:
            self._desktop_hwnd = find_desktop_listview()
            icon_infos = read_real_desktop_icons(
                self._desktop_hwnd,
                dpr=dpr,
                screen_offset_x=geo.left(),
                screen_offset_y=geo.top(),
            )
            if self._desktop_hwnd:
                self._icons_hidden = set_desktop_icons_visible(self._desktop_hwnd, False)
                atexit.register(self.restore_system_desktop)

        if not icon_infos:
            icon_infos = build_fallback_desktop_icons(int(self._screen_w), int(floor_y))

        for info in icon_infos:
            # Match tight graphic hitbox directly to the rendered 48x48 icon glyph.
            body = DesktopIconBody(
                orig_x=info.x,
                orig_y=info.y,
                width=info.width,
                height=info.height,
                label=info.label,
                file_path=info.file_path,
                kind=info.kind,
                hit_w=44.0,
                hit_h=44.0,
                hit_offset_y=-info.height * 0.5 + 26.0,
            )
            self.world.add_icon(body)
            self._cache_icon_pixmap(id(body), info.file_path)

        self.setWindowTitle("桌面愤怒小鸟")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setGeometry(geo)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)

        self._build_toolbar()
        self._build_history_panel()

        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._on_tick)
        self._timer.start()

    def _cache_icon_pixmap(self, key: int, file_path: str) -> None:
        if not file_path:
            return
        try:
            qicon = self._icon_provider.icon(QFileInfo(file_path))
            pm = qicon.pixmap(48, 48)
            if not pm.isNull():
                self._pixmaps[key] = pm
        except Exception:
            pass

    def _build_toolbar(self) -> None:
        bar = QFrame(self)
        bar.setObjectName("toolbar")
        bar.setStyleSheet(
            """
            QFrame#toolbar {
                background-color: rgba(15, 23, 42, 218);
                border: 1px solid rgba(255, 255, 255, 48);
                border-radius: 14px;
            }
            QPushButton {
                color: #f8fafc;
                background-color: rgba(255, 255, 255, 22);
                border: 1px solid rgba(255, 255, 255, 34);
                border-radius: 9px;
                padding: 5px 10px;
                font-size: 12px;
                font-weight: 600;
            }
            QPushButton:hover { background-color: rgba(255, 255, 255, 45); }
            QPushButton#cleanupBtn {
                background-color: rgba(14, 165, 233, 215);
                border-color: rgba(125, 211, 252, 160);
            }
            QPushButton#exitBtn {
                background-color: rgba(239, 68, 68, 190);
                border-color: rgba(252, 165, 165, 130);
            }
            QLabel { color: #e2e8f0; font-size: 12px; padding: 0 5px; }
            QLabel#bestLabel { color: #fde047; font-weight: 700; }
            """
        )

        layout = QHBoxLayout(bar)
        layout.setContentsMargins(10, 7, 10, 7)
        layout.setSpacing(6)

        self._score_label = QLabel("得分 0")
        layout.addWidget(self._score_label)

        self._best_label = QLabel(f"🏆 {self.world.best_score}")
        self._best_label.setObjectName("bestLabel")
        layout.addWidget(self._best_label)

        self._status_label = QLabel("0 / 0")
        layout.addWidget(self._status_label)

        hist_btn = QPushButton("📋 记录")
        hist_btn.clicked.connect(self._toggle_history)
        layout.addWidget(hist_btn)

        self._hitbox_btn = QPushButton("🎯 判定框")
        self._hitbox_btn.setToolTip("显示/隐藏精确打击范围 (H)")
        self._hitbox_btn.clicked.connect(self._toggle_hitboxes)
        layout.addWidget(self._hitbox_btn)

        cleanup_btn = QPushButton("🧹 打扫战场")
        cleanup_btn.setObjectName("cleanupBtn")
        cleanup_btn.clicked.connect(self._handle_cleanup)
        layout.addWidget(cleanup_btn)

        reload_btn = QPushButton("🐦 装填")
        reload_btn.clicked.connect(self._handle_reload)
        layout.addWidget(reload_btn)

        swap_btn = QPushButton("⇄ 换边")
        swap_btn.clicked.connect(self._handle_swap_side)
        layout.addWidget(swap_btn)

        exit_btn = QPushButton("✕ 退出")
        exit_btn.setObjectName("exitBtn")
        exit_btn.clicked.connect(self.close)
        layout.addWidget(exit_btn)

        bar.adjustSize()
        bar.move(max(12, int(self._screen_w - bar.width() - 18)), 16)
        self._toolbar = bar

    def _build_history_panel(self) -> None:
        panel = QFrame(self)
        panel.setObjectName("histPanel")
        panel.setFixedSize(290, 320)
        panel.setStyleSheet(
            """
            QFrame#histPanel {
                background-color: rgba(15, 23, 42, 232);
                border: 1px solid rgba(255, 255, 255, 50);
                border-radius: 14px;
            }
            QLabel { color: #f1f5f9; font-size: 12px; }
            QPushButton {
                color: #fca5a5;
                background: rgba(239, 68, 68, 40);
                border: 1px solid rgba(239, 68, 68, 80);
                border-radius: 6px;
                padding: 3px 8px;
                font-size: 11px;
            }
            QScrollArea { background: transparent; border: none; }
            """
        )
        root = QVBoxLayout(panel)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(6)

        head = QHBoxLayout()
        title = QLabel("🏆 评分记录")
        title.setStyleSheet("font-weight: 700; font-size: 13px; color: #fde047;")
        head.addWidget(title)
        head.addStretch()
        clear_btn = QPushButton("清空")
        clear_btn.clicked.connect(self._handle_clear_history)
        head.addWidget(clear_btn)
        root.addLayout(head)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        inner = QWidget()
        inner.setStyleSheet("background: transparent;")
        self._hist_layout = QVBoxLayout(inner)
        self._hist_layout.setContentsMargins(0, 0, 0, 0)
        self._hist_layout.setSpacing(4)
        self._hist_layout.addStretch()
        scroll.setWidget(inner)
        root.addWidget(scroll)

        panel.move(max(12, int(self._screen_w - panel.width() - 18)), 64)
        panel.hide()
        self._hist_panel = panel
        self._refresh_history_list()

    def _refresh_history_list(self) -> None:
        while self._hist_layout.count() > 0:
            item = self._hist_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        if not self.world.history:
            empty = QLabel("暂无记录，发射小鸟来创造第一笔分数吧！")
            empty.setStyleSheet("color: #94a3b8; padding: 12px 0;")
            empty.setWordWrap(True)
            self._hist_layout.addWidget(empty)
        else:
            for rec in self.world.history[:25]:
                row = QFrame()
                row.setStyleSheet(
                    "background: rgba(255,255,255,14); border-radius: 7px; padding: 2px;"
                    if not rec.is_new_record
                    else "background: rgba(250,204,21,36); border: 1px solid rgba(250,204,21,110); border-radius: 7px; padding: 2px;"
                )
                hl = QHBoxLayout(row)
                hl.setContentsMargins(8, 4, 8, 4)
                badge = " 🏆" if rec.is_new_record else ""
                left = QLabel(f"#{rec.id} {rec.timestamp}")
                left.setStyleSheet("color: #94a3b8; font-size: 11px;")
                mid = QLabel(f"落{rec.knocked} · 连击x{rec.max_combo}")
                mid.setStyleSheet("color: #cbd5e1; font-size: 11px;")
                right = QLabel(f"{rec.score} 分{badge}")
                right.setStyleSheet(
                    "color: #fde047; font-weight: 700; font-size: 12px;"
                    if rec.is_new_record
                    else "color: #f8fafc; font-weight: 700; font-size: 12px;"
                )
                hl.addWidget(left)
                hl.addStretch()
                hl.addWidget(mid)
                hl.addSpacing(8)
                hl.addWidget(right)
                self._hist_layout.addWidget(row)
        self._hist_layout.addStretch()

    def _toggle_history(self) -> None:
        if self._hist_panel.isVisible():
            self._hist_panel.hide()
        else:
            self._refresh_history_list()
            self._hist_panel.show()
            self._hist_panel.raise_()

    def _toggle_hitboxes(self) -> None:
        self._show_hitboxes = not self._show_hitboxes
        self._hitbox_btn.setText("🎯 判定框: 开" if self._show_hitboxes else "🎯 判定框")
        self.update()

    def _handle_clear_history(self) -> None:
        self.world.clear_history()
        save_score_history(SCORE_FILE, 0, [])
        self._last_saved_count = 0
        self._refresh_history_list()
        self.update()

    def restore_system_desktop(self) -> None:
        if self._icons_hidden and self._desktop_hwnd:
            set_desktop_icons_visible(self._desktop_hwnd, True)
            self._icons_hidden = False

    def closeEvent(self, event) -> None:  # noqa: N802
        self._timer.stop()
        self.world.finalize_current_round()
        save_score_history(SCORE_FILE, self.world.best_score, self.world.history)
        self.restore_system_desktop()
        super().closeEvent(event)

    def _handle_cleanup(self) -> None:
        self._dragging = False
        self._live_params = None
        self.world.start_cleanup()
        self._persist_if_changed()
        self.update()

    def _handle_reload(self) -> None:
        self._dragging = False
        self._live_params = None
        self.world.reload_bird()
        self._persist_if_changed()
        self.update()

    def _handle_swap_side(self) -> None:
        self._slingshot_on_right = not self._slingshot_on_right
        new_x = self._screen_w - 220.0 if self._slingshot_on_right else 220.0
        new_y = self.world.floor_y - 128.0
        self.world.set_slingshot_position(new_x, new_y)
        self._drag_bird_x = new_x
        self._drag_bird_y = new_y
        self.update()

    def _persist_if_changed(self) -> None:
        cur_count = len(self.world.history)
        if cur_count != self._last_saved_count or (
            self.world.last_record and self.world.last_record.is_new_record
        ):
            save_score_history(SCORE_FILE, self.world.best_score, self.world.history)
            self._last_saved_count = cur_count
            if self._hist_panel.isVisible():
                self._refresh_history_list()

    def _on_tick(self) -> None:
        now = time.monotonic()
        dt = now - self._last_frame_time
        self._last_frame_time = now

        if self._dragging:
            hold_seconds = now - self._drag_start_time
            self._live_params = self.world.preview_launch(
                self._drag_bird_x,
                self._drag_bird_y,
                hold_seconds,
            )

        self.world.step(dt)
        self._persist_if_changed()

        self._score_label.setText(f"得分 {self.world.current_score}")
        self._best_label.setText(f"🏆 {self.world.best_score}")
        self._status_label.setText(f"{self.world.knocked_count}/{len(self.world.icons)}")
        self._toolbar.adjustSize()
        self._toolbar.move(max(12, int(self._screen_w - self._toolbar.width() - 18)), 16)
        self.update()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        key = event.key()
        if key == Qt.Key.Key_Escape:
            self.close()
        elif key == Qt.Key.Key_Space:
            self._handle_cleanup()
        elif key == Qt.Key.Key_R:
            self._handle_reload()
        elif key == Qt.Key.Key_H:
            self._toggle_hitboxes()
        else:
            super().keyPressEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() != Qt.MouseButton.LeftButton:
            return
        # Allow clicking to dismiss new-record celebration early.
        if self.world.celebration_timer > 0.0:
            self.world.celebration_timer = 0.0
        pos = event.position()
        dist = math.hypot(pos.x() - self.world.bird.x, pos.y() - self.world.bird.y)
        if not self.world.bird.active and dist <= 62.0:
            self._dragging = True
            self._drag_start_time = time.monotonic()
            self._drag_bird_x, self._drag_bird_y = self.world.clamp_pull_point(pos.x(), pos.y())
            self._live_params = self.world.preview_launch(self._drag_bird_x, self._drag_bird_y, 0.0)
            self.update()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if not self._dragging:
            return
        pos = event.position()
        self._drag_bird_x, self._drag_bird_y = self.world.clamp_pull_point(pos.x(), pos.y())
        hold_seconds = time.monotonic() - self._drag_start_time
        self._live_params = self.world.preview_launch(
            self._drag_bird_x,
            self._drag_bird_y,
            hold_seconds,
        )
        self.update()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() != Qt.MouseButton.LeftButton or not self._dragging:
            return
        hold_seconds = time.monotonic() - self._drag_start_time
        self.world.launch_bird(self._drag_bird_x, self._drag_bird_y, hold_seconds)
        self._dragging = False
        self._live_params = None
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        if self.demo_mode:
            bg = QLinearGradient(0, 0, self._screen_w, self._screen_h)
            bg.setColorAt(0.0, QColor(12, 24, 54, 245))
            bg.setColorAt(0.45, QColor(24, 54, 112, 245))
            bg.setColorAt(1.0, QColor(15, 23, 42, 245))
            painter.fillRect(self.rect(), bg)
            painter.fillRect(
                QRectF(0, self.world.floor_y, self._screen_w, self._screen_h - self.world.floor_y),
                QColor(15, 23, 42, 220),
            )

        if self.world.screen_shake > 0.2:
            amp = self.world.screen_shake
            sx = math.sin(time.monotonic() * 82.0) * amp
            sy = math.cos(time.monotonic() * 97.0) * amp * 0.7
            painter.translate(sx, sy)

        painter.setPen(QPen(QColor(255, 255, 255, 55), 1.5))
        painter.drawLine(QPointF(0, self.world.floor_y), QPointF(self._screen_w, self.world.floor_y))

        for icon in self.world.icons:
            self._draw_icon(painter, icon)

        sx, sy = self.world.slingshot_x, self.world.slingshot_y
        bx = self._drag_bird_x if self._dragging else self.world.bird.x
        by = self._drag_bird_y if self._dragging else self.world.bird.y

        if self._dragging and self._live_params and self._live_params.hold_ratio > 0.35:
            jitter = (self._live_params.hold_ratio - 0.35) * 4.2
            bx += math.sin(time.monotonic() * 75.0) * jitter
            by += math.cos(time.monotonic() * 90.0) * jitter

        self._draw_slingshot_back(painter, sx, sy, bx, by)

        if self._dragging and self._live_params and self._live_params.is_valid:
            self._draw_trajectory(painter, bx, by, self._live_params)
            self._draw_power_hud(painter, sx, sy, self._live_params)

        for i, (tx, ty, over) in enumerate(self.world.bird.trail):
            frac = (i + 1) / max(1, len(self.world.bird.trail))
            r = 3.0 + frac * 4.5
            col = QColor(255, 130, 40, int(190 * frac)) if over else QColor(255, 255, 255, int(140 * frac))
            painter.setBrush(col)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(QPointF(tx, ty), r, r)

        self._draw_bird(painter, bx, by)
        self._draw_slingshot_front(painter, sx, sy, bx, by)

        # Particles (sparks & confetti ribbons).
        for p in self.world.particles:
            c = QColor(p.color)
            c.setAlphaF(max(0.0, min(1.0, p.alpha)))
            painter.setBrush(c)
            painter.setPen(Qt.PenStyle.NoPen)
            if p.shape == "confetti":
                painter.save()
                painter.translate(p.x, p.y)
                painter.rotate(math.degrees(p.rotation))
                painter.drawRect(QRectF(-p.size * 0.65, -p.size * 0.32, p.size * 1.3, p.size * 0.64))
                painter.restore()
            else:
                painter.drawEllipse(QPointF(p.x, p.y), p.size, p.size)

        # Floating score popups.
        for pop in self.world.popups:
            fade = max(0.0, 1.0 - (pop.life / pop.max_life) ** 1.6)
            font = QFont("Microsoft YaHei UI", int(12 * pop.scale), QFont.Weight.Bold)
            painter.setFont(font)
            col = QColor(pop.color)
            col.setAlphaF(fade)
            shadow = QColor(0, 0, 0, int(200 * fade))
            rect = QRectF(pop.x - 90, pop.y - 14, 180, 28)
            painter.setPen(shadow)
            painter.drawText(rect.translated(1.5, 1.5), Qt.AlignmentFlag.AlignCenter, pop.text)
            painter.setPen(col)
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, pop.text)

        # New high-score celebration overlay!
        if self.world.celebration_timer > 0.0 and self.world.celebration_record is not None:
            self._draw_celebration(painter)

        painter.end()

    def _draw_celebration(self, painter: QPainter) -> None:
        rec = self.world.celebration_record
        if rec is None:
            return
        alpha = min(1.0, self.world.celebration_timer / 0.65)
        cw, ch = 360.0, 178.0
        cx = (self._screen_w - cw) * 0.5
        cy = max(90.0, (self.world.floor_y - ch) * 0.34)

        painter.save()
        painter.setOpacity(alpha)
        grad = QLinearGradient(cx, cy, cx, cy + ch)
        grad.setColorAt(0.0, QColor(30, 27, 75, 240))
        grad.setColorAt(1.0, QColor(15, 23, 42, 245))
        painter.setBrush(grad)
        painter.setPen(QPen(QColor(250, 204, 21, 235), 2.5))
        painter.drawRoundedRect(QRectF(cx, cy, cw, ch), 20, 20)

        painter.setFont(QFont("Microsoft YaHei UI", 16, QFont.Weight.Bold))
        painter.setPen(QColor(253, 224, 71))
        painter.drawText(QRectF(cx, cy + 16, cw, 34), Qt.AlignmentFlag.AlignCenter, "🏆 刷新历史最高分！")

        painter.setFont(QFont("Microsoft YaHei UI", 30, QFont.Weight.Black))
        painter.setPen(QColor(255, 255, 255))
        painter.drawText(QRectF(cx, cy + 52, cw, 48), Qt.AlignmentFlag.AlignCenter, f"{rec.score} 分")

        diff = rec.score - self.world.celebration_prev_best
        sub = f"旧纪录 {self.world.celebration_prev_best} → +{diff}  ·  击落 {rec.knocked}  ·  连击 x{rec.max_combo}"
        painter.setFont(QFont("Microsoft YaHei UI", 10))
        painter.setPen(QColor(226, 232, 240))
        painter.drawText(QRectF(cx + 12, cy + 110, cw - 24, 24), Qt.AlignmentFlag.AlignCenter, sub)

        painter.setFont(QFont("Microsoft YaHei UI", 9))
        painter.setPen(QColor(148, 163, 184))
        painter.drawText(QRectF(cx, cy + 142, cw, 20), Qt.AlignmentFlag.AlignCenter, "点击任意处继续玩")
        painter.restore()

    def _draw_icon(self, painter: QPainter, icon: DesktopIconBody) -> None:
        painter.save()
        painter.translate(icon.x, icon.y)
        painter.rotate(math.degrees(icon.angle))

        pm = self._pixmaps.get(id(icon))
        if pm is not None:
            painter.drawPixmap(QRectF(-24, -icon.half_h + icon.hit_offset_y - 2, 48, 48), pm, QRectF(pm.rect()))
        else:
            self._draw_vector_icon(painter, icon.kind, 0.0, icon.hit_offset_y)

        font = QFont("Microsoft YaHei UI", 9)
        painter.setFont(font)
        fm = QFontMetrics(font)
        text = fm.elidedText(icon.label, Qt.TextElideMode.ElideRight, int(icon.width + 10))
        text_rect = QRectF(-icon.width * 0.5 - 5, icon.hit_offset_y + icon.half_h + 2, icon.width + 10, 22)
        painter.setPen(QColor(0, 0, 0, 210))
        painter.drawText(text_rect.translated(1.0, 1.0), Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, text)
        painter.setPen(QColor(255, 255, 255, 248))
        painter.drawText(text_rect, Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, text)
        painter.restore()

        # Optional tight OBB hitbox debug outline.
        if self._show_hitboxes:
            corners = icon.hitbox_corners()
            poly = QPolygonF([QPointF(px, py) for px, py in corners])
            painter.setBrush(QColor(34, 197, 94, 42))
            painter.setPen(QPen(QColor(74, 222, 128, 220), 1.4, Qt.PenStyle.DashLine))
            painter.drawPolygon(poly)

    def _draw_vector_icon(self, painter: QPainter, kind: str, cx: float, cy: float) -> None:
        painter.save()
        painter.translate(cx, cy)
        painter.setPen(Qt.PenStyle.NoPen)

        if kind == "folder":
            painter.setBrush(QColor(245, 182, 44))
            painter.drawRoundedRect(QRectF(-21, -17, 18, 8), 3, 3)
            grad = QLinearGradient(0, -12, 0, 19)
            grad.setColorAt(0.0, QColor(255, 216, 102))
            grad.setColorAt(1.0, QColor(235, 165, 24))
            painter.setBrush(grad)
            painter.drawRoundedRect(QRectF(-21, -11, 42, 30), 4, 4)
        elif kind == "pc":
            painter.setBrush(QColor(15, 23, 42))
            painter.drawRoundedRect(QRectF(-21, -17, 42, 27), 4, 4)
            scr = QLinearGradient(-18, -14, 18, 8)
            scr.setColorAt(0.0, QColor(56, 189, 248))
            scr.setColorAt(1.0, QColor(37, 99, 235))
            painter.setBrush(scr)
            painter.drawRoundedRect(QRectF(-18, -14, 36, 21), 2, 2)
            painter.setBrush(QColor(148, 163, 184))
            painter.drawRect(QRectF(-5, 10, 10, 5))
            painter.drawRoundedRect(QRectF(-13, 14, 26, 4), 2, 2)
        elif kind == "recycle":
            painter.setBrush(QColor(203, 213, 225))
            painter.drawRoundedRect(QRectF(-14, -12, 28, 30), 4, 4)
            painter.setBrush(QColor(100, 116, 139))
            painter.drawRoundedRect(QRectF(-17, -16, 34, 6), 3, 3)
            painter.setBrush(QColor(14, 165, 233))
            painter.drawRoundedRect(QRectF(-8, -4, 16, 14), 3, 3)
        elif kind == "app":
            grad = QLinearGradient(-18, -18, 18, 18)
            grad.setColorAt(0.0, QColor(99, 102, 241))
            grad.setColorAt(1.0, QColor(236, 72, 153))
            painter.setBrush(grad)
            painter.drawRoundedRect(QRectF(-20, -20, 40, 40), 10, 10)
            painter.setBrush(QColor(255, 255, 255, 235))
            painter.drawEllipse(QPointF(0, 0), 9, 9)
        else:
            painter.setBrush(QColor(248, 250, 252))
            painter.setPen(QPen(QColor(148, 163, 184), 1.2))
            painter.drawRoundedRect(QRectF(-16, -20, 32, 40), 3, 3)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(59, 130, 246))
            painter.drawRect(QRectF(-11, -10, 22, 4))
            painter.setBrush(QColor(148, 163, 184))
            painter.drawRect(QRectF(-11, -2, 22, 3))
            painter.drawRect(QRectF(-11, 5, 16, 3))
            painter.drawRect(QRectF(-11, 12, 19, 3))

        painter.restore()

    def _band_color(self) -> QColor:
        if not self._dragging or not self._live_params:
            return QColor(78, 42, 22)
        t = self._live_params.total_power
        if t < 0.55:
            return _lerp_color(QColor(92, 52, 26), QColor(245, 158, 11), t / 0.55)
        return _lerp_color(QColor(245, 158, 11), QColor(239, 68, 68), (t - 0.55) / 0.45)

    def _draw_slingshot_back(self, painter: QPainter, sx: float, sy: float, bx: float, by: float) -> None:
        base_y = self.world.floor_y
        painter.setPen(QPen(QColor(115, 68, 34), 14, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawLine(QPointF(sx, base_y - 4), QPointF(sx, sy + 44))
        painter.setPen(QPen(QColor(98, 56, 26), 11, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawLine(QPointF(sx, sy + 44), QPointF(sx - 18, sy - 4))
        if not self.world.bird.active:
            width = 5.5 if not self._dragging else 4.5 + 3.5 * (self._live_params.hold_ratio if self._live_params else 0.0)
            painter.setPen(QPen(self._band_color(), width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.drawLine(QPointF(sx - 18, sy - 2), QPointF(bx, by))

    def _draw_slingshot_front(self, painter: QPainter, sx: float, sy: float, bx: float, by: float) -> None:
        if not self.world.bird.active:
            width = 5.5 if not self._dragging else 4.5 + 3.5 * (self._live_params.hold_ratio if self._live_params else 0.0)
            painter.setPen(QPen(self._band_color(), width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.drawLine(QPointF(sx + 18, sy - 2), QPointF(bx, by))
        painter.setPen(QPen(QColor(138, 84, 42), 11, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawLine(QPointF(sx, sy + 44), QPointF(sx + 18, sy - 4))

    def _draw_trajectory(self, painter: QPainter, bx: float, by: float, params: LaunchParams) -> None:
        points = self.world.predict_trajectory(bx, by, params.vx, params.vy, steps=26, step_dt=0.045)
        for i, (px, py) in enumerate(points):
            fade = max(0.18, 1.0 - i / len(points))
            r = 3.2 + fade * 3.0
            color = QColor(255, 190, 11, int(235 * fade)) if params.is_overcharged else QColor(255, 255, 255, int(230 * fade))
            painter.setBrush(color)
            painter.setPen(QPen(QColor(15, 23, 42, int(120 * fade)), 1.0))
            painter.drawEllipse(QPointF(px, py), r, r)

    def _draw_power_hud(self, painter: QPainter, sx: float, sy: float, params: LaunchParams) -> None:
        box_w, box_h = 200.0, 56.0
        box_x = max(16.0, min(self._screen_w - box_w - 16.0, sx - box_w * 0.5))
        box_y = max(68.0, sy - 115.0)
        painter.setBrush(QColor(15, 23, 42, 220))
        painter.setPen(QPen(QColor(255, 190, 11, 180) if params.is_overcharged else QColor(255, 255, 255, 65), 1.4))
        painter.drawRoundedRect(QRectF(box_x, box_y, box_w, box_h), 10, 10)

        painter.setFont(QFont("Microsoft YaHei UI", 9, QFont.Weight.Bold))
        painter.setPen(QColor(255, 214, 102) if params.is_overcharged else QColor(248, 250, 252))
        title = "🔥 满蓄力过载!" if params.is_overcharged else f"综合威力 {int(params.total_power * 100)}%"
        painter.drawText(QRectF(box_x + 10, box_y + 6, box_w - 20, 20), Qt.AlignmentFlag.AlignLeft, title)

        painter.setFont(QFont("Microsoft YaHei UI", 8))
        painter.setPen(QColor(203, 213, 225))
        sub = f"拉距 {int(params.pull_ratio * 100)}% · 蓄力 {params.hold_seconds:.1f}s"
        painter.drawText(QRectF(box_x + 10, box_y + 24, box_w - 20, 16), Qt.AlignmentFlag.AlignLeft, sub)

        bar_rect = QRectF(box_x + 10, box_y + 43, box_w - 20, 6)
        painter.setBrush(QColor(255, 255, 255, 40))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(bar_rect, 3, 3)
        fill_rect = QRectF(bar_rect.left(), bar_rect.top(), bar_rect.width() * params.total_power, bar_rect.height())
        painter.setBrush(_lerp_color(QColor(56, 189, 248), QColor(239, 68, 68), params.total_power))
        painter.drawRoundedRect(fill_rect, 3, 3)

    def _draw_bird(self, painter: QPainter, bx: float, by: float) -> None:
        r = self.world.bird.radius

        if self._dragging and self._live_params:
            hr = self._live_params.hold_ratio
            if hr > 0.04:
                aura = QRadialGradient(bx, by, r * (1.8 + hr * 0.9))
                glow_col = QColor(255, 100, 30, int(110 + 90 * hr)) if self._live_params.is_overcharged else QColor(250, 204, 21, int(90 * hr))
                aura.setColorAt(0.0, glow_col)
                aura.setColorAt(1.0, QColor(255, 100, 30, 0))
                painter.setBrush(aura)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.drawEllipse(QPointF(bx, by), r * (1.8 + hr * 0.9), r * (1.8 + hr * 0.9))

                arc_rect = QRectF(bx - r - 9, by - r - 9, (r + 9) * 2, (r + 9) * 2)
                arc_color = _lerp_color(QColor(56, 189, 248), QColor(239, 68, 68), hr)
                painter.setPen(QPen(arc_color, 4.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawArc(arc_rect, 90 * 16, int(-360 * hr * 16))

        painter.save()
        painter.translate(bx, by)
        if self.world.bird.active:
            painter.rotate(math.degrees(self.world.bird.angle))
        elif self._dragging and self._live_params and self._live_params.is_valid:
            painter.rotate(math.degrees(math.atan2(self._live_params.vy, self._live_params.vx)))

        body_grad = QRadialGradient(-r * 0.25, -r * 0.25, r * 1.3)
        body_grad.setColorAt(0.0, QColor(255, 92, 82))
        body_grad.setColorAt(1.0, QColor(185, 28, 28))
        painter.setBrush(body_grad)
        painter.setPen(QPen(QColor(127, 29, 29), 1.8))
        painter.drawEllipse(QPointF(0, 0), r, r)

        painter.setBrush(QColor(254, 243, 199))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(QPointF(2, r * 0.42), r * 0.58, r * 0.36)

        painter.setBrush(QColor(255, 255, 255))
        painter.setPen(QPen(QColor(15, 23, 42), 1.2))
        painter.drawEllipse(QPointF(5, -4), 6.2, 6.2)
        painter.drawEllipse(QPointF(13, -4), 5.4, 5.4)
        painter.setBrush(QColor(15, 23, 42))
        painter.drawEllipse(QPointF(7, -4), 2.3, 2.3)
        painter.drawEllipse(QPointF(14, -4), 2.1, 2.1)

        painter.setPen(QPen(QColor(15, 23, 42), 3.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.SquareCap))
        painter.drawLine(QPointF(-2, -12), QPointF(10, -7))
        painter.drawLine(QPointF(19, -11), QPointF(10, -7))

        beak = QPainterPath()
        beak.moveTo(10, 2)
        beak.lineTo(24, 6)
        beak.lineTo(10, 11)
        beak.closeSubpath()
        painter.setBrush(QColor(250, 204, 21))
        painter.setPen(QPen(QColor(180, 83, 9), 1.1))
        painter.drawPath(beak)

        painter.setBrush(QColor(220, 38, 38))
        painter.setPen(QPen(QColor(127, 29, 29), 1.1))
        painter.drawEllipse(QPointF(-6, -r + 1), 6, 4)
        painter.drawEllipse(QPointF(-1, -r - 2), 6, 4)
        painter.restore()

        if self._show_hitboxes:
            painter.setBrush(QColor(248, 113, 113, 35))
            painter.setPen(QPen(QColor(248, 113, 113, 220), 1.4, Qt.PenStyle.DashLine))
            painter.drawEllipse(QPointF(bx, by), r, r)


def main() -> int:
    parser = argparse.ArgumentParser(description="桌面愤怒小鸟 (Windows Desktop Angry Birds)")
    parser.add_argument("--demo", action="store_true", help="演示模式：不隐藏真实桌面图标")
    parser.add_argument("--restore", action="store_true", help="紧急恢复显示真实 Windows 桌面图标")
    args = parser.parse_args()

    if args.restore:
        hwnd = find_desktop_listview()
        ok = set_desktop_icons_visible(hwnd, True)
        print("已恢复桌面图标显示。" if ok else "未找到桌面图标句柄（或当前非 Windows 系统）。")
        return 0

    app = QApplication(sys.argv)
    window = DesktopBirdOverlay(demo_mode=args.demo)

    def _safe_exit(*_sig_args) -> None:
        window.restore_system_desktop()
        app.quit()

    signal.signal(signal.SIGINT, _safe_exit)
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
