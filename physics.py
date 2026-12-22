"""Pure-Python 2D physics & scoring engine for Desktop Angry Birds.

Zero OS or GUI imports so it can be unit-tested on any platform.
Features:
- Dual-factor launch power: slingshot pull distance + mouse hold duration.
- Tight, visual-matched hitboxes (circle-vs-OBB for bird-vs-icon,
  exact SAT OBB-vs-OBB for icon-vs-icon).
- Complete per-shot scoring system with direct/precision/combo/overcharge/clear
  bonuses, floating score popups, round history, and high-score celebrations.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import datetime
import json
import math
from pathlib import Path
import random
from typing import Sequence


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def ease_out_back(t: float) -> float:
    """Smooth overshoot easing for magnetic icon restoration."""
    c1 = 1.70158
    c3 = c1 + 1.0
    x = _clamp(t, 0.0, 1.0)
    return 1.0 + c3 * ((x - 1.0) ** 3) + c1 * ((x - 1.0) ** 2)


@dataclass(frozen=True)
class SlingshotConfig:
    """Tunable parameters for dual-factor (pull distance + hold time) launch."""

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
    """Computed launch velocity and charge telemetry for a slingshot pull."""

    pull_dx: float
    pull_dy: float
    pull_distance: float
    pull_ratio: float
    hold_seconds: float
    hold_ratio: float
    hold_multiplier: float
    speed: float
    vx: float
    vy: float
    total_power: float
    is_valid: bool
    is_overcharged: bool
    mass_scale: float


def compute_launch_parameters(
    pull_dx: float,
    pull_dy: float,
    hold_seconds: float,
    config: SlingshotConfig | None = None,
) -> LaunchParams:
    """Compute launch velocity from (anchor - bird) pull vector and hold duration."""
    cfg = config or SlingshotConfig()
    raw_dist = math.hypot(pull_dx, pull_dy)
    clamped_dist = min(raw_dist, cfg.max_pull)
    pull_ratio = _clamp(clamped_dist / cfg.max_pull, 0.0, 1.0) if cfg.max_pull > 0 else 0.0
    clamped_hold = max(0.0, hold_seconds)
    hold_ratio = _clamp(clamped_hold / cfg.max_hold_seconds, 0.0, 1.0) if cfg.max_hold_seconds > 0 else 0.0

    hold_curve = 1.0 - (1.0 - hold_ratio) ** 2
    hold_mult = cfg.min_hold_multiplier + (cfg.max_hold_multiplier - cfg.min_hold_multiplier) * hold_curve

    is_valid = raw_dist >= cfg.min_pull
    if not is_valid or raw_dist <= 1e-6:
        return LaunchParams(
            pull_dx=0.0,
            pull_dy=0.0,
            pull_distance=clamped_dist,
            pull_ratio=pull_ratio,
            hold_seconds=clamped_hold,
            hold_ratio=hold_ratio,
            hold_multiplier=hold_mult,
            speed=0.0,
            vx=0.0,
            vy=0.0,
            total_power=0.0,
            is_valid=False,
            is_overcharged=False,
            mass_scale=1.0,
        )

    dir_x = pull_dx / raw_dist
    dir_y = pull_dy / raw_dist
    clamped_dx = dir_x * clamped_dist
    clamped_dy = dir_y * clamped_dist

    base_speed = cfg.min_speed + cfg.pull_speed_range * pull_ratio
    speed = base_speed * hold_mult
    max_possible_speed = (cfg.min_speed + cfg.pull_speed_range) * cfg.max_hold_multiplier
    total_power = _clamp(speed / max_possible_speed, 0.0, 1.0) if max_possible_speed > 0 else 0.0

    is_overcharged = hold_ratio >= cfg.overcharge_threshold and pull_ratio >= 0.45
    mass_scale = 1.0 + 0.75 * hold_ratio + (0.25 if is_overcharged else 0.0)

    return LaunchParams(
        pull_dx=clamped_dx,
        pull_dy=clamped_dy,
        pull_distance=clamped_dist,
        pull_ratio=pull_ratio,
        hold_seconds=clamped_hold,
        hold_ratio=hold_ratio,
        hold_multiplier=hold_mult,
        speed=speed,
        vx=dir_x * speed,
        vy=dir_y * speed,
        total_power=total_power,
        is_valid=True,
        is_overcharged=is_overcharged,
        mass_scale=mass_scale,
    )


@dataclass
class DesktopIconBody:
    """Rigid-body representation of a desktop icon with tight visual-matched hitbox.

    `width` and `height` represent the tight graphic+label collision box (no empty cell margin).
    """

    orig_x: float
    orig_y: float
    width: float
    height: float
    label: str
    file_path: str = ""
    kind: str = "file"  # "folder", "file", "pc", "recycle", "app"
    # Tight sub-box dimensions matching the drawn icon glyph (relative to body center).
    hit_w: float = 0.0
    hit_h: float = 0.0
    hit_offset_y: float = 0.0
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
            self.x = self.orig_x
            self.y = self.orig_y
        # Derive tight graphic hitbox matching rendered icon silhouette if not explicitly set.
        if self.hit_w <= 0.0:
            self.hit_w = max(32.0, min(self.width - 18.0, 48.0))
        if self.hit_h <= 0.0:
            self.hit_h = max(34.0, min(self.height - 24.0, 46.0))
        if self.hit_offset_y == 0.0:
            self.hit_offset_y = -self.height * 0.5 + self.hit_h * 0.5 + 4.0

    @property
    def half_w(self) -> float:
        return self.hit_w * 0.5

    @property
    def half_h(self) -> float:
        return self.hit_h * 0.5

    def hitbox_center(self) -> tuple[float, float]:
        """World-space center of the tight icon hitbox."""
        c = math.cos(self.angle)
        s = math.sin(self.angle)
        return (
            self.x - self.hit_offset_y * s,
            self.y + self.hit_offset_y * c,
        )

    def hitbox_corners(self) -> list[tuple[float, float]]:
        """Four world-space corners of the tight oriented bounding box (OBB)."""
        cx, cy = self.hitbox_center()
        c = math.cos(self.angle)
        s = math.sin(self.angle)
        ux, uy = c * self.half_w, s * self.half_w
        vx, vy = -s * self.half_h, c * self.half_h
        return [
            (cx - ux - vx, cy - uy - vy),
            (cx + ux - vx, cy + uy - vy),
            (cx + ux + vx, cy + uy + vy),
            (cx - ux + vx, cy - uy + vy),
        ]

    @property
    def is_knocked(self) -> bool:
        return not self.pinned

    def floor_clearance(self) -> tuple[float, float]:
        """Exact vertical distance from body center `y` to lowest/highest hitbox corner."""
        ys = [pt[1] - self.y for pt in self.hitbox_corners()]
        return max(ys), -min(ys)

    def wall_clearance(self) -> tuple[float, float]:
        """Exact horizontal extent from body center `x` to leftmost/rightmost hitbox corner."""
        xs = [pt[0] - self.x for pt in self.hitbox_corners()]
        return -min(xs), max(xs)


def _sat_obb_collision(
    a: DesktopIconBody,
    b: DesktopIconBody,
) -> tuple[bool, float, float, float]:
    """Exact Separating Axis Theorem check between two oriented tight hitboxes.

    Returns (colliding, nx, ny, overlap) with normal pointing from A toward B.
    """
    acx, acy = a.hitbox_center()
    bcx, bcy = b.hitbox_center()
    corners_a = a.hitbox_corners()
    corners_b = b.hitbox_corners()

    axes = [
        (math.cos(a.angle), math.sin(a.angle)),
        (-math.sin(a.angle), math.cos(a.angle)),
        (math.cos(b.angle), math.sin(b.angle)),
        (-math.sin(b.angle), math.cos(b.angle)),
    ]

    min_overlap = float("inf")
    best_nx, best_ny = 0.0, 0.0
    dx, dy = bcx - acx, bcy - acy

    for ax, ay in axes:
        proj_a = [pt[0] * ax + pt[1] * ay for pt in corners_a]
        proj_b = [pt[0] * ax + pt[1] * ay for pt in corners_b]
        min_a, max_a = min(proj_a), max(proj_a)
        min_b, max_b = min(proj_b), max(proj_b)
        overlap = min(max_a, max_b) - max(min_a, min_b)
        if overlap <= 0.0:
            return False, 0.0, 0.0, 0.0
        if overlap < min_overlap:
            min_overlap = overlap
            best_nx, best_ny = ax, ay

    if dx * best_nx + dy * best_ny < 0.0:
        best_nx, best_ny = -best_nx, -best_ny
    return True, best_nx, best_ny, min_overlap


@dataclass
class BirdBody:
    """Projectile angry bird state."""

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
    trail: list[tuple[float, float, bool]] = field(default_factory=list)


@dataclass
class Particle:
    """Short-lived impact feather, spark, dust, or confetti particle."""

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
    shape: str = "dot"  # "dot" or "confetti"
    rotation: float = 0.0
    spin: float = 0.0


@dataclass
class ScorePopup:
    """Floating canvas score text triggered at impact locations."""

    x: float
    y: float
    text: str
    color: str = "#fde047"
    life: float = 0.0
    max_life: float = 1.05
    scale: float = 1.0


@dataclass
class RoundRecord:
    """Completed play record stored in score history."""

    id: int
    score: int
    knocked: int
    max_combo: int
    power_pct: int
    precision_hits: int
    overcharged: bool
    is_new_record: bool
    timestamp: str

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "score": self.score,
            "knocked": self.knocked,
            "max_combo": self.max_combo,
            "power_pct": self.power_pct,
            "precision_hits": self.precision_hits,
            "overcharged": self.overcharged,
            "is_new_record": self.is_new_record,
            "timestamp": self.timestamp,
        }

    @classmethod
    def from_dict(cls, data: dict) -> RoundRecord:
        return cls(
            id=int(data.get("id", 0)),
            score=int(data.get("score", 0)),
            knocked=int(data.get("knocked", 0)),
            max_combo=int(data.get("max_combo", 0)),
            power_pct=int(data.get("power_pct", 0)),
            precision_hits=int(data.get("precision_hits", 0)),
            overcharged=bool(data.get("overcharged", False)),
            is_new_record=bool(data.get("is_new_record", False)),
            timestamp=str(data.get("timestamp", "")),
        )


def load_score_history(path: Path) -> tuple[int, list[RoundRecord]]:
    """Safely load persisted high score and round history from JSON."""
    try:
        if not path.exists():
            return 0, []
        raw = json.loads(path.read_text(encoding="utf-8"))
        best = int(raw.get("best_score", 0))
        records = [RoundRecord.from_dict(item) for item in raw.get("history", [])[:50]]
        if records:
            best = max(best, max(r.score for r in records))
        return best, records
    except Exception:
        return 0, []


def save_score_history(path: Path, best_score: int, history: Sequence[RoundRecord]) -> None:
    """Safely persist high score and recent records to JSON."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "best_score": int(best_score),
            "history": [r.to_dict() for r in history[:50]],
        }
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        pass


