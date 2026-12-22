# -*- coding: utf-8 -*-
"""桌面愤怒小鸟 - Windows 单文件桌面版 (Desktop Angry Birds)

运行方法 (Windows 10/11, Python 3.10+):
    pip install PyQt6
    python desktop_bird.py           # 直接在真实桌面上玩（只读图标，绝不移动真实文件）
    python desktop_bird.py --demo    # 演示模式（不隐藏真实桌面图标）
    python desktop_bird.py --restore # 紧急恢复显示真实桌面图标

快捷键: Space 打扫战场 | R 装填 | H 显示/隐藏精确判定框 | Esc 退出并恢复桌面
"""

from __future__ import annotations

import argparse, atexit, ctypes, datetime, json, math, os, random, signal, sys, time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

from PyQt6.QtCore import QFileInfo, QPointF, QRectF, Qt, QTimer
from PyQt6.QtGui import (
    QColor, QFont, QFontMetrics, QGuiApplication, QLinearGradient,
    QPainter, QPainterPath, QPen, QPixmap, QPolygonF, QRadialGradient,
)
from PyQt6.QtWidgets import (
    QApplication, QFileIconProvider, QFrame, QHBoxLayout, QLabel,
    QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

SCORE_FILE = Path.home() / ".desktop_angry_birds_scores.json"


# ============================================================
# 1. 基础工具 & 双因子蓄力 + 精确碰撞 + 评分引擎
# ============================================================

def clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def ease_out_back(t: float) -> float:
    c1 = 1.70158
    x = clamp(t, 0.0, 1.0)
    return 1.0 + (c1 + 1.0) * ((x - 1.0) ** 3) + c1 * ((x - 1.0) ** 2)


def lerp_color(a: QColor, b: QColor, t: float) -> QColor:
    x = clamp(t, 0.0, 1.0)
    return QColor(
        int(a.red() + (b.red() - a.red()) * x),
        int(a.green() + (b.green() - a.green()) * x),
        int(a.blue() + (b.blue() - a.blue()) * x),
        int(a.alpha() + (b.alpha() - a.alpha()) * x),
    )


@dataclass(frozen=True)
class SlingshotConfig:
    max_pull: float = 150.0
    min_pull: float = 14.0
    max_hold_seconds: float = 2.0
    min_speed: float = 360.0
    pull_speed_range: float = 960.0
    min_hold_multiplier: float = 0.72
    max_hold_multiplier: float = 1.90
    overcharge_threshold: float = 0.85
    gravity: float = 1100.0


@dataclass(frozen=True)
class LaunchParams:
    pull_distance: float
    pull_ratio: float
    hold_seconds: float
    hold_ratio: float
    speed: float
    vx: float
    vy: float
    total_power: float
    is_valid: bool
    is_overcharged: bool
    mass_scale: float


def compute_launch_parameters(pull_dx: float, pull_dy: float, hold_seconds: float, cfg: SlingshotConfig | None = None) -> LaunchParams:
    c = cfg or SlingshotConfig()
    raw_dist = math.hypot(pull_dx, pull_dy)
    clamped = min(raw_dist, c.max_pull)
    pull_r = clamp(clamped / c.max_pull, 0.0, 1.0)
    hold_s = max(0.0, hold_seconds)
    hold_r = clamp(hold_s / c.max_hold_seconds, 0.0, 1.0)
    hold_curve = 1.0 - (1.0 - hold_r) ** 2
    hold_mult = c.min_hold_multiplier + (c.max_hold_multiplier - c.min_hold_multiplier) * hold_curve

    if raw_dist < c.min_pull or raw_dist <= 1e-6:
        return LaunchParams(clamped, pull_r, hold_s, hold_r, 0.0, 0.0, 0.0, 0.0, False, False, 1.0)

    dx, dy = pull_dx / raw_dist, pull_dy / raw_dist
    spd = (c.min_speed + c.pull_speed_range * pull_r) * hold_mult
    max_spd = (c.min_speed + c.pull_speed_range) * c.max_hold_multiplier
    over = hold_r >= c.overcharge_threshold and pull_r >= 0.45
    mass = 1.0 + 0.75 * hold_r + (0.25 if over else 0.0)
    return LaunchParams(clamped, pull_r, hold_s, hold_r, spd, dx * spd, dy * spd, clamp(spd / max_spd, 0.0, 1.0), True, over, mass)


@dataclass
class DesktopIconBody:
    orig_x: float
    orig_y: float
    width: float
    height: float
    label: str
    file_path: str = ""
    kind: str = "file"
    hit_w: float = 44.0
    hit_h: float = 44.0
    hit_offset_y: float = -14.0
    x: float = 0.0
    y: float = 0.0
    vx: float = 0.0
    vy: float = 0.0
    angle: float = 0.0
    angular_velocity: float = 0.0
    pinned: bool = True
    restoring: bool = False
    restore_start_x: float = 0.0
    restore_start_y: float = 0.0
    restore_start_angle: float = 0.0
    restore_elapsed: float = 0.0
    restore_delay: float = 0.0
    restore_duration: float = 0.62

    def __post_init__(self) -> None:
        if self.x == 0.0 and self.y == 0.0:
            self.x, self.y = self.orig_x, self.orig_y

    @property
    def half_w(self) -> float:
        return self.hit_w * 0.5

    @property
    def half_h(self) -> float:
        return self.hit_h * 0.5

    def hitbox_center(self) -> Tuple[float, float]:
        return (self.x - self.hit_offset_y * math.sin(self.angle), self.y + self.hit_offset_y * math.cos(self.angle))

    def hitbox_corners(self) -> List[Tuple[float, float]]:
        cx, cy = self.hitbox_center()
        ca, sa = math.cos(self.angle), math.sin(self.angle)
        ux, uy = ca * self.half_w, sa * self.half_w
        vx, vy = -sa * self.half_h, ca * self.half_h
        return [(cx - ux - vx, cy - uy - vy), (cx + ux - vx, cy + uy - vy), (cx + ux + vx, cy + uy + vy), (cx - ux + vx, cy - uy + vy)]


def sat_obb_collision(a: DesktopIconBody, b: DesktopIconBody) -> Tuple[bool, float, float, float]:
    acx, acy = a.hitbox_center()
    bcx, bcy = b.hitbox_center()
    ca, cb = a.hitbox_corners(), b.hitbox_corners()
    axes = [(math.cos(a.angle), math.sin(a.angle)), (-math.sin(a.angle), math.cos(a.angle)),
            (math.cos(b.angle), math.sin(b.angle)), (-math.sin(b.angle), math.cos(b.angle))]
    min_ov, bnx, bny = float("inf"), 0.0, 0.0
    for ax, ay in axes:
        pa = [p[0] * ax + p[1] * ay for p in ca]
        pb = [p[0] * ax + p[1] * ay for p in cb]
        ov = min(max(pa), max(pb)) - max(min(pa), min(pb))
        if ov <= 0.0:
            return False, 0.0, 0.0, 0.0
        if ov < min_ov:
            min_ov, bnx, bny = ov, ax, ay
    if (bcx - acx) * bnx + (bcy - acy) * bny < 0.0:
        bnx, bny = -bnx, -bny
    return True, bnx, bny, min_ov


@dataclass
class BirdBody:
    x: float
    y: float
    vx: float = 0.0
    vy: float = 0.0
    radius: float = 21.0
    angle: float = 0.0
    angular_velocity: float = 0.0
    active: bool = False
    overcharged: bool = False
    mass_scale: float = 1.0
    rest_timer: float = 0.0
    trail: List[Tuple[float, float, bool]] = field(default_factory=list)


@dataclass
class Particle:
    x: float
    y: float
    vx: float
    vy: float
    size: float
    color: str
    alpha: float = 1.0
    life: float = 0.0
    max_life: float = 0.55
    gravity: float = 520.0
    shape: str = "dot"
    rotation: float = 0.0
    spin: float = 0.0


@dataclass
class ScorePopup:
    x: float
    y: float
    text: str
    color: str = "#fde047"
    life: float = 0.0
    max_life: float = 1.05
    scale: float = 1.0


@dataclass
class RoundRecord:
    id: int
    score: int
    knocked: int
    max_combo: int
    power_pct: int
    is_new_record: bool
    timestamp: str

    def to_dict(self) -> dict:
        return self.__dict__.copy()

    @classmethod
    def from_dict(cls, d: dict) -> "RoundRecord":
        return cls(
            id=int(d.get("id", 0)), score=int(d.get("score", 0)), knocked=int(d.get("knocked", 0)),
            max_combo=int(d.get("max_combo", 0)), power_pct=int(d.get("power_pct", 0)),
            is_new_record=bool(d.get("is_new_record", False)), timestamp=str(d.get("timestamp", "")),
        )


def load_scores(path: Path) -> Tuple[int, List[RoundRecord]]:
    try:
        if not path.exists():
            return 0, []
        raw = json.loads(path.read_text(encoding="utf-8"))
        hist = [RoundRecord.from_dict(x) for x in raw.get("history", [])[:50]]
        best = max(int(raw.get("best_score", 0)), max((r.score for r in hist), default=0))
        return best, hist
    except Exception:
        return 0, []


def save_scores(path: Path, best: int, hist: Sequence[RoundRecord]) -> None:
    try:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"best_score": int(best), "history": [r.to_dict() for r in hist[:50]]}, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        pass


