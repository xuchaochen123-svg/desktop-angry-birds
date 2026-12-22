"""Unit tests for Desktop Angry Birds tight physics & scoring engine."""

from __future__ import annotations

import math
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from physics import (
    DesktopIconBody,
    PhysicsWorld,
    SlingshotConfig,
    compute_launch_parameters,
    load_score_history,
    save_score_history,
)


class TestDualFactorLaunch(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = SlingshotConfig()

    def test_pull_distance_increases_speed_monotonically(self) -> None:
        short = compute_launch_parameters(-40, 0, hold_seconds=0.8, config=self.cfg)
        medium = compute_launch_parameters(-90, 0, hold_seconds=0.8, config=self.cfg)
        long_pull = compute_launch_parameters(-145, 0, hold_seconds=0.8, config=self.cfg)
        self.assertTrue(short.is_valid and medium.is_valid and long_pull.is_valid)
        self.assertLess(short.speed, medium.speed)
        self.assertLess(medium.speed, long_pull.speed)

    def test_hold_duration_increases_speed_and_mass_monotonically(self) -> None:
        quick = compute_launch_parameters(-100, -20, hold_seconds=0.05, config=self.cfg)
        mid = compute_launch_parameters(-100, -20, hold_seconds=0.9, config=self.cfg)
        full = compute_launch_parameters(-100, -20, hold_seconds=2.0, config=self.cfg)
        self.assertLess(quick.speed, mid.speed)
        self.assertLess(mid.speed, full.speed)
        self.assertLess(quick.mass_scale, mid.mass_scale)
        self.assertLess(mid.mass_scale, full.mass_scale)

    def test_combined_pull_and_hold_triggers_overcharge(self) -> None:
        not_enough_hold = compute_launch_parameters(-120, 0, hold_seconds=0.5, config=self.cfg)
        not_enough_pull = compute_launch_parameters(-35, 0, hold_seconds=2.0, config=self.cfg)
        overcharged = compute_launch_parameters(-120, 0, hold_seconds=1.9, config=self.cfg)
        self.assertFalse(not_enough_hold.is_overcharged)
        self.assertFalse(not_enough_pull.is_overcharged)
        self.assertTrue(overcharged.is_overcharged)

    def test_tiny_pull_cancels_shot(self) -> None:
        cancelled = compute_launch_parameters(-5, 3, hold_seconds=1.5, config=self.cfg)
        self.assertFalse(cancelled.is_valid)
        self.assertEqual(cancelled.speed, 0.0)


class TestPhysicsAndScoring(unittest.TestCase):
    def _make_world(self) -> PhysicsWorld:
        return PhysicsWorld(width=1280, height=720, floor_y=672, slingshot_x=980, slingshot_y=520)

    def test_tight_hitbox_does_not_hit_empty_margin(self) -> None:
        world = self._make_world()
        icon = DesktopIconBody(
            orig_x=500,
            orig_y=500,
            width=80,
            height=90,
            label="空隙测试",
            kind="folder",
            hit_w=40,
            hit_h=40,
            hit_offset_y=-16,
        )
        world.add_icon(icon)
        # Place bird inside old padded cell corner (below tight graphic box) but outside tight hitbox.
        world.bird.active = True
        world.bird.vx = 0.0
        world.bird.vy = 0.0
        world.bird.radius = 18.0
        world.bird.x = 500.0
        world.bird.y = 542.0  # hcy = 484, bottom edge = 504, gap = 38px > radius 18px
        world._resolve_bird_vs_icon(icon)
        self.assertTrue(icon.pinned, "Tight hitbox must not falsely trigger in empty label padding")

    def test_predict_trajectory_matches_freefall(self) -> None:
        world = self._make_world()
        points = world.predict_trajectory(980, 520, vx=-500, vy=-300, steps=10, step_dt=0.05)
        px, py = points[0]
        self.assertAlmostEqual(px, 980 - 500 * 0.05, places=4)
        self.assertAlmostEqual(py, 520 - 300 * 0.05 + 0.5 * world.config.gravity * 0.0025, places=4)

    def test_scoring_history_and_new_high_score_celebration(self) -> None:
        world = self._make_world()
        first = DesktopIconBody(orig_x=780, orig_y=515, width=70, height=80, label="工作资料", kind="folder")
        second = DesktopIconBody(orig_x=728, orig_y=515, width=70, height=80, label="项目代码", kind="folder")
        world.add_icon(first)
        world.add_icon(second)

        params = world.launch_bird(bird_x=1120, bird_y=535, hold_seconds=1.8)
        self.assertTrue(params.is_valid)
        for _ in range(240):
            world.step(1.0 / 60.0)

        self.assertFalse(first.pinned)
        self.assertGreater(len(world.history), 0, "Shot must be recorded in score history")
        rec = world.history[0]
        self.assertGreater(rec.score, 0)
        self.assertTrue(rec.is_new_record, "First positive score must trigger new high score record")
        self.assertEqual(world.best_score, rec.score)
        self.assertIsNotNone(world.celebration_record)

        # Ensure icons settle strictly inside floor bounds.
        for icon in world.icons:
            if not icon.pinned:
                down_ext, _up_ext = icon.floor_clearance()
                self.assertLessEqual(icon.y + down_ext, world.floor_y + 1.5)
                self.assertTrue(math.isfinite(icon.x) and math.isfinite(icon.y))

        # Test JSON save/load persistence roundtrip.
        with tempfile.TemporaryDirectory() as tmpdir:
            p = Path(tmpdir) / "scores.json"
            save_score_history(p, world.best_score, world.history)
            loaded_best, loaded_hist = load_score_history(p)
            self.assertEqual(loaded_best, world.best_score)
            self.assertEqual(len(loaded_hist), len(world.history))
            self.assertEqual(loaded_hist[0].score, rec.score)

    def test_cleanup_restores_all_icons_to_original_slots(self) -> None:
        world = self._make_world()
        a = DesktopIconBody(orig_x=100, orig_y=120, width=72, height=82, label="此电脑", kind="pc")
        b = DesktopIconBody(orig_x=190, orig_y=120, width=72, height=82, label="回收站", kind="recycle")
        world.add_icon(a)
        world.add_icon(b)
        a.pinned = False
        a.x, a.y, a.angle = 420.0, 620.0, 1.35
        b.pinned = False
        b.x, b.y, b.angle = 520.0, 615.0, -2.10

        self.assertEqual(world.start_cleanup(), 2)
        for _ in range(90):
            world.step(1.0 / 60.0)

        self.assertFalse(world.is_cleaning)
        self.assertEqual(world.knocked_count, 0)
        for icon in (a, b):
            self.assertTrue(icon.pinned)
            self.assertAlmostEqual(icon.x, icon.orig_x, places=5)
            self.assertAlmostEqual(icon.y, icon.orig_y, places=5)
            self.assertAlmostEqual(icon.angle, 0.0, places=5)


if __name__ == "__main__":
    unittest.main()