class PhysicsWorld:
    """Self-contained 2D physics & scoring simulation for Desktop Angry Birds."""

    def __init__(
        self,
        width: float,
        height: float,
        floor_y: float | None = None,
        slingshot_x: float | None = None,
        slingshot_y: float | None = None,
        config: SlingshotConfig | None = None,
    ) -> None:
        self.width = max(320.0, float(width))
        self.height = max(240.0, float(height))
        self.floor_y = float(floor_y) if floor_y is not None else self.height - 48.0
        self.slingshot_x = float(slingshot_x) if slingshot_x is not None else self.width - 210.0
        self.slingshot_y = float(slingshot_y) if slingshot_y is not None else self.floor_y - 125.0
        self.config = config or SlingshotConfig()

        self.icons: list[DesktopIconBody] = []
        self.particles: list[Particle] = []
        self.popups: list[ScorePopup] = []
        self.bird = BirdBody(x=self.slingshot_x, y=self.slingshot_y)

        self.screen_shake: float = 0.0
        self.total_hits: int = 0
        self.pending_auto_reload: bool = True
        self._rng = random.Random(42)

        # Scoring & history state (each launched shot is recorded as 1 play).
        self.best_score: int = 0
        self.history: list[RoundRecord] = []
        self.last_record: RoundRecord | None = None
        self.celebration_timer: float = 0.0
        self.celebration_record: RoundRecord | None = None
        self.celebration_prev_best: int = 0

        self.current_score: int = 0
        self._shot_in_progress: bool = False
        self._shot_knocked: int = 0
        self._shot_combo: int = 0
        self._shot_max_combo: int = 0
        self._shot_precision_hits: int = 0
        self._shot_power_pct: int = 0
        self._shot_overcharged: bool = False
        self._shot_clear_awarded: bool = False
        self._shot_elapsed: float = 0.0
        self._last_impact_time: float = 0.0
        self._record_seq: int = 0

    def set_history(self, best_score: int, history: Sequence[RoundRecord]) -> None:
        self.history = list(history)
        self.best_score = max(int(best_score), max((r.score for r in self.history), default=0))
        self._record_seq = max((r.id for r in self.history), default=0)

    def clear_history(self) -> None:
        self.best_score = 0
        self.history.clear()
        self.last_record = None
        self.celebration_timer = 0.0
        self.celebration_record = None
        self._record_seq = 0

    def set_slingshot_position(self, x: float, y: float) -> None:
        self.slingshot_x = float(x)
        self.slingshot_y = float(y)
        if not self.bird.active:
            self.bird.x = self.slingshot_x
            self.bird.y = self.slingshot_y

    def add_icon(self, icon: DesktopIconBody) -> None:
        icon.x = icon.orig_x
        icon.y = icon.orig_y
        self.icons.append(icon)

    def set_icons(self, icons: Sequence[DesktopIconBody]) -> None:
        self.icons = list(icons)
        for icon in self.icons:
            icon.x = icon.orig_x
            icon.y = icon.orig_y
            icon.vx = 0.0
            icon.vy = 0.0
            icon.angle = 0.0
            icon.angular_velocity = 0.0
            icon.pinned = True
            icon.restoring = False

    @property
    def knocked_count(self) -> int:
        return sum(1 for icon in self.icons if not icon.pinned and not icon.restoring)

    @property
    def is_cleaning(self) -> bool:
        return any(icon.restoring for icon in self.icons)

    def clamp_pull_point(self, pointer_x: float, pointer_y: float) -> tuple[float, float]:
        dx = pointer_x - self.slingshot_x
        dy = pointer_y - self.slingshot_y
        dist = math.hypot(dx, dy)
        if dist > self.config.max_pull and dist > 1e-6:
            scale = self.config.max_pull / dist
            dx *= scale
            dy *= scale
        bx = _clamp(self.slingshot_x + dx, self.bird.radius, self.width - self.bird.radius)
        by = _clamp(self.slingshot_y + dy, self.bird.radius, self.floor_y - self.bird.radius)
        return bx, by

    def preview_launch(self, bird_x: float, bird_y: float, hold_seconds: float) -> LaunchParams:
        bx, by = self.clamp_pull_point(bird_x, bird_y)
        return compute_launch_parameters(
            pull_dx=self.slingshot_x - bx,
            pull_dy=self.slingshot_y - by,
            hold_seconds=hold_seconds,
            config=self.config,
        )

    def predict_trajectory(
        self,
        start_x: float,
        start_y: float,
        vx: float,
        vy: float,
        steps: int = 26,
        step_dt: float = 0.045,
    ) -> list[tuple[float, float]]:
        points: list[tuple[float, float]] = []
        g = self.config.gravity
        for i in range(1, steps + 1):
            t = i * step_dt
            px = start_x + vx * t
            py = start_y + vy * t + 0.5 * g * t * t
            if px < -40 or px > self.width + 40 or py > self.floor_y:
                break
            points.append((px, py))
        return points

    def launch_bird(self, bird_x: float, bird_y: float, hold_seconds: float) -> LaunchParams:
        bx, by = self.clamp_pull_point(bird_x, bird_y)
        params = compute_launch_parameters(
            pull_dx=self.slingshot_x - bx,
            pull_dy=self.slingshot_y - by,
            hold_seconds=hold_seconds,
            config=self.config,
        )
        if not params.is_valid:
            self.reload_bird()
            return params

        # Finalize any unclosed previous shot before launching a new one.
        if self._shot_in_progress:
            self.finalize_current_round()

        self.bird.x = bx
        self.bird.y = by
        self.bird.vx = params.vx
        self.bird.vy = params.vy
        self.bird.angle = math.atan2(params.vy, params.vx)
        self.bird.angular_velocity = 0.0
        self.bird.active = True
        self.bird.overcharged = params.is_overcharged
        self.bird.mass_scale = params.mass_scale
        self.bird.rest_timer = 0.0
        self.bird.trail = []

        # Reset per-shot scoring tracker.
        self.current_score = 0
        self._shot_in_progress = True
        self._shot_knocked = 0
        self._shot_combo = 0
        self._shot_max_combo = 0
        self._shot_precision_hits = 0
        self._shot_power_pct = int(round(params.total_power * 100))
        self._shot_overcharged = params.is_overcharged
        self._shot_clear_awarded = False
        self._shot_elapsed = 0.0
        self._last_impact_time = 0.0

        if params.is_overcharged:
            self.spawn_burst(bx, by, 14, ("#ff6b35", "#ffbe0b", "#ef4444"), speed_scale=1.2)
            self.screen_shake = max(self.screen_shake, 5.0)
        return params

    def _award_knock(
        self,
        icon: DesktopIconBody,
        direct: bool,
        precision: bool,
        hit_x: float,
        hit_y: float,
    ) -> None:
        if not self._shot_in_progress:
            return
        self._shot_knocked += 1
        self._shot_combo += 1
        self._shot_max_combo = max(self._shot_max_combo, self._shot_combo)
        self._last_impact_time = self._shot_elapsed

        pts = 100
        tags: list[str] = []
        if direct:
            pts += 50
        if precision:
            pts += 40
            self._shot_precision_hits += 1
            tags.append("精准!")
        if self._shot_combo >= 2:
            combo_bonus = 60 * (self._shot_combo - 1)
            pts += combo_bonus
            tags.append(f"{self._shot_combo}连击")
        if self._shot_overcharged:
            pts = int(round(pts * 1.2))
            tags.append("过载×1.2")

        self.current_score += pts
        label = f"+{pts}" + (f" {' '.join(tags)}" if tags else "")
        color = "#fde047" if precision or self._shot_combo >= 2 else "#ffffff"
        self.popups.append(
            ScorePopup(
                x=hit_x,
                y=hit_y - 16.0,
                text=label,
                color=color,
                scale=1.18 if (precision or self._shot_combo >= 2) else 1.0,
            )
        )

        # Full-clear bonus if all desktop icons are now knocked down!
        if (
            self.icons
            and not self._shot_clear_awarded
            and all(not ic.pinned for ic in self.icons)
        ):
            self._shot_clear_awarded = True
            self.current_score += 300
            self.popups.append(
                ScorePopup(
                    x=self.width * 0.42,
                    y=self.floor_y * 0.42,
                    text="全清桌面! +300",
                    color="#38bdf8",
                    max_life=1.45,
                    scale=1.35,
                )
            )

    def spawn_confetti_celebration(self, count: int = 85) -> None:
        """Spawn celebratory ribbons & confetti burst for a new high score."""
        colors = ("#facc15", "#f97316", "#ef4444", "#38bdf8", "#22c55e", "#a855f7", "#ec4899")
        for _ in range(count):
            origin_x = self._rng.uniform(self.width * 0.15, self.width * 0.85)
            origin_y = self._rng.uniform(self.height * 0.08, self.height * 0.35)
            ang = self._rng.uniform(-math.pi * 0.9, -math.pi * 0.1)
            spd = self._rng.uniform(120.0, 420.0)
            self.particles.append(
                Particle(
                    x=origin_x,
                    y=origin_y,
                    vx=math.cos(ang) * spd,
                    vy=math.sin(ang) * spd - 40.0,
                    size=self._rng.uniform(5.0, 9.5),
                    color=self._rng.choice(colors),
                    max_life=self._rng.uniform(1.6, 2.8),
                    gravity=260.0,
                    shape="confetti",
                    rotation=self._rng.uniform(0.0, math.tau),
                    spin=self._rng.uniform(-9.0, 9.0),
                )
            )

    def finalize_current_round(self) -> RoundRecord | None:
        """Close the active shot, append to history, and celebrate if it's a new record."""
        if not self._shot_in_progress:
            return None
        self._shot_in_progress = False
        prev_best = self.best_score
        is_new_record = self.current_score > 0 and self.current_score > prev_best

        self._record_seq += 1
        rec = RoundRecord(
            id=self._record_seq,
            score=self.current_score,
            knocked=self._shot_knocked,
            max_combo=self._shot_max_combo,
            power_pct=self._shot_power_pct,
            precision_hits=self._shot_precision_hits,
            overcharged=self._shot_overcharged,
            is_new_record=is_new_record,
            timestamp=datetime.datetime.now().strftime("%H:%M:%S"),
        )
        self.history.insert(0, rec)
        if len(self.history) > 50:
            self.history = self.history[:50]
        self.last_record = rec

        if is_new_record:
            self.best_score = rec.score
            self.celebration_prev_best = prev_best
            self.celebration_record = rec
            self.celebration_timer = 3.6
            self.spawn_confetti_celebration(90)
        return rec

    def reload_bird(self) -> None:
        """Return bird to the slingshot anchor (recording any finished active round)."""
        if self._shot_in_progress:
            self.finalize_current_round()
        self.bird.x = self.slingshot_x
        self.bird.y = self.slingshot_y
        self.bird.vx = 0.0
        self.bird.vy = 0.0
        self.bird.angle = 0.0
        self.bird.angular_velocity = 0.0
        self.bird.active = False
        self.bird.overcharged = False
        self.bird.mass_scale = 1.0
        self.bird.rest_timer = 0.0
        self.bird.trail.clear()

    def start_cleanup(self) -> int:
        """Trigger smooth staggered '打扫战场' magnetic restoration of all knocked icons."""
        if self._shot_in_progress:
            self.finalize_current_round()
        restored = 0
        for idx, icon in enumerate(self.icons):
            if not icon.pinned or icon.restoring:
                icon.restoring = True
                icon.pinned = True
                icon.vx = 0.0
                icon.vy = 0.0
                icon.angular_velocity = 0.0
                icon.restore_start_x = icon.x
                icon.restore_start_y = icon.y
                icon.restore_start_angle = (icon.angle + math.pi) % (2.0 * math.pi) - math.pi
                icon.restore_elapsed = 0.0
                icon.restore_delay = min(0.18, (idx % 10) * 0.018)
                icon.restore_duration = 0.62
                restored += 1
        self.reload_bird()
        if restored > 0:
            self.spawn_burst(
                self.width * 0.5,
                self.floor_y - 40.0,
                16,
                ("#38bdf8", "#a5f3fc", "#fde68a"),
                speed_scale=0.8,
            )
        return restored

    def spawn_burst(
        self,
        x: float,
        y: float,
        count: int,
        colors: Sequence[str],
        speed_scale: float = 1.0,
    ) -> None:
        if not colors:
            return
        for _ in range(count):
            ang = self._rng.uniform(0.0, 2.0 * math.pi)
            spd = self._rng.uniform(90.0, 320.0) * speed_scale
            self.particles.append(
                Particle(
                    x=x,
                    y=y,
                    vx=math.cos(ang) * spd,
                    vy=math.sin(ang) * spd - 90.0,
                    size=self._rng.uniform(3.0, 7.0),
                    color=self._rng.choice(colors),
                    max_life=self._rng.uniform(0.30, 0.68),
                )
            )

    def _unpin_icon(
        self,
        icon: DesktopIconBody,
        vx: float,
        vy: float,
        spin: float,
        direct: bool,
        precision: bool,
        hit_x: float,
        hit_y: float,
    ) -> None:
        if icon.pinned and not icon.restoring:
            icon.pinned = False
            icon.vx = vx
            icon.vy = vy
            icon.angular_velocity = spin
            self.total_hits += 1
            self._award_knock(icon, direct=direct, precision=precision, hit_x=hit_x, hit_y=hit_y)

    def _resolve_bird_vs_icon(self, icon: DesktopIconBody) -> None:
        if icon.restoring:
            return

        # Transform bird center into the icon's TIGHT hitbox local frame.
        hcx, hcy = icon.hitbox_center()
        dx = self.bird.x - hcx
        dy = self.bird.y - hcy
        cos_a = math.cos(-icon.angle)
        sin_a = math.sin(-icon.angle)
        local_x = dx * cos_a - dy * sin_a
        local_y = dx * sin_a + dy * cos_a

        closest_x = _clamp(local_x, -icon.half_w, icon.half_w)
        closest_y = _clamp(local_y, -icon.half_h, icon.half_h)
        diff_x = local_x - closest_x
        diff_y = local_y - closest_y
        dist_sq = diff_x * diff_x + diff_y * diff_y
        r = self.bird.radius

        if dist_sq >= r * r:
            return

        dist = math.sqrt(dist_sq)
        if dist > 1e-6:
            n_lx, n_ly = diff_x / dist, diff_y / dist
            overlap = r - dist
        else:
            pen_x = icon.half_w - abs(local_x)
            pen_y = icon.half_h - abs(local_y)
            if pen_x < pen_y:
                n_lx = 1.0 if local_x >= 0 else -1.0
                n_ly = 0.0
                overlap = pen_x + r
            else:
                n_lx = 0.0
                n_ly = 1.0 if local_y >= 0 else -1.0
                overlap = pen_y + r

        cos_w = math.cos(icon.angle)
        sin_w = math.sin(icon.angle)
        nx = n_lx * cos_w - n_ly * sin_w
        ny = n_lx * sin_w + n_ly * cos_w

        world_hit_x = hcx + closest_x * cos_w - closest_y * sin_w
        world_hit_y = hcy + closest_x * sin_w + closest_y * cos_w

        hit_offset_x = closest_x / max(1.0, icon.half_w)
        hit_offset_y = closest_y / max(1.0, icon.half_h)
        is_precision = math.hypot(hit_offset_x, hit_offset_y) <= 0.45

        mass_b = self.bird.mass_scale
        mass_i = 0.95
        inv_b = 1.0 / mass_b
        inv_i = 1.0 / mass_i

        if icon.pinned:
            bird_speed = math.hypot(self.bird.vx, self.bird.vy)
            push_scale = 0.72 + 0.35 * (mass_b - 1.0)
            imp_vx = self.bird.vx * push_scale - nx * max(150.0, bird_speed * 0.36) * 0.55
            imp_vy = self.bird.vy * push_scale - ny * max(110.0, bird_speed * 0.24) * 0.45 - 80.0
            torque = (hit_offset_x * imp_vy - hit_offset_y * imp_vx) * 0.012
            spin = _clamp(torque + self._rng.uniform(-2.8, 2.8), -11.0, 11.0)
            self._unpin_icon(
                icon,
                imp_vx,
                imp_vy,
                spin,
                direct=True,
                precision=is_precision,
                hit_x=world_hit_x,
                hit_y=world_hit_y,
            )

            self.bird.x += nx * overlap * 0.45
            self.bird.y += ny * overlap * 0.45
            icon.x -= nx * overlap * 0.55
            icon.y -= ny * overlap * 0.55

            retain = 0.80 if self.bird.overcharged else 0.62
            self.bird.vx *= retain
            self.bird.vy *= retain
            self.bird.angular_velocity += self._rng.uniform(-4.5, 4.5)

            shake = min(14.0, 3.5 + bird_speed * 0.005 * mass_b)
            self.screen_shake = max(self.screen_shake, shake)
            palette = ("#ffbe0b", "#fb8500", "#ef4444") if self.bird.overcharged else ("#fde68a", "#fca5a5", "#ffffff")
            self.spawn_burst(
                world_hit_x,
                world_hit_y,
                10 if not self.bird.overcharged else 16,
                palette,
                speed_scale=1.0 if not self.bird.overcharged else 1.25,
            )
            return

        # Dynamic vs dynamic bounce.
        self.bird.x += nx * overlap * (inv_b / (inv_b + inv_i))
        self.bird.y += ny * overlap * (inv_b / (inv_b + inv_i))
        icon.x -= nx * overlap * (inv_i / (inv_b + inv_i))
        icon.y -= ny * overlap * (inv_i / (inv_b + inv_i))

        rvx = self.bird.vx - icon.vx
        rvy = self.bird.vy - icon.vy
        vel_along_normal = rvx * nx + rvy * ny
        if vel_along_normal < 0.0:
            restitution = 0.42
            j = -(1.0 + restitution) * vel_along_normal / (inv_b + inv_i)
            ix = j * nx
            iy = j * ny
            self.bird.vx += ix * inv_b
            self.bird.vy += iy * inv_b
            icon.vx -= ix * inv_i
            icon.vy -= iy * inv_i
            icon.angular_velocity = _clamp(
                icon.angular_velocity + (hit_offset_x * (-iy) - hit_offset_y * (-ix)) * 0.008,
                -12.0,
                12.0,
            )
            if abs(vel_along_normal) > 220.0:
                self.screen_shake = max(self.screen_shake, min(8.0, abs(vel_along_normal) * 0.008))
                self.spawn_burst(world_hit_x, world_hit_y, 4, ("#fef08a", "#e2e8f0"), speed_scale=0.65)

    def _resolve_icon_vs_icon(self, a: DesktopIconBody, b: DesktopIconBody) -> None:
        if a.restoring or b.restoring:
            return
        if a.pinned and b.pinned:
            return

        # Exact SAT check between tight oriented bounding boxes.
        colliding, nx, ny, overlap = _sat_obb_collision(a, b)
        if not colliding:
            return

        if a.pinned != b.pinned:
            dyn = b if a.pinned else a
            pin = a if a.pinned else b
            dyn_speed = math.hypot(dyn.vx, dyn.vy)
            if dyn_speed > 130.0:
                sign = -1.0 if a.pinned else 1.0
                hx, hy = pin.hitbox_center()
                self._unpin_icon(
                    pin,
                    dyn.vx * 0.62 + sign * nx * 65.0,
                    dyn.vy * 0.58 + sign * ny * 55.0 - 40.0,
                    _clamp(dyn.angular_velocity * -0.7 + self._rng.uniform(-2.8, 2.8), -10.0, 10.0),
                    direct=False,
                    precision=False,
                    hit_x=hx,
                    hit_y=hy,
                )
                dyn.vx *= 0.68
                dyn.vy *= 0.68
                self.spawn_burst((a.x + b.x) * 0.5, (a.y + b.y) * 0.5, 5, ("#fde68a", "#ffffff"), speed_scale=0.6)
            else:
                sign = 1.0 if a.pinned else -1.0
                dyn.x += sign * nx * overlap
                dyn.y += sign * ny * overlap
                return

        half_overlap = overlap * 0.5
        a.x -= nx * half_overlap
        a.y -= ny * half_overlap
        b.x += nx * half_overlap
        b.y += ny * half_overlap

        rvx = b.vx - a.vx
        rvy = b.vy - a.vy
        vel_along_normal = rvx * nx + rvy * ny
        if vel_along_normal < 0.0:
            restitution = 0.24
            j = -(1.0 + restitution) * vel_along_normal * 0.5
            a.vx -= j * nx
            a.vy -= j * ny
            b.vx += j * nx
            b.vy += j * ny

            tx, ty = -ny, nx
            vt = rvx * tx + rvy * ty
            friction = vt * 0.18
            a.vx += friction * tx
            a.vy += friction * ty
            b.vx -= friction * tx
            b.vy -= friction * ty

            spin_transfer = (b.angular_velocity - a.angular_velocity) * 0.15
            a.angular_velocity += spin_transfer
            b.angular_velocity -= spin_transfer

    def _constrain_icon_to_bounds(self, icon: DesktopIconBody) -> None:
        down_ext, up_ext = icon.floor_clearance()
        left_ext, right_ext = icon.wall_clearance()

        if icon.y + down_ext > self.floor_y:
            icon.y = self.floor_y - down_ext
            if icon.vy > 90.0:
                icon.vy = -icon.vy * 0.28
                icon.angular_velocity += icon.vx * 0.008
            else:
                icon.vy = 0.0
            icon.vx *= 0.78
            icon.angular_velocity *= 0.72
            if abs(icon.vx) < 8.0:
                icon.vx = 0.0
            if abs(icon.angular_velocity) < 0.12:
                icon.angular_velocity = 0.0

        if icon.x - left_ext < 0.0:
            icon.x = left_ext
            icon.vx = abs(icon.vx) * 0.42
            icon.angular_velocity *= 0.8
        elif icon.x + right_ext > self.width:
            icon.x = self.width - right_ext
            icon.vx = -abs(icon.vx) * 0.42
            icon.angular_velocity *= 0.8

        if icon.y - up_ext < 0.0:
            icon.y = up_ext
            icon.vy = abs(icon.vy) * 0.35

    def step(self, dt: float) -> None:
        dt = _clamp(dt, 0.0, 0.05)
        if dt <= 0.0:
            return

        self.screen_shake = max(0.0, self.screen_shake - dt * 28.0)
        if self.celebration_timer > 0.0:
            self.celebration_timer = max(0.0, self.celebration_timer - dt)

        if self._shot_in_progress:
            self._shot_elapsed += dt

        # Update particles (dots & confetti).
        alive_particles: list[Particle] = []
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
                alive_particles.append(p)
        self.particles = alive_particles

        # Update floating score popups.
        alive_popups: list[ScorePopup] = []
        for pop in self.popups:
            pop.life += dt
            if pop.life < pop.max_life:
                pop.y -= 48.0 * dt
                alive_popups.append(pop)
        self.popups = alive_popups

        # Animate restoring icons ('打扫战场').
        for icon in self.icons:
            if not icon.restoring:
                continue
            icon.restore_elapsed += dt
            t_raw = icon.restore_elapsed - icon.restore_delay
            if t_raw <= 0.0:
                continue
            progress = t_raw / max(0.05, icon.restore_duration)
            if progress >= 1.0:
                icon.x = icon.orig_x
                icon.y = icon.orig_y
                icon.angle = 0.0
                icon.vx = 0.0
                icon.vy = 0.0
                icon.angular_velocity = 0.0
                icon.pinned = True
                icon.restoring = False
            else:
                eased = ease_out_back(progress)
                icon.x = icon.restore_start_x + (icon.orig_x - icon.restore_start_x) * eased
                icon.y = icon.restore_start_y + (icon.orig_y - icon.restore_start_y) * eased
                icon.angle = icon.restore_start_angle * (1.0 - eased)

        substeps = 4
        sub_dt = dt / substeps
        g = self.config.gravity

        for _ in range(substeps):
            if self.bird.active:
                self.bird.vy += g * sub_dt
                self.bird.x += self.bird.vx * sub_dt
                self.bird.y += self.bird.vy * sub_dt
                self.bird.angle += self.bird.angular_velocity * sub_dt

                r = self.bird.radius
                if self.bird.y + r > self.floor_y:
                    self.bird.y = self.floor_y - r
                    if self.bird.vy > 80.0:
                        self.bird.vy = -self.bird.vy * 0.48
                        self.bird.vx *= 0.84
                        self.bird.angular_velocity = self.bird.vx / r * 0.65
                        self.spawn_burst(self.bird.x, self.floor_y - 2.0, 4, ("#e2e8f0", "#cbd5e1"), 0.5)
                    else:
                        self.bird.vy = 0.0
                        self.bird.vx *= 0.90
                        self.bird.angular_velocity *= 0.85

                if self.bird.x - r < 0.0:
                    self.bird.x = r
                    self.bird.vx = abs(self.bird.vx) * 0.55
                elif self.bird.x + r > self.width:
                    self.bird.x = self.width - r
                    self.bird.vx = -abs(self.bird.vx) * 0.55

                if self.bird.y - r < 0.0:
                    self.bird.y = r
                    self.bird.vy = abs(self.bird.vy) * 0.45

            for icon in self.icons:
                if icon.pinned or icon.restoring:
                    continue
                icon.vy += g * sub_dt
                icon.x += icon.vx * sub_dt
                icon.y += icon.vy * sub_dt
                icon.angle += icon.angular_velocity * sub_dt
                icon.vx *= 0.998
                icon.angular_velocity *= 0.995

            if self.bird.active:
                for icon in self.icons:
                    self._resolve_bird_vs_icon(icon)

            count = len(self.icons)
            for i in range(count):
                for j in range(i + 1, count):
                    self._resolve_icon_vs_icon(self.icons[i], self.icons[j])

            for icon in self.icons:
                if not icon.pinned and not icon.restoring:
                    self._constrain_icon_to_bounds(icon)

        if self.bird.active:
            speed = math.hypot(self.bird.vx, self.bird.vy)
            if speed > 65.0:
                if not self.bird.trail or math.hypot(
                    self.bird.x - self.bird.trail[-1][0],
                    self.bird.y - self.bird.trail[-1][1],
                ) > 10.0:
                    self.bird.trail.append((self.bird.x, self.bird.y, self.bird.overcharged))
                    if len(self.bird.trail) > 48:
                        self.bird.trail.pop(0)
            if speed < 42.0 and self.bird.y + self.bird.radius >= self.floor_y - 3.0:
                self.bird.rest_timer += dt
            else:
                self.bird.rest_timer = 0.0

            quiet_after_impact = (self._shot_elapsed - self._last_impact_time) >= 0.9
            if self.pending_auto_reload and self.bird.rest_timer > 1.15 and quiet_after_impact:
                self.reload_bird()