class PhysicsWorld:
    def __init__(self, width: float, height: float, floor_y: float, slingshot_x: float, slingshot_y: float) -> None:
        self.width, self.height, self.floor_y = float(width), float(height), float(floor_y)
        self.slingshot_x, self.slingshot_y = float(slingshot_x), float(slingshot_y)
        self.config = SlingshotConfig()
        self.icons: List[DesktopIconBody] = []
        self.particles: List[Particle] = []
        self.popups: List[ScorePopup] = []
        self.bird = BirdBody(self.slingshot_x, self.slingshot_y)
        self.screen_shake = 0.0
        self._rng = random.Random(42)

        self.best_score = 0
        self.history: List[RoundRecord] = []
        self.last_record: RoundRecord | None = None
        self.celebration_timer = 0.0
        self.celebration_record: RoundRecord | None = None
        self.celebration_prev_best = 0
        self.current_score = 0
        self._shot_active = False
        self._shot_knocked = 0
        self._shot_combo = 0
        self._shot_max_combo = 0
        self._shot_power_pct = 0
        self._shot_overcharged = False
        self._shot_clear_done = False
        self._shot_elapsed = 0.0
        self._last_hit_time = 0.0
        self._seq = 0

    def set_history(self, best: int, hist: Sequence[RoundRecord]) -> None:
        self.history = list(hist)
        self.best_score = max(int(best), max((r.score for r in self.history), default=0))
        self._seq = max((r.id for r in self.history), default=0)

    def clear_history(self) -> None:
        self.best_score = 0
        self.history.clear()
        self.last_record = None
        self.celebration_timer = 0.0
        self.celebration_record = None
        self._seq = 0

    def add_icon(self, icon: DesktopIconBody) -> None:
        icon.x, icon.y = icon.orig_x, icon.orig_y
        self.icons.append(icon)

    @property
    def knocked_count(self) -> int:
        return sum(1 for ic in self.icons if not ic.pinned and not ic.restoring)

    def clamp_pull_point(self, px: float, py: float) -> Tuple[float, float]:
        dx, dy = px - self.slingshot_x, py - self.slingshot_y
        d = math.hypot(dx, dy)
        if d > self.config.max_pull and d > 1e-6:
            dx, dy = dx * self.config.max_pull / d, dy * self.config.max_pull / d
        return clamp(self.slingshot_x + dx, self.bird.radius, self.width - self.bird.radius), clamp(self.slingshot_y + dy, self.bird.radius, self.floor_y - self.bird.radius)

    def preview_launch(self, bx: float, by: float, hold_s: float) -> LaunchParams:
        cx, cy = self.clamp_pull_point(bx, by)
        return compute_launch_parameters(self.slingshot_x - cx, self.slingshot_y - cy, hold_s, self.config)

    def predict_trajectory(self, sx: float, sy: float, vx: float, vy: float) -> List[Tuple[float, float]]:
        pts = []
        for i in range(1, 27):
            t = i * 0.045
            px, py = sx + vx * t, sy + vy * t + 0.5 * self.config.gravity * t * t
            if px < -40 or px > self.width + 40 or py > self.floor_y:
                break
            pts.append((px, py))
        return pts

    def launch_bird(self, bx: float, by: float, hold_s: float) -> LaunchParams:
        cx, cy = self.clamp_pull_point(bx, by)
        p = compute_launch_parameters(self.slingshot_x - cx, self.slingshot_y - cy, hold_s, self.config)
        if not p.is_valid:
            self.reload_bird()
            return p
        self.finalize_round()
        self.bird.x, self.bird.y, self.bird.vx, self.bird.vy = cx, cy, p.vx, p.vy
        self.bird.angle, self.bird.angular_velocity = math.atan2(p.vy, p.vx), 0.0
        self.bird.active, self.bird.overcharged, self.bird.mass_scale = True, p.is_overcharged, p.mass_scale
        self.bird.rest_timer, self.bird.trail = 0.0, []
        self.current_score, self._shot_active, self._shot_knocked = 0, True, 0
        self._shot_combo, self._shot_max_combo, self._shot_power_pct = 0, 0, int(round(p.total_power * 100))
        self._shot_overcharged, self._shot_clear_done, self._shot_elapsed, self._last_hit_time = p.is_overcharged, False, 0.0, 0.0
        if p.is_overcharged:
            self.spawn_burst(cx, cy, 14, ("#ff6b35", "#ffbe0b", "#ef4444"), 1.2)
            self.screen_shake = max(self.screen_shake, 5.0)
        return p

    def spawn_burst(self, x: float, y: float, n: int, cols: Sequence[str], scale: float = 1.0) -> None:
        for _ in range(n):
            a, s = self._rng.uniform(0.0, math.tau), self._rng.uniform(90.0, 320.0) * scale
            self.particles.append(Particle(x, y, math.cos(a) * s, math.sin(a) * s - 90.0, self._rng.uniform(3.0, 7.0), self._rng.choice(cols), max_life=self._rng.uniform(0.30, 0.68)))

    def spawn_confetti(self, n: int = 95) -> None:
        cols = ("#facc15", "#f97316", "#ef4444", "#38bdf8", "#22c55e", "#a855f7", "#ec4899")
        for _ in range(n):
            a, s = self._rng.uniform(-math.pi * 0.9, -math.pi * 0.1), self._rng.uniform(130.0, 420.0)
            self.particles.append(Particle(self._rng.uniform(self.width * 0.15, self.width * 0.85), self._rng.uniform(self.height * 0.08, self.height * 0.32),
                                           math.cos(a) * s, math.sin(a) * s - 40.0, self._rng.uniform(5.0, 9.5), self._rng.choice(cols),
                                           max_life=self._rng.uniform(1.6, 2.8), gravity=260.0, shape="confetti", rotation=self._rng.uniform(0.0, math.tau), spin=self._rng.uniform(-9.0, 9.0)))

    def _award(self, direct: bool, precision: bool, hx: float, hy: float) -> None:
        if not self._shot_active:
            return
        self._shot_knocked += 1
        self._shot_combo += 1
        self._shot_max_combo = max(self._shot_max_combo, self._shot_combo)
        self._last_hit_time = self._shot_elapsed
        pts, tags = 100, []
        if direct:
            pts += 50
        if precision:
            pts += 40
            tags.append("精准!")
        if self._shot_combo >= 2:
            pts += 60 * (self._shot_combo - 1)
            tags.append(f"{self._shot_combo}连击")
        if self._shot_overcharged:
            pts = int(round(pts * 1.2))
            tags.append("过载×1.2")
        self.current_score += pts
        self.popups.append(ScorePopup(hx, hy - 16.0, f"+{pts}" + (" " + " ".join(tags) if tags else ""), "#fde047" if precision or self._shot_combo >= 2 else "#ffffff", scale=1.18 if precision or self._shot_combo >= 2 else 1.0))
        if self.icons and not self._shot_clear_done and all(not ic.pinned for ic in self.icons):
            self._shot_clear_done = True
            self.current_score += 300
            self.popups.append(ScorePopup(self.width * 0.42, self.floor_y * 0.42, "全清桌面! +300", "#38bdf8", max_life=1.45, scale=1.35))

    def finalize_round(self) -> RoundRecord | None:
        if not self._shot_active:
            return None
        self._shot_active = False
        prev = self.best_score
        is_new = self.current_score > 0 and self.current_score > prev
        self._seq += 1
        rec = RoundRecord(self._seq, self.current_score, self._shot_knocked, self._shot_max_combo, self._shot_power_pct, is_new, datetime.datetime.now().strftime("%H:%M:%S"))
        self.history.insert(0, rec)
        self.history = self.history[:50]
        self.last_record = rec
        if is_new:
            self.best_score = rec.score
            self.celebration_prev_best = prev
            self.celebration_record = rec
            self.celebration_timer = 3.8
            self.spawn_confetti(95)
        return rec

    def reload_bird(self) -> None:
        self.finalize_round()
        self.bird.x, self.bird.y, self.bird.vx, self.bird.vy = self.slingshot_x, self.slingshot_y, 0.0, 0.0
        self.bird.angle, self.bird.angular_velocity, self.bird.active = 0.0, 0.0, False
        self.bird.overcharged, self.bird.mass_scale, self.bird.rest_timer = False, 1.0, 0.0
        self.bird.trail.clear()

    def start_cleanup(self) -> None:
        self.finalize_round()
        any_restored = False
        for i, ic in enumerate(self.icons):
            if not ic.pinned or ic.restoring:
                ic.restoring, ic.pinned, ic.vx, ic.vy, ic.angular_velocity = True, True, 0.0, 0.0, 0.0
                ic.restore_start_x, ic.restore_start_y = ic.x, ic.y
                ic.restore_start_angle = (ic.angle + math.pi) % math.tau - math.pi
                ic.restore_elapsed, ic.restore_delay, ic.restore_duration = 0.0, min(0.18, (i % 10) * 0.018), 0.62
                any_restored = True
        self.reload_bird()
        if any_restored:
            self.spawn_burst(self.width * 0.5, self.floor_y - 40.0, 16, ("#38bdf8", "#a5f3fc", "#fde68a"), 0.8)

    def _bird_vs_icon(self, ic: DesktopIconBody) -> None:
        if ic.restoring:
            return
        hcx, hcy = ic.hitbox_center()
        dx, dy = self.bird.x - hcx, self.bird.y - hcy
        ca, sa = math.cos(-ic.angle), math.sin(-ic.angle)
        lx, ly = dx * ca - dy * sa, dx * sa + dy * ca
        cx, cy = clamp(lx, -ic.half_w, ic.half_w), clamp(ly, -ic.half_h, ic.half_h)
        diff_x, diff_y = lx - cx, ly - cy
        d2, r = diff_x * diff_x + diff_y * diff_y, self.bird.radius
        if d2 >= r * r:
            return
        d = math.sqrt(d2)
        if d > 1e-6:
            nlx, nly, ov = diff_x / d, diff_y / d, r - d
        else:
            px, py = ic.half_w - abs(lx), ic.half_h - abs(ly)
            nlx, nly, ov = (1.0 if lx >= 0 else -1.0, 0.0, px + r) if px < py else (0.0, 1.0 if ly >= 0 else -1.0, py + r)
        cw, sw = math.cos(ic.angle), math.sin(ic.angle)
        nx, ny = nlx * cw - nly * sw, nlx * sw + nly * cw
        whx, why = hcx + cx * cw - cy * sw, hcy + cx * sw + cy * cw
        prec = math.hypot(cx / max(1.0, ic.half_w), cy / max(1.0, ic.half_h)) <= 0.45

        if ic.pinned:
            spd = math.hypot(self.bird.vx, self.bird.vy)
            ps = 0.72 + 0.35 * (self.bird.mass_scale - 1.0)
            ic.pinned = False
            ic.vx = self.bird.vx * ps - nx * max(150.0, spd * 0.36) * 0.55
            ic.vy = self.bird.vy * ps - ny * max(110.0, spd * 0.24) * 0.45 - 80.0
            ic.angular_velocity = clamp(((cx / ic.half_w) * ic.vy - (cy / ic.half_h) * ic.vx) * 0.012 + self._rng.uniform(-2.8, 2.8), -11.0, 11.0)
            self.bird.x += nx * ov * 0.45
            self.bird.y += ny * ov * 0.45
            ic.x -= nx * ov * 0.55
            ic.y -= ny * ov * 0.55
            ret = 0.80 if self.bird.overcharged else 0.62
            self.bird.vx *= ret
            self.bird.vy *= ret
            self.screen_shake = max(self.screen_shake, min(14.0, 3.5 + spd * 0.005 * self.bird.mass_scale))
            self._award(True, prec, whx, why)
            self.spawn_burst(whx, why, 16 if self.bird.overcharged else 10, ("#ffbe0b", "#fb8500", "#ef4444") if self.bird.overcharged else ("#fde68a", "#fca5a5", "#ffffff"), 1.2 if self.bird.overcharged else 1.0)
            return

        inv_b, inv_i = 1.0 / self.bird.mass_scale, 1.0 / 0.95
        self.bird.x += nx * ov * (inv_b / (inv_b + inv_i))
        self.bird.y += ny * ov * (inv_b / (inv_b + inv_i))
        ic.x -= nx * ov * (inv_i / (inv_b + inv_i))
        ic.y -= ny * ov * (inv_i / (inv_b + inv_i))
        vn = (self.bird.vx - ic.vx) * nx + (self.bird.vy - ic.vy) * ny
        if vn < 0.0:
            j = -(1.0 + 0.42) * vn / (inv_b + inv_i)
            self.bird.vx += j * nx * inv_b
            self.bird.vy += j * ny * inv_b
            ic.vx -= j * nx * inv_i
            ic.vy -= j * ny * inv_i

    def _icon_vs_icon(self, a: DesktopIconBody, b: DesktopIconBody) -> None:
        if a.restoring or b.restoring or (a.pinned and b.pinned):
            return
        hit, nx, ny, ov = sat_obb_collision(a, b)
        if not hit:
            return
        if a.pinned != b.pinned:
            dyn, pin = (b, a) if a.pinned else (a, b)
            if math.hypot(dyn.vx, dyn.vy) > 130.0:
                sign = -1.0 if a.pinned else 1.0
                phx, phy = pin.hitbox_center()
                pin.pinned = False
                pin.vx = dyn.vx * 0.62 + sign * nx * 65.0
                pin.vy = dyn.vy * 0.58 + sign * ny * 55.0 - 40.0
                pin.angular_velocity = clamp(-dyn.angular_velocity * 0.7 + self._rng.uniform(-2.8, 2.8), -10.0, 10.0)
                dyn.vx *= 0.68
                dyn.vy *= 0.68
                self._award(False, False, phx, phy)
                self.spawn_burst(phx, phy, 5, ("#fde68a", "#ffffff"), 0.6)
            else:
                sign = 1.0 if a.pinned else -1.0
                dyn.x += sign * nx * ov
                dyn.y += sign * ny * ov
                return
        a.x -= nx * ov * 0.5
        a.y -= ny * ov * 0.5
        b.x += nx * ov * 0.5
        b.y += ny * ov * 0.5
        rvx, rvy = b.vx - a.vx, b.vy - a.vy
        vn = rvx * nx + rvy * ny
        if vn < 0.0:
            j = -(1.0 + 0.24) * vn * 0.5
            a.vx -= j * nx
            a.vy -= j * ny
            b.vx += j * nx
            b.vy += j * ny
            tx, ty = -ny, nx
            vt = (rvx * tx + rvy * ty) * 0.18
            a.vx += vt * tx
            a.vy += vt * ty
            b.vx -= vt * tx
            b.vy -= vt * ty

    def step(self, dt: float) -> None:
        dt = clamp(dt, 0.0, 0.05)
        self.screen_shake = max(0.0, self.screen_shake - dt * 28.0)
        if self.celebration_timer > 0.0:
            self.celebration_timer = max(0.0, self.celebration_timer - dt)
        if self._shot_active:
            self._shot_elapsed += dt

        alive_p: List[Particle] = []
        for p in self.particles:
            p.life += dt
            if p.life < p.max_life:
                p.vy += p.gravity * dt
                if p.shape == "confetti":
                    p.vx *= 0.992
                    p.rotation += p.spin * dt
                p.x += p.vx * dt
                p.y += p.vy * dt
                p.alpha = max(0.0, 1.0 - (p.life / p.max_life) ** 1.35)
                alive_p.append(p)
        self.particles = alive_p

        alive_pop: List[ScorePopup] = []
        for pop in self.popups:
            pop.life += dt
            if pop.life < pop.max_life:
                pop.y -= 48.0 * dt
                alive_pop.append(pop)
        self.popups = alive_pop

        for ic in self.icons:
            if not ic.restoring:
                continue
            ic.restore_elapsed += dt
            tr = ic.restore_elapsed - ic.restore_delay
            if tr <= 0.0:
                continue
            prog = tr / ic.restore_duration
            if prog >= 1.0:
                ic.x, ic.y, ic.angle, ic.vx, ic.vy, ic.angular_velocity, ic.pinned, ic.restoring = ic.orig_x, ic.orig_y, 0.0, 0.0, 0.0, 0.0, True, False
            else:
                e = ease_out_back(prog)
                ic.x = ic.restore_start_x + (ic.orig_x - ic.restore_start_x) * e
                ic.y = ic.restore_start_y + (ic.orig_y - ic.restore_start_y) * e
                ic.angle = ic.restore_start_angle * (1.0 - e)

        sdt, g = dt / 4.0, self.config.gravity
        for _ in range(4):
            if self.bird.active:
                self.bird.vy += g * sdt
                self.bird.x += self.bird.vx * sdt
                self.bird.y += self.bird.vy * sdt
                self.bird.angle += self.bird.angular_velocity * sdt
                r = self.bird.radius
                if self.bird.y + r > self.floor_y:
                    self.bird.y = self.floor_y - r
                    if self.bird.vy > 80.0:
                        self.bird.vy, self.bird.vx, self.bird.angular_velocity = -self.bird.vy * 0.48, self.bird.vx * 0.84, self.bird.vx / r * 0.65
                    else:
                        self.bird.vy, self.bird.vx, self.bird.angular_velocity = 0.0, self.bird.vx * 0.90, self.bird.angular_velocity * 0.85
                if self.bird.x - r < 0.0:
                    self.bird.x, self.bird.vx = r, abs(self.bird.vx) * 0.55
                elif self.bird.x + r > self.width:
                    self.bird.x, self.bird.vx = self.width - r, -abs(self.bird.vx) * 0.55
                if self.bird.y - r < 0.0:
                    self.bird.y, self.bird.vy = r, abs(self.bird.vy) * 0.45

            for ic in self.icons:
                if ic.pinned or ic.restoring:
                    continue
                ic.vy += g * sdt
                ic.x += ic.vx * sdt
                ic.y += ic.vy * sdt
                ic.angle += ic.angular_velocity * sdt
                ic.vx *= 0.998
                ic.angular_velocity *= 0.995

            if self.bird.active:
                for ic in self.icons:
                    self._bird_vs_icon(ic)
            for i in range(len(self.icons)):
                for j in range(i + 1, len(self.icons)):
                    self._icon_vs_icon(self.icons[i], self.icons[j])
            for ic in self.icons:
                if ic.pinned or ic.restoring:
                    continue
                cs = ic.hitbox_corners()
                xs, ys = [p[0] for p in cs], [p[1] for p in cs]
                if max(ys) > self.floor_y:
                    ic.y -= max(ys) - self.floor_y
                    if ic.vy > 90.0:
                        ic.vy = -ic.vy * 0.28
                        ic.angular_velocity += ic.vx * 0.008
                    else:
                        ic.vy = 0.0
                    ic.vx *= 0.78
                    ic.angular_velocity *= 0.72
                    if abs(ic.vx) < 8.0:
                        ic.vx = 0.0
                    if abs(ic.angular_velocity) < 0.12:
                        ic.angular_velocity = 0.0
                if min(xs) < 0.0:
                    ic.x -= min(xs)
                    ic.vx = abs(ic.vx) * 0.42
                elif max(xs) > self.width:
                    ic.x -= max(xs) - self.width
                    ic.vx = -abs(ic.vx) * 0.42
                if min(ys) < 0.0:
                    ic.y -= min(ys)
                    ic.vy = abs(ic.vy) * 0.35

        if self.bird.active:
            spd = math.hypot(self.bird.vx, self.bird.vy)
            if spd > 65.0 and (not self.bird.trail or math.hypot(self.bird.x - self.bird.trail[-1][0], self.bird.y - self.bird.trail[-1][1]) > 10.0):
                self.bird.trail.append((self.bird.x, self.bird.y, self.bird.overcharged))
                if len(self.bird.trail) > 48:
                    self.bird.trail.pop(0)
            self.bird.rest_timer = self.bird.rest_timer + dt if (spd < 42.0 and self.bird.y + self.bird.radius >= self.floor_y - 3.0) else 0.0
            if self.bird.rest_timer > 1.15 and (self._shot_elapsed - self._last_hit_time) >= 0.9:
                self.reload_bird()


