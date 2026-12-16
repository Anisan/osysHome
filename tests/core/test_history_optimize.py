"""Unit-тесты чистой логики history_optimize (без БД)."""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta

from app.core.lib.history_optimize import (
    parse_optimize_config,
    should_save_history_on_write,
    collapse_same_rows,
    plan_rollup,
    rollup_needed,
    apply_max_points,
)


def _row(i, value, added, source="sensor"):
    return {"id": i, "value": value, "added": added, "source": source}


class TestParseOptimizeConfig(unittest.TestCase):
    def test_none_without_key(self):
        self.assertIsNone(parse_optimize_config(None))
        self.assertIsNone(parse_optimize_config({}))
        self.assertIsNone(parse_optimize_config({"foo": 1}))

    def test_defaults(self):
        cfg = parse_optimize_config({"history_optimize": {}})
        self.assertIsNotNone(cfg)
        self.assertFalse(cfg["enabled"])
        self.assertEqual(cfg["mode"], "none")
        self.assertFalse(cfg["collapse_same"])
        self.assertIsNone(cfg["max_points"])
        self.assertEqual(cfg["write"]["skip_unchanged"], False)
        self.assertEqual(cfg["tiers"], [])

    def test_invalid_mode_becomes_none(self):
        cfg = parse_optimize_config({"history_optimize": {"mode": "weird"}})
        self.assertEqual(cfg["mode"], "none")

    def test_interval_shortcut_tier(self):
        cfg = parse_optimize_config({
            "history_optimize": {
                "enabled": True,
                "mode": "interval",
                "after_days": 2,
                "interval_sec": 120,
            }
        })
        self.assertTrue(cfg["enabled"])
        self.assertEqual(len(cfg["tiers"]), 1)
        self.assertEqual(cfg["tiers"][0]["after_days"], 2.0)
        self.assertEqual(cfg["tiers"][0]["interval_sec"], 120.0)
        self.assertIsNone(cfg["tiers"][0]["agg"])

    def test_agg_bucket_shortcut(self):
        cfg = parse_optimize_config({
            "history_optimize": {
                "enabled": True,
                "mode": "agg_bucket",
                "interval_sec": 600,
                "agg": "minmax",
            }
        })
        self.assertEqual(cfg["tiers"][0]["agg"], "minmax")

    def test_tiers_sorted(self):
        cfg = parse_optimize_config({
            "history_optimize": {
                "tiers": [
                    {"after_days": 7, "interval_sec": 3600},
                    {"after_days": 1, "interval_sec": 60},
                ]
            }
        })
        self.assertEqual(cfg["tiers"][0]["after_days"], 1.0)
        self.assertEqual(cfg["tiers"][1]["after_days"], 7.0)


class TestWriteFilters(unittest.TestCase):
    def test_no_config_allows(self):
        self.assertTrue(should_save_history_on_write(None, 1, 2, None))

    def test_skip_unchanged(self):
        cfg = parse_optimize_config({
            "history_optimize": {"write": {"skip_unchanged": True}}
        })
        self.assertFalse(should_save_history_on_write(cfg, 10, 10, None))
        self.assertFalse(should_save_history_on_write(cfg, 10, 10.0, None))
        self.assertTrue(should_save_history_on_write(cfg, 10, 11, None))

    def test_deadband(self):
        cfg = parse_optimize_config({
            "history_optimize": {"write": {"deadband": 0.5}}
        })
        self.assertFalse(should_save_history_on_write(cfg, 10.0, 10.2, None))
        self.assertTrue(should_save_history_on_write(cfg, 10.0, 10.6, None))

    def test_interval_sec(self):
        now = datetime(2024, 1, 1, 12, 0, 0)
        cfg = parse_optimize_config({
            "history_optimize": {"write": {"interval_sec": 60}}
        })
        last = now - timedelta(seconds=30)
        self.assertFalse(should_save_history_on_write(cfg, 1, 2, last, now))
        last2 = now - timedelta(seconds=90)
        self.assertTrue(should_save_history_on_write(cfg, 1, 2, last2, now))


