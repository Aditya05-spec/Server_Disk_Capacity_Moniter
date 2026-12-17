"""Tests for the disk and inode capacity alert CLI."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from decimal import Decimal
from pathlib import Path

from alerts import (
    Snapshot,
    evaluate_alerts,
    format_alert,
    load_rules,
    load_snapshots,
    main,
)


def make_snap(
    day_str: str,
    host: str = "srv-1",
    used: str | float | int = 0,
    total: str | float | int = 100,
    inode: str | float | int = 10,
) -> Snapshot:
    return Snapshot(
        day=date.fromisoformat(day_str),
        host=host,
        used_gb=Decimal(str(used)),
        total_gb=Decimal(str(total)),
        inode_pct=Decimal(str(inode)),
    )


class TestSampleEndToEnd(unittest.TestCase):
    def test_sample_files_match_expected_output(self) -> None:
        root = Path(__file__).resolve().parent.parent
        csv_path = root / "disk_usage.csv"
        rules_path = root / "rules.json"

        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main([str(csv_path), str(rules_path)])

        self.assertEqual(code, 0)
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(
            stdout.getvalue().splitlines(),
            [
                "2026-09-03 1 db-prod-01 utilization_pct >= 85%",
                "2026-09-05 2 app-node-02 daily_growth_gb >= 40GB (2d)",
                "2026-09-06 3 db-prod-01 days_to_full <= 5d (4d)",
                "2026-09-08 4 app-node-02 inode_divergence >= 25%",
            ],
        )


class TestUtilizationPct(unittest.TestCase):
    def test_hysteresis_and_strict_reset_boundary(self) -> None:
        snaps = {
            "db-1": [
                make_snap("2026-09-01", "db-1", 84.9, 100),  # 84.9% -> below
                make_snap("2026-09-02", "db-1", 85.0, 100),  # 85.0% -> fires
                make_snap("2026-09-03", "db-1", 90.0, 100),  # still active -> no refire
                make_snap("2026-09-04", "db-1", 82.0, 100),  # exact 85-3=82 -> NOT strictly below
                make_snap("2026-09-05", "db-1", 86.0, 100),  # still active -> no refire
                make_snap("2026-09-06", "db-1", 81.9, 100),  # < 82 -> re-arms
                make_snap("2026-09-07", "db-1", 85.0, 100),  # fires again
            ]
        }
        rules = [
            {
                "id": "1",
                "host": "db-1",
                "type": "utilization_pct",
                "threshold_pct": 85,
                "hysteresis_pct": 3,
            }
        ]
        alerts = evaluate_alerts(snaps, rules)
        self.assertEqual([a.day.isoformat() for a in alerts], ["2026-09-02", "2026-09-07"])

    def test_exact_decimal_percentage_avoids_float_underflow(self) -> None:
        # In IEEE-754 float, (57 / 100) * 100 == 56.99999999999999 < 57.
        snaps = {"srv-1": [make_snap("2026-09-01", "srv-1", 57, 100)]}
        rules = [{"id": "1", "host": "srv-1", "type": "utilization_pct", "threshold_pct": 57}]
        alerts = evaluate_alerts(snaps, rules)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(format_alert(alerts[0]), "2026-09-01 1 srv-1 utilization_pct >= 57%")


class TestDailyGrowthGb(unittest.TestCase):
    def test_streak_fires_once_per_streak_and_resets_on_dip(self) -> None:
        snaps = {
            "app-1": [
                make_snap("2026-09-01", "app-1", 100, 1000),
                make_snap("2026-09-02", "app-1", 140, 1000),  # +40 (streak 1)
                make_snap("2026-09-03", "app-1", 185, 1000),  # +45 (streak 2 -> fires)
                make_snap("2026-09-04", "app-1", 240, 1000),  # +55 (streak 3 -> already active)
                make_snap("2026-09-05", "app-1", 230, 1000),  # -10 (cleanup resets streak)
                make_snap("2026-09-06", "app-1", 270, 1000),  # +40 (streak 1)
                make_snap("2026-09-07", "app-1", 310, 1000),  # +40 (streak 2 -> fires again)
            ]
        }
        rules = [
            {
                "id": "2",
                "host": "app-1",
                "type": "daily_growth_gb",
                "min_delta_gb": 40,
                "streak_days": 2,
            }
        ]
        alerts = evaluate_alerts(snaps, rules)
        self.assertEqual([a.day.isoformat() for a in alerts], ["2026-09-03", "2026-09-07"])

    def test_missing_day_breaks_consecutive_streak(self) -> None:
        snaps = {
            "app-1": [
                make_snap("2026-09-01", "app-1", 100, 1000),
                make_snap("2026-09-02", "app-1", 150, 1000),  # +50 (streak 1)
                # 2026-09-03 missing
                make_snap("2026-09-04", "app-1", 300, 1000),  # 2-day gap breaks streak
                make_snap("2026-09-05", "app-1", 350, 1000),  # +50 (streak 1)
                make_snap("2026-09-06", "app-1", 400, 1000),  # +50 (streak 2 -> fires)
            ]
        }
        rules = [
            {
                "id": "2",
                "host": "app-1",
                "type": "daily_growth_gb",
                "min_delta_gb": 40,
                "streak_days": 2,
            }
        ]
        alerts = evaluate_alerts(snaps, rules)
        self.assertEqual([a.day.isoformat() for a in alerts], ["2026-09-06"])


class TestDaysToFull(unittest.TestCase):
    def test_requires_full_lookback_window_and_positive_growth(self) -> None:
        snaps = {
            "db-1": [
                make_snap("2026-09-01", "db-1", 800, 1000),
                make_snap("2026-09-02", "db-1", 850, 1000),  # 1 transition (remaining=150)
                make_snap("2026-09-03", "db-1", 900, 1000),  # 2 transitions (< lookback 3)
                make_snap("2026-09-04", "db-1", 900, 1000),  # 3 transitions: avg=100/3, rem=100 -> 3d <= 3d -> fires
                make_snap("2026-09-05", "db-1", 850, 1000),  # avg=0 -> resets
                make_snap("2026-09-06", "db-1", 800, 1000),  # negative avg -> no fire
                make_snap("2026-09-07", "db-1", 940, 1000),  # 3 transitions (09-04..09-07): avg=40/3, rem=60 -> 4.5d > 3d
                make_snap("2026-09-08", "db-1", 970, 1000),  # 3 transitions (09-05..09-08): avg=120/3=40, rem=30 -> 0.75d -> fires
            ]
        }
        rules = [
            {
                "id": "3",
                "host": "db-1",
                "type": "days_to_full",
                "lookback_days": 3,
                "max_days_left": 3,
            }
        ]
        alerts = evaluate_alerts(snaps, rules)
        self.assertEqual([a.day.isoformat() for a in alerts], ["2026-09-04", "2026-09-08"])

    def test_missing_days_normalizes_growth_by_elapsed_days(self) -> None:
        snaps = {
            "db-1": [
                make_snap("2026-09-01", "db-1", 700, 1000),
                # 2026-09-02 missing
                make_snap("2026-09-03", "db-1", 740, 1000),  # +40 over 2 days
                make_snap("2026-09-04", "db-1", 760, 1000),  # +20 over 1 day; total +60 over 3 days = 20/day, rem=240 -> 12d (> 5d)
            ]
        }
        rules = [
            {
                "id": "3",
                "host": "db-1",
                "type": "days_to_full",
                "lookback_days": 2,
                "max_days_left": 5,
            }
        ]
        self.assertEqual(evaluate_alerts(snaps, rules), [])


class TestInodeDivergence(unittest.TestCase):
    def test_requires_prior_day_below_gap_and_refires_after_recovery(self) -> None:
        snaps = {
            "app-1": [
                make_snap("2026-09-01", "app-1", 10, 100, 50),  # gap=40 on day 0 -> no prior day below 25
                make_snap("2026-09-02", "app-1", 10, 100, 45),  # gap=35 -> still >= 25
                make_snap("2026-09-03", "app-1", 30, 100, 54),  # gap=24 < 25 -> below
                make_snap("2026-09-04", "app-1", 30, 100, 55),  # gap=25 >= 25 -> fires
                make_snap("2026-09-05", "app-1", 30, 100, 60),  # gap=30 -> stays above, no refire
                make_snap("2026-09-06", "app-1", 60, 200, 54),  # disk resized: util=30%, gap=24 < 25
                make_snap("2026-09-07", "app-1", 60, 200, 56),  # gap=26 >= 25 -> fires again
            ]
        }
        rules = [{"id": "4", "host": "app-1", "type": "inode_divergence", "min_gap_pct": 25}]
        alerts = evaluate_alerts(snaps, rules)
        self.assertEqual([a.day.isoformat() for a in alerts], ["2026-09-04", "2026-09-07"])


class TestRealWorldDataHandling(unittest.TestCase):
    def test_out_of_order_duplicates_bom_zero_total_and_sorting(self) -> None:
        csv_content = (
            "\ufeffdate,host,used_gb,total_gb,inode_pct\r\n"
            "2026-09-02,srv-a,90,100,10\r\n"
            "\r\n"
            "2026-09-01,srv-a,50,100,10\r\n"
            "2026-09-02,srv-a,92,100,10\r\n"  # duplicate (srv-a, 2026-09-02) overwrites earlier row
            "2026-09-02,srv-bad,10,0,10\r\n"   # zero total_gb must not crash
            "2026-09-02,srv-ignored,99,100,99\r\n"
        )
        rules_data = [
            {"id": "10", "host": "srv-a", "type": "utilization_pct", "threshold_pct": 91},
            {"id": "2", "host": "srv-a", "type": "utilization_pct", "threshold_pct": 85},
            {"id": "11", "host": "srv-bad", "type": "utilization_pct", "threshold_pct": 50},
            {"id": "12", "host": "srv-missing", "type": "utilization_pct", "threshold_pct": 50},
        ]

        with tempfile.TemporaryDirectory() as tmpdir:
            csv_path = Path(tmpdir) / "usage.csv"
            rules_path = Path(tmpdir) / "rules.json"
            csv_path.write_text(csv_content, encoding="utf-8")
            rules_path.write_text(json.dumps(rules_data), encoding="utf-8")

            snaps = load_snapshots(csv_path)
            rules = load_rules(rules_path)
            alerts = evaluate_alerts(snaps, rules)

        self.assertEqual(
            [format_alert(a) for a in alerts],
            [
                "2026-09-02 2 srv-a utilization_pct >= 85%",
                "2026-09-02 10 srv-a utilization_pct >= 91%",
            ],
        )

    def test_no_alerts_prints_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            csv_path = Path(tmpdir) / "empty.csv"
            rules_path = Path(tmpdir) / "rules.json"
            csv_path.write_text("date,host,used_gb,total_gb,inode_pct\n", encoding="utf-8")
            rules_path.write_text("[]", encoding="utf-8")

            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = main([str(csv_path), str(rules_path)])

        self.assertEqual(code, 0)
        self.assertEqual(stdout.getvalue(), "")

    def test_malformed_inputs_exit_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bad_csv = Path(tmpdir) / "bad.csv"
            rules_path = Path(tmpdir) / "rules.json"
            bad_csv.write_text("date,host,used_gb\n2026-09-01,srv-1,10\n", encoding="utf-8")
            rules_path.write_text("[]", encoding="utf-8")

            stderr = io.StringIO()
            with redirect_stderr(stderr):
                code = main([str(bad_csv), str(rules_path)])

        self.assertEqual(code, 1)
        self.assertIn("missing required columns", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