# ============================================================
# 2. Windows 真实桌面图标读取 & 安全隐藏/恢复
# ============================================================

@dataclass
class DesktopIconInfo:
    label: str
    x: float
    y: float
    width: float
    height: float
    file_path: str = ""
    kind: str = "file"


def is_windows() -> bool:
    return sys.platform == "win32"


def get_work_area() -> Tuple[int, int, int, int]:
    if not is_windows():
        return (0, 0, 1280, 720)
    try:
        from ctypes import wintypes
        rect = wintypes.RECT()
        if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
            return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
    except Exception:
        pass
    return (0, 0, 1920, 1032)


def find_desktop_listview() -> int:
    if not is_windows():
        return 0
    try:
        from ctypes import wintypes
        u = ctypes.windll.user32
        prog = u.FindWindowW("Progman", None)
        view = u.FindWindowExW(prog, 0, "SHELLDLL_DefView", None) if prog else 0
        if not view:
            found: List[int] = []
            CB = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            def _cb(hwnd: int, _lp: int) -> bool:
                v = u.FindWindowExW(hwnd, 0, "SHELLDLL_DefView", None)
                if v:
                    found.append(int(v))
                    return False
                return True
            u.EnumWindows(CB(_cb), 0)
            if found:
                view = found[0]
        if view:
            return int(u.FindWindowExW(view, 0, "SysListView32", "FolderView") or u.FindWindowExW(view, 0, "SysListView32", None))
    except Exception:
        return 0
    return 0