class TestCollapseSame(unittest.TestCase):
    def test_collapse_runs(self):
        t0 = datetime(2024, 1, 1, 0, 0, 0)
        rows = [
            _row(1, "1", t0),
            _row(2, "1", t0 + timedelta(minutes=1)),
            _row(3, "1", t0 + timedelta(minutes=2)),
            _row(4, "0", t0 + timedelta(minutes=3)),
            _row(5, "0", t0 + timedelta(minutes=4)),
            _row(6, "1", t0 + timedelta(minutes=5)),
        ]
        out = collapse_same_rows(rows)
        self.assertEqual([r["id"] for r in out], [1, 4, 6])


class TestPlanRollup(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2024, 6, 15, 12, 0, 0)

    def test_disabled_keeps_all(self):
        rows = [_row(1, "1", self.now - timedelta(days=2))]
        cfg = parse_optimize_config({"history_optimize": {"enabled": False, "mode": "interval"}})
        keep, inserts = plan_rollup(rows, cfg, self.now)
        self.assertEqual(keep, {1})
        self.assertEqual(inserts, [])

    def test_interval_keeps_raw_window(self):
        # after_days=1 → свежие <1 дня остаются, старые бакетами по 3600с
        cfg = parse_optimize_config({
            "history_optimize": {
                "enabled": True,
                "mode": "interval",
                "after_days": 1,
                "interval_sec": 3600,
            }
        })
        fresh = [
            _row(10, "1", self.now - timedelta(hours=1)),
            _row(11, "2", self.now - timedelta(minutes=30)),
        ]
        # два часа в одном бакете сутки назад
        old_base = self.now - timedelta(days=2)
        old = [
            _row(1, "10", old_base),
            _row(2, "11", old_base + timedelta(minutes=10)),
            _row(3, "12", old_base + timedelta(minutes=20)),
        ]
        keep, inserts = plan_rollup(fresh + old, cfg, self.now)
        self.assertIn(10, keep)
        self.assertIn(11, keep)
        # в старом бакете остаётся last (id=3)
        self.assertIn(3, keep)
        self.assertNotIn(1, keep)
        self.assertNotIn(2, keep)
        self.assertEqual(inserts, [])

    def test_agg_avg(self):
        cfg = parse_optimize_config({
            "history_optimize": {
                "enabled": True,
                "mode": "agg_bucket",
                "after_days": 0,
                "interval_sec": 3600,
                "agg": "avg",
            }
        })
        base = self.now - timedelta(hours=3)
        rows = [
            _row(1, "10", base),
            _row(2, "20", base + timedelta(minutes=10)),
            _row(3, "30", base + timedelta(minutes=20)),
        ]
        keep, inserts = plan_rollup(rows, cfg, self.now)
        self.assertEqual(keep, set())
        self.assertEqual(len(inserts), 1)
        self.assertEqual(float(inserts[0]["value"]), 20.0)
        self.assertTrue(inserts[0]["source"].startswith("rollup:"))

    def test_agg_minmax(self):
        cfg = parse_optimize_config({
            "history_optimize": {
                "enabled": True,
                "mode": "agg_bucket",
                "after_days": 0,
                "interval_sec": 3600,
                "agg": "minmax",
            }
        })
        base = self.now - timedelta(hours=3)
        rows = [
            _row(1, "10", base),
            _row(2, "50", base + timedelta(minutes=5)),
            _row(3, "20", base + timedelta(minutes=10)),
        ]
        keep, inserts = plan_rollup(rows, cfg, self.now)
        self.assertEqual(keep, set())
        self.assertEqual(len(inserts), 2)
        values = sorted(float(x["value"]) for x in inserts)
        self.assertEqual(values, [10.0, 50.0])

    def test_non_numeric_agg_falls_back_to_last(self):
        cfg = parse_optimize_config({
            "history_optimize": {
                "enabled": True,
                "mode": "agg_bucket",
                "after_days": 0,
                "interval_sec": 3600,
                "agg": "avg",
            }
        })
        base = self.now - timedelta(hours=3)
        rows = [
            _row(1, "on", base),
            _row(2, "off", base + timedelta(minutes=5)),
        ]
        keep, inserts = plan_rollup(rows, cfg, self.now)
        self.assertEqual(keep, {2})
        self.assertEqual(inserts, [])

    def test_tiered_raw_untouched(self):
        cfg = parse_optimize_config({
            "history_optimize": {
                "enabled": True,
                "mode": "tiered",
                "tiers": [
                    {"after_days": 1, "interval_sec": 60, "agg": None},
                    {"after_days": 7, "interval_sec": 3600, "agg": "avg"},
                ],
            }
        })
        fresh = [_row(100, "5", self.now - timedelta(hours=2))]
        mid_base = self.now - timedelta(days=3)
        mid = [
            _row(1, "1", mid_base),
            _row(2, "2", mid_base + timedelta(seconds=10)),
            _row(3, "3", mid_base + timedelta(seconds=20)),
        ]
        keep, inserts = plan_rollup(fresh + mid, cfg, self.now)
        self.assertIn(100, keep)
        # mid zone: interval 60, last in bucket
        self.assertIn(3, keep)
        self.assertNotIn(1, keep)
        self.assertNotIn(2, keep)

    def test_max_points(self):
        cfg = parse_optimize_config({
            "history_optimize": {
                "enabled": True,
                "mode": "none",
                "max_points": 2,
            }
        })
        t0 = self.now - timedelta(days=1)
        rows = [
            _row(1, "a", t0),
            _row(2, "b", t0 + timedelta(hours=1)),
            _row(3, "c", t0 + timedelta(hours=2)),
        ]
        keep, inserts = plan_rollup(rows, cfg, self.now)
        self.assertEqual(keep, {2, 3})
        self.assertEqual(inserts, [])

    def test_collapse_mode(self):
        cfg = parse_optimize_config({
            "history_optimize": {
                "enabled": True,
                "mode": "collapse_same",
            }
        })
        t0 = self.now - timedelta(days=1)
        rows = [
            _row(1, "1", t0),
            _row(2, "1", t0 + timedelta(minutes=1)),
            _row(3, "0", t0 + timedelta(minutes=2)),
        ]
        keep, _ = plan_rollup(rows, cfg, self.now)
        self.assertEqual(keep, {1, 3})

    def test_idempotent_interval_on_collapsed(self):
        cfg = parse_optimize_config({
            "history_optimize": {
                "enabled": True,
                "mode": "interval",
                "after_days": 0,
                "interval_sec": 3600,
            }
        })
        base = self.now - timedelta(hours=5)
        rows = [
            _row(1, "10", base),
            _row(2, "11", base + timedelta(minutes=5)),
        ]
        keep1, ins1 = plan_rollup(rows, cfg, self.now)
        self.assertEqual(keep1, {2})
        self.assertEqual(ins1, [])
        # повтор на уже сжатом наборе
        kept_rows = [r for r in rows if r["id"] in keep1]
        keep2, ins2 = plan_rollup(kept_rows, cfg, self.now)
        self.assertEqual(keep2, {2})
        self.assertEqual(ins2, [])

    def test_apply_max_points_helper(self):
        rows = [_row(i, str(i), self.now) for i in range(5)]
        out = apply_max_points(rows, 3)
        self.assertEqual([r["id"] for r in out], [2, 3, 4])

    def test_rollup_needed(self):
        self.assertFalse(rollup_needed(None))
        self.assertFalse(rollup_needed(parse_optimize_config({"history_optimize": {}})))
        self.assertTrue(rollup_needed(parse_optimize_config({
            "history_optimize": {"enabled": True, "mode": "interval", "interval_sec": 60}
        })))
        self.assertTrue(rollup_needed(parse_optimize_config({
            "history_optimize": {"enabled": True, "mode": "none", "max_points": 100}
        })))


if __name__ == "__main__":
    unittest.main()