def set_desktop_icons_visible(hwnd: int, visible: bool) -> bool:
    if not is_windows() or not hwnd:
        return False
    try:
        ctypes.windll.user32.ShowWindow(hwnd, 5 if visible else 0)
        return True
    except Exception:
        return False


def _classify(label: str, path: str) -> str:
    lo = label.lower()
    if any(k in lo for k in ("此电脑", "this pc", "我的电脑", "computer")):
        return "pc"
    if any(k in lo for k in ("回收站", "recycle bin", "trash")):
        return "recycle"
    if path:
        p = Path(path)
        return "folder" if p.is_dir() else ("app" if p.suffix.lower() in (".lnk", ".exe", ".url") else "file")
    return "file" if ("." in label and not label.startswith(".")) else "folder"


def _desktop_dirs() -> List[Path]:
    dirs = [Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Desktop", Path(os.environ.get("PUBLIC", r"C:\Users\Public")) / "Desktop"]
    return [d for d in dirs if d.exists() and d.is_dir()]


def read_real_desktop_icons(hwnd: int, dpr: float, ox: int, oy: int) -> List[DesktopIconInfo]:
    if not is_windows() or not hwnd:
        return []
    from ctypes import wintypes
    class LVITEMW(ctypes.Structure):
        _fields_ = [("mask", wintypes.UINT), ("iItem", ctypes.c_int), ("iSubItem", ctypes.c_int), ("state", wintypes.UINT),
                    ("stateMask", wintypes.UINT), ("pszText", ctypes.c_void_p), ("cchTextMax", ctypes.c_int), ("iImage", ctypes.c_int),
                    ("lParam", ctypes.c_size_t), ("iIndent", ctypes.c_int), ("iGroupId", ctypes.c_int), ("cColumns", wintypes.UINT),
                    ("puColumns", ctypes.c_void_p), ("piColFmt", ctypes.c_void_p), ("iGroup", ctypes.c_int)]
    u, k = ctypes.windll.user32, ctypes.windll.kernel32
    k.OpenProcess.restype = wintypes.HANDLE
    k.VirtualAllocEx.restype = ctypes.c_void_p
    k.VirtualAllocEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_size_t, wintypes.DWORD, wintypes.DWORD]
    k.VirtualFreeEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_size_t, wintypes.DWORD]
    k.WriteProcessMemory.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
    k.ReadProcessMemory.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]

    count = int(u.SendMessageW(hwnd, 0x1004, 0, 0))
    if count <= 0:
        return []
    pid = wintypes.DWORD(0)
    u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    h = k.OpenProcess(0x0038, False, pid.value)
    if not h:
        return []
    txt_bytes, rect_bytes, item_bytes = 260 * ctypes.sizeof(ctypes.c_wchar), ctypes.sizeof(wintypes.RECT), ctypes.sizeof(LVITEMW)
    mem = k.VirtualAllocEx(h, None, item_bytes + txt_bytes + rect_bytes, 0x3000, 0x04)
    if not mem:
        k.CloseHandle(h)
        return []
    r_txt, r_rect = mem + item_bytes, mem + item_bytes + txt_bytes
    idx_map: Dict[str, Path] = {}
    for d in _desktop_dirs():
        try:
            for e in d.iterdir():
                if e.name.lower() != "desktop.ini":
                    idx_map.setdefault(e.name.lower(), e)
                    idx_map.setdefault(e.stem.lower(), e)
        except OSError:
            pass
    res: List[DesktopIconInfo] = []
    try:
        wr, rd = ctypes.c_size_t(0), ctypes.c_size_t(0)
        sdpr = max(0.5, float(dpr))
        for i in range(count):
            lr = wintypes.RECT(left=1, top=0, right=0, bottom=0)
            k.WriteProcessMemory(h, r_rect, ctypes.byref(lr), rect_bytes, ctypes.byref(wr))
            if not u.SendMessageW(hwnd, 0x100E, i, r_rect):
                continue
            k.ReadProcessMemory(h, r_rect, ctypes.byref(lr), rect_bytes, ctypes.byref(rd))
            tl, br = wintypes.POINT(lr.left, lr.top), wintypes.POINT(lr.right, lr.bottom)
            u.ClientToScreen(hwnd, ctypes.byref(tl))
            u.ClientToScreen(hwnd, ctypes.byref(br))
            item = LVITEMW(mask=1, iItem=i, iSubItem=0, pszText=r_txt, cchTextMax=260)
            k.WriteProcessMemory(h, mem, ctypes.byref(item), item_bytes, ctypes.byref(wr))
            u.SendMessageW(hwnd, 0x1073, i, mem)
            buf = ctypes.create_unicode_buffer(260)
            k.ReadProcessMemory(h, r_txt, buf, txt_bytes, ctypes.byref(rd))
            lbl = buf.value.strip()
            if not lbl:
                continue
            x1, y1, x2, y2 = (tl.x - ox) / sdpr, (tl.y - oy) / sdpr, (br.x - ox) / sdpr, (br.y - oy) / sdpr
            fp = str(idx_map[lbl.lower()]) if lbl.lower() in idx_map else ""
            res.append(DesktopIconInfo(lbl, (x1 + x2) * 0.5, (y1 + y2) * 0.5 + 8.0, max(54.0, abs(x2 - x1) + 12.0), max(68.0, abs(y2 - y1) + 22.0), fp, _classify(lbl, fp)))
    except Exception:
        return []
    finally:
        k.VirtualFreeEx(h, mem, 0, 0x8000)
        k.CloseHandle(h)
    return res


def fallback_icons(w: int, h: int) -> List[DesktopIconInfo]:
    items = [("此电脑", "", "pc"), ("回收站", "", "recycle"), ("工作资料", "", "folder"), ("项目代码", "", "folder"),
             ("年度总结.docx", "", "file"), ("财务报表.xlsx", "", "file"), ("产品原型.pptx", "", "file"),
             ("设计素材", "", "folder"), ("备份.zip", "", "file"), ("Chrome", "", "app"), ("VS Code", "", "app"), ("微信", "", "app")]
    rows = max(3, int((h - 100) // 104))
    return [DesktopIconInfo(lbl, 58 + (i // rows) * 96, 62 + (i % rows) * 104, 74, 82, fp, kd) for i, (lbl, fp, kd) in enumerate(items)]


# ============================================================
# 3. PyQt6 透明桌面覆盖层
# ============================================================

class DesktopBirdOverlay(QWidget):
    def __init__(self, demo: bool = False) -> None:
        super().__init__()
        self.demo = demo or (not is_windows())
        self._hwnd, self._hidden, self._right, self._show_box = 0, False, True, False
        scr = QGuiApplication.primaryScreen()
        geo, dpr = scr.geometry(), scr.devicePixelRatio() or 1.0
        self._w, self._h = float(geo.width()), float(geo.height())
        floor_y = max(self._h - 120.0, min(self._h - 4.0, (get_work_area()[3] - geo.top()) / max(0.5, dpr))) if (is_windows() and not self.demo) else self._h - 48.0
        self.world = PhysicsWorld(self._w, self._h, floor_y, self._w - 220.0, floor_y - 128.0)
        self.world.set_history(*load_scores(SCORE_FILE))
        self._saved_n = len(self.world.history)
        self._drag, self._drag_t0, self._dx, self._dy, self._lp = False, 0.0, self._w - 220.0, floor_y - 128.0, None
        self._last_t = time.monotonic()
        self._prov, self._pix = QFileIconProvider(), {}

        infos: List[DesktopIconInfo] = []
        if is_windows() and not self.demo:
            self._hwnd = find_desktop_listview()
            infos = read_real_desktop_icons(self._hwnd, dpr, geo.left(), geo.top())
            if self._hwnd:
                self._hidden = set_desktop_icons_visible(self._hwnd, False)
                atexit.register(self.restore_desktop)
        for info in (infos or fallback_icons(int(self._w), int(floor_y))):
            ic = DesktopIconBody(info.x, info.y, info.width, info.height, info.label, info.file_path, info.kind, 44.0, 44.0, -info.height * 0.5 + 26.0)
            self.world.add_icon(ic)
            if info.file_path:
                pm = self._prov.icon(QFileInfo(info.file_path)).pixmap(48, 48)
                if not pm.isNull():
                    self._pix[id(ic)] = pm

        self.setWindowTitle("桌面愤怒小鸟")
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setGeometry(geo)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self._build_ui()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(16)

    def _build_ui(self) -> None:
        bar = QFrame(self)
        bar.setObjectName("tb")
        bar.setStyleSheet("""
            QFrame#tb{background:rgba(15,23,42,220);border:1px solid rgba(255,255,255,48);border-radius:14px;}
            QPushButton{color:#f8fafc;background:rgba(255,255,255,22);border:1px solid rgba(255,255,255,34);border-radius:9px;padding:5px 10px;font-size:12px;font-weight:600;}
            QPushButton:hover{background:rgba(255,255,255,45);}
            QPushButton#cb{background:rgba(14,165,233,215);}
            QPushButton#eb{background:rgba(239,68,68,195);}
            QLabel{color:#e2e8f0;font-size:12px;padding:0 5px;}
        """)
        hl = QHBoxLayout(bar)
        hl.setContentsMargins(10, 7, 10, 7)
        hl.setSpacing(6)
        self._lbl_score = QLabel("得分 0")
        self._lbl_best = QLabel(f"🏆 {self.world.best_score}")
        self._lbl_best.setStyleSheet("color:#fde047;font-weight:700;")
        self._lbl_cnt = QLabel("0/0")
        hl.addWidget(self._lbl_score); hl.addWidget(self._lbl_best); hl.addWidget(self._lbl_cnt)
        for text, fn, oid in [("📋 记录", self._toggle_hist, ""), ("🎯 判定框", self._toggle_box, ""), ("🧹 打扫战场", self._cleanup, "cb"),
                              ("🐦 装填", self._reload, ""), ("⇄ 换边", self._swap, ""), ("✕ 退出", self.close, "eb")]:
            b = QPushButton(text)
            if oid: b.setObjectName(oid)
            b.clicked.connect(fn)
            hl.addWidget(b)
            if text.startswith("🎯"): self._btn_box = b
        bar.adjustSize()
        bar.move(max(12, int(self._w - bar.width() - 18)), 16)
        self._bar = bar

        hp = QFrame(self)
        hp.setObjectName("hp")
        hp.setFixedSize(285, 310)
        hp.setStyleSheet("QFrame#hp{background:rgba(15,23,42,235);border:1px solid rgba(255,255,255,50);border-radius:14px;} QLabel{color:#f1f5f9;font-size:12px;} QPushButton{color:#fca5a5;background:rgba(239,68,68,45);border-radius:6px;padding:3px 8px;font-size:11px;}")
        vl = QVBoxLayout(hp)
        top = QHBoxLayout()
        t = QLabel("🏆 评分记录"); t.setStyleSheet("color:#fde047;font-weight:700;font-size:13px;")
        clr = QPushButton("清空"); clr.clicked.connect(self._clear_hist)
        top.addWidget(t); top.addStretch(); top.addWidget(clr)
        vl.addLayout(top)
        sc = QScrollArea(); sc.setWidgetResizable(True); sc.setStyleSheet("background:transparent;border:none;")
        inn = QWidget(); inn.setStyleSheet("background:transparent;")
        self._hl_box = QVBoxLayout(inn); self._hl_box.setContentsMargins(0, 0, 0, 0); self._hl_box.setSpacing(4)
        sc.setWidget(inn); vl.addWidget(sc)
        hp.move(max(12, int(self._w - hp.width() - 18)), 64); hp.hide()
        self._hp = hp

    def _refresh_hist(self) -> None:
        while self._hl_box.count():
            w = self._hl_box.takeAt(0).widget()
            if w: w.deleteLater()
        if not self.world.history:
            lb = QLabel("暂无记录，发射小鸟来创造第一笔分数！"); lb.setWordWrap(True); lb.setStyleSheet("color:#94a3b8;padding:12px 0;")
            self._hl_box.addWidget(lb)
        for r in self.world.history[:25]:
            f = QFrame()
            f.setStyleSheet("background:rgba(250,204,21,36);border:1px solid rgba(250,204,21,110);border-radius:7px;" if r.is_new_record else "background:rgba(255,255,255,14);border-radius:7px;")
            rl = QHBoxLayout(f); rl.setContentsMargins(8, 4, 8, 4)
            rl.addWidget(QLabel(f"#{r.id} {r.timestamp}")); rl.addStretch()
            rl.addWidget(QLabel(f"落{r.knocked} 连x{r.max_combo}"))
            sl = QLabel(f"{r.score}分" + (" 🏆" if r.is_new_record else ""))
            sl.setStyleSheet("color:#fde047;font-weight:700;" if r.is_new_record else "font-weight:700;")
            rl.addWidget(sl); self._hl_box.addWidget(f)
        self._hl_box.addStretch()

    def _toggle_hist(self) -> None:
        if self._hp.isVisible(): self._hp.hide()
        else: self._refresh_hist(); self._hp.show(); self._hp.raise_()

    def _toggle_box(self) -> None:
        self._show_box = not self._show_box
        self._btn_box.setText("🎯 判定框:开" if self._show_box else "🎯 判定框")

    def _clear_hist(self) -> None:
        self.world.clear_history(); save_scores(SCORE_FILE, 0, []); self._saved_n = 0; self._refresh_hist()

    def _cleanup(self) -> None:
        self._drag = False; self._lp = None; self.world.start_cleanup(); self._persist()

    def _reload(self) -> None:
        self._drag = False; self._lp = None; self.world.reload_bird(); self._persist()

    def _swap(self) -> None:
        self._right = not self._right
        nx = self._w - 220.0 if self._right else 220.0
        self.world.slingshot_x = nx
        if not self.world.bird.active:
            self.world.bird.x = nx
        self._dx = nx

    def _persist(self) -> None:
        if len(self.world.history) != self._saved_n:
            save_scores(SCORE_FILE, self.world.best_score, self.world.history)
            self._saved_n = len(self.world.history)
            if self._hp.isVisible(): self._refresh_hist()

    def restore_desktop(self) -> None:
        if self._hidden and self._hwnd:
            set_desktop_icons_visible(self._hwnd, True)
            self._hidden = False

    def closeEvent(self, e) -> None:
        self._timer.stop(); self.world.finalize_round()
        save_scores(SCORE_FILE, self.world.best_score, self.world.history)
        self.restore_desktop(); super().closeEvent(e)

    def _tick(self) -> None:
        now = time.monotonic()
        dt, self._last_t = now - self._last_t, now
        if self._drag:
            self._lp = self.world.preview_launch(self._dx, self._dy, now - self._drag_t0)
        self.world.step(dt); self._persist()
        self._lbl_score.setText(f"得分 {self.world.current_score}")
        self._lbl_best.setText(f"🏆 {self.world.best_score}")
        self._lbl_cnt.setText(f"{self.world.knocked_count}/{len(self.world.icons)}")
        self._bar.adjustSize(); self._bar.move(max(12, int(self._w - self._bar.width() - 18)), 16)
        self.update()

    def keyPressEvent(self, e) -> None:
        if e.key() == Qt.Key.Key_Escape: self.close()
        elif e.key() == Qt.Key.Key_Space: self._cleanup()
        elif e.key() == Qt.Key.Key_R: self._reload()
        elif e.key() == Qt.Key.Key_H: self._toggle_box()

    def mousePressEvent(self, e) -> None:
        if e.button() != Qt.MouseButton.LeftButton: return
        if self.world.celebration_timer > 0.0: self.world.celebration_timer = 0.0
        p = e.position()
        if not self.world.bird.active and math.hypot(p.x() - self.world.bird.x, p.y() - self.world.bird.y) <= 62.0:
            self._drag, self._drag_t0 = True, time.monotonic()
            self._dx, self._dy = self.world.clamp_pull_point(p.x(), p.y())
            self._lp = self.world.preview_launch(self._dx, self._dy, 0.0)

    def mouseMoveEvent(self, e) -> None:
        if self._drag:
            p = e.position()
            self._dx, self._dy = self.world.clamp_pull_point(p.x(), p.y())
            self._lp = self.world.preview_launch(self._dx, self._dy, time.monotonic() - self._drag_t0)

    def mouseReleaseEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton and self._drag:
            self.world.launch_bird(self._dx, self._dy, time.monotonic() - self._drag_t0)
            self._drag, self._lp = False, None

    def paintEvent(self, _e) -> None:
        pt = QPainter(self)
        pt.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if self.demo:
            bg = QLinearGradient(0, 0, self._w, self._h)
            bg.setColorAt(0.0, QColor(12, 24, 54, 245)); bg.setColorAt(1.0, QColor(15, 23, 42, 245))
            pt.fillRect(self.rect(), bg)
            pt.fillRect(QRectF(0, self.world.floor_y, self._w, self._h - self.world.floor_y), QColor(15, 23, 42, 220))
        if self.world.screen_shake > 0.2:
            a = self.world.screen_shake
            pt.translate(math.sin(time.monotonic() * 82.0) * a, math.cos(time.monotonic() * 97.0) * a * 0.7)
        pt.setPen(QPen(QColor(255, 255, 255, 55), 1.5))
        pt.drawLine(QPointF(0, self.world.floor_y), QPointF(self._w, self.world.floor_y))

        for ic in self.world.icons:
            pt.save(); pt.translate(ic.x, ic.y); pt.rotate(math.degrees(ic.angle))
            pm = self._pix.get(id(ic))
            if pm: pt.drawPixmap(QRectF(-24, ic.hit_offset_y - 24, 48, 48), pm, QRectF(pm.rect()))
            else:
                pt.translate(0, ic.hit_offset_y); pt.setPen(Qt.PenStyle.NoPen)
                pt.setBrush(QColor(245, 182, 44) if ic.kind == "folder" else QColor(56, 189, 248))
                pt.drawRoundedRect(QRectF(-20, -14, 40, 30), 5, 5)
                pt.translate(0, -ic.hit_offset_y)
            pt.setFont(QFont("Microsoft YaHei UI", 9))
            txt = QFontMetrics(pt.font()).elidedText(ic.label, Qt.TextElideMode.ElideRight, 84)
            tr = QRectF(-42, ic.hit_offset_y + ic.half_h + 2, 84, 22)
            pt.setPen(QColor(0, 0, 0, 210)); pt.drawText(tr.translated(1, 1), Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, txt)
            pt.setPen(QColor(255, 255, 255, 248)); pt.drawText(tr, Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, txt)
            pt.restore()
            if self._show_box:
                pt.setBrush(QColor(34, 197, 94, 42)); pt.setPen(QPen(QColor(74, 222, 128, 220), 1.4, Qt.PenStyle.DashLine))
                pt.drawPolygon(QPolygonF([QPointF(x, y) for x, y in ic.hitbox_corners()]))

        sx, sy = self.world.slingshot_x, self.world.slingshot_y
        bx, by = (self._dx, self._dy) if self._drag else (self.world.bird.x, self.world.bird.y)
        if self._drag and self._lp and self._lp.hold_ratio > 0.35:
            j = (self._lp.hold_ratio - 0.35) * 4.0
            bx += math.sin(time.monotonic() * 75.0) * j; by += math.cos(time.monotonic() * 90.0) * j
        bcol = lerp_color(QColor(92, 52, 26), QColor(239, 68, 68), self._lp.total_power) if (self._drag and self._lp) else QColor(78, 42, 22)
        pt.setPen(QPen(QColor(115, 68, 34), 14, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        pt.drawLine(QPointF(sx, self.world.floor_y - 4), QPointF(sx, sy + 44))
        pt.setPen(QPen(QColor(98, 56, 26), 11, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        pt.drawLine(QPointF(sx, sy + 44), QPointF(sx - 18, sy - 4))
        if not self.world.bird.active:
            pt.setPen(QPen(bcol, 5.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            pt.drawLine(QPointF(sx - 18, sy - 2), QPointF(bx, by))

        if self._drag and self._lp and self._lp.is_valid:
            pts = self.world.predict_trajectory(bx, by, self._lp.vx, self._lp.vy)
            for i, (tx, ty) in enumerate(pts):
                f = max(0.18, 1.0 - i / len(pts))
                pt.setBrush(QColor(255, 190, 11, int(235 * f)) if self._lp.is_overcharged else QColor(255, 255, 255, int(230 * f)))
                pt.setPen(Qt.PenStyle.NoPen); pt.drawEllipse(QPointF(tx, ty), 3.0 + f * 3.0, 3.0 + f * 3.0)
            pt.setBrush(QColor(15, 23, 42, 220)); pt.setPen(QPen(QColor(255, 190, 11), 1.4))
            pt.drawRoundedRect(QRectF(sx - 100, max(68, sy - 115), 200, 48), 10, 10)
            pt.setFont(QFont("Microsoft YaHei UI", 9, QFont.Weight.Bold)); pt.setPen(QColor(255, 214, 102))
            pt.drawText(QRectF(sx - 92, max(74, sy - 109), 184, 20), Qt.AlignmentFlag.AlignLeft, f"威力 {int(self._lp.total_power*100)}% · 拉距 {int(self._lp.pull_ratio*100)}% · {self._lp.hold_seconds:.1f}s")
            pt.setBrush(QColor(255, 255, 255, 40)); pt.setPen(Qt.PenStyle.NoPen)
            pt.drawRoundedRect(QRectF(sx - 92, max(98, sy - 85), 184, 6), 3, 3)
            pt.setBrush(lerp_color(QColor(56, 189, 248), QColor(239, 68, 68), self._lp.total_power))
            pt.drawRoundedRect(QRectF(sx - 92, max(98, sy - 85), 184 * self._lp.total_power, 6), 3, 3)

        for i, (tx, ty, over) in enumerate(self.world.bird.trail):
            f = (i + 1) / len(self.world.bird.trail)
            pt.setBrush(QColor(255, 130, 40, int(190 * f)) if over else QColor(255, 255, 255, int(140 * f)))
            pt.setPen(Qt.PenStyle.NoPen); pt.drawEllipse(QPointF(tx, ty), 3.0 + f * 4.0, 3.0 + f * 4.0)

        r = self.world.bird.radius
        if self._drag and self._lp and self._lp.hold_ratio > 0.04:
            pt.setPen(QPen(lerp_color(QColor(56, 189, 248), QColor(239, 68, 68), self._lp.hold_ratio), 4.0))
            pt.setBrush(Qt.BrushStyle.NoBrush)
            pt.drawArc(QRectF(bx - r - 9, by - r - 9, (r + 9) * 2, (r + 9) * 2), 90 * 16, int(-360 * self._lp.hold_ratio * 16))
        pt.save(); pt.translate(bx, by)
        pt.rotate(math.degrees(self.world.bird.angle if self.world.bird.active else (math.atan2(self._lp.vy, self._lp.vx) if (self._drag and self._lp and self._lp.is_valid) else 0.0)))
        bg = QRadialGradient(-r * 0.25, -r * 0.25, r * 1.3); bg.setColorAt(0, QColor(255, 92, 82)); bg.setColorAt(1, QColor(185, 28, 28))
        pt.setBrush(bg); pt.setPen(QPen(QColor(127, 29, 29), 1.8)); pt.drawEllipse(QPointF(0, 0), r, r)
        pt.setBrush(QColor(254, 243, 199)); pt.setPen(Qt.PenStyle.NoPen); pt.drawEllipse(QPointF(2, r * 0.42), r * 0.58, r * 0.36)
        pt.setBrush(QColor(255, 255, 255)); pt.setPen(QPen(QColor(15, 23, 42), 1.2))
        pt.drawEllipse(QPointF(5, -4), 6.0, 6.0); pt.drawEllipse(QPointF(13, -4), 5.2, 5.2)
        pt.setBrush(QColor(15, 23, 42)); pt.drawEllipse(QPointF(7, -4), 2.2, 2.2); pt.drawEllipse(QPointF(14, -4), 2.0, 2.0)
        pt.setPen(QPen(QColor(15, 23, 42), 3.4)); pt.drawLine(QPointF(-2, -12), QPointF(10, -7)); pt.drawLine(QPointF(19, -11), QPointF(10, -7))
        bk = QPainterPath(); bk.moveTo(10, 2); bk.lineTo(24, 6); bk.lineTo(10, 11); bk.closeSubpath()
        pt.setBrush(QColor(250, 204, 21)); pt.setPen(QPen(QColor(180, 83, 9), 1.0)); pt.drawPath(bk)
        pt.restore()
        if self._show_box:
            pt.setBrush(QColor(248, 113, 113, 35)); pt.setPen(QPen(QColor(248, 113, 113, 220), 1.4, Qt.PenStyle.DashLine))
            pt.drawEllipse(QPointF(bx, by), r, r)

        if not self.world.bird.active:
            pt.setPen(QPen(bcol, 5.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            pt.drawLine(QPointF(sx + 18, sy - 2), QPointF(bx, by))
        pt.setPen(QPen(QColor(138, 84, 42), 11, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        pt.drawLine(QPointF(sx, sy + 44), QPointF(sx + 18, sy - 4))

        for p in self.world.particles:
            c = QColor(p.color); c.setAlphaF(clamp(p.alpha, 0.0, 1.0)); pt.setBrush(c); pt.setPen(Qt.PenStyle.NoPen)
            if p.shape == "confetti":
                pt.save(); pt.translate(p.x, p.y); pt.rotate(math.degrees(p.rotation))
                pt.drawRect(QRectF(-p.size * 0.65, -p.size * 0.32, p.size * 1.3, p.size * 0.64)); pt.restore()
            else:
                pt.drawEllipse(QPointF(p.x, p.y), p.size, p.size)
        for pop in self.world.popups:
            fa = max(0.0, 1.0 - (pop.life / pop.max_life) ** 1.6)
            pt.setFont(QFont("Microsoft YaHei UI", int(12 * pop.scale), QFont.Weight.Bold))
            col = QColor(pop.color); col.setAlphaF(fa)
            rr = QRectF(pop.x - 90, pop.y - 14, 180, 28)
            pt.setPen(QColor(0, 0, 0, int(200 * fa))); pt.drawText(rr.translated(1.5, 1.5), Qt.AlignmentFlag.AlignCenter, pop.text)
            pt.setPen(col); pt.drawText(rr, Qt.AlignmentFlag.AlignCenter, pop.text)

        if self.world.celebration_timer > 0.0 and self.world.celebration_record is not None:
            rec = self.world.celebration_record
            pt.save(); pt.setOpacity(min(1.0, self.world.celebration_timer / 0.65))
            cw, ch = 360.0, 174.0
            cx, cy = (self._w - cw) * 0.5, max(90.0, (self.world.floor_y - ch) * 0.34)
            pt.setBrush(QColor(22, 24, 62, 242)); pt.setPen(QPen(QColor(250, 204, 21, 235), 2.5))
            pt.drawRoundedRect(QRectF(cx, cy, cw, ch), 20, 20)
            pt.setFont(QFont("Microsoft YaHei UI", 16, QFont.Weight.Bold)); pt.setPen(QColor(253, 224, 71))
            pt.drawText(QRectF(cx, cy + 16, cw, 32), Qt.AlignmentFlag.AlignCenter, "🏆 刷新历史最高分！")
            pt.setFont(QFont("Microsoft YaHei UI", 30, QFont.Weight.Black)); pt.setPen(QColor(255, 255, 255))
            pt.drawText(QRectF(cx, cy + 52, cw, 46), Qt.AlignmentFlag.AlignCenter, f"{rec.score} 分")
            pt.setFont(QFont("Microsoft YaHei UI", 10)); pt.setPen(QColor(226, 232, 240))
            pt.drawText(QRectF(cx, cy + 108, cw, 22), Qt.AlignmentFlag.AlignCenter, f"旧纪录 {self.world.celebration_prev_best} → +{rec.score - self.world.celebration_prev_best} · 击落 {rec.knocked} · 连击 x{rec.max_combo}")
            pt.setFont(QFont("Microsoft YaHei UI", 9)); pt.setPen(QColor(148, 163, 184))
            pt.drawText(QRectF(cx, cy + 140, cw, 20), Qt.AlignmentFlag.AlignCenter, "点击任意处继续玩")
            pt.restore()
        pt.end()


def main() -> int:
    ap = argparse.ArgumentParser(description="桌面愤怒小鸟 - Windows 单文件桌面版")
    ap.add_argument("--demo", action="store_true", help="演示模式（不隐藏真实桌面图标）")
    ap.add_argument("--restore", action="store_true", help="紧急恢复显示真实桌面图标")
    args = ap.parse_args()
    if args.restore:
        ok = set_desktop_icons_visible(find_desktop_listview(), True)
        print("已恢复桌面图标显示。" if ok else "未找到桌面图标句柄（或当前非 Windows 系统）。")
        return 0
    app = QApplication(sys.argv)
    win = DesktopBirdOverlay(demo=args.demo)
    signal.signal(signal.SIGINT, lambda *_: (win.restore_desktop(), app.quit()))
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
