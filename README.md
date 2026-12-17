# Disk & Inode Capacity Alerts CLI

Command-line tool that evaluates capacity exhaustion rules against daily server disk/inode CSV snapshots.

## Requirements & How to Run

- **Requirements:** Python 3.10+ (standard library only; nothing to install).
- **Run CLI:**
  ```bash
  python alerts.py disk_usage.csv rules.json
  ```
- **Run Tests:**
  ```bash
  python -m unittest discover -v
  ```

## Rules & Real-Data Design Decisions

- **Chronological ordering & duplicates:** CSV rows may arrive out of order; snapshots are grouped by `host`, deduplicated per `(host, date)` (keeping the latest row), and sorted by date.
- **Exact decimal arithmetic:** Uses `decimal.Decimal` so percentages like `57 / 100 * 100` do not suffer IEEE-754 underflow (`56.99999999999999 < 57`).
- **Missing days:** In `daily_growth_gb`, a date gap (`> 1` day) breaks a consecutive-day growth streak instead of treating a multi-day jump as single-day growth. In `days_to_full`, average daily growth divides total delta across the `lookback_days` transitions by actual elapsed calendar days.
- **Invalid capacity rows:** Rows with `total_gb <= 0` are skipped by percentage/capacity checks rather than crashing with `ZeroDivisionError`.

## AI Assistant Usage & Verification Notes

- **How the assistant was used:** Provided the build brief and asked it to scaffold `alerts.py`, sample `disk_usage.csv` / `rules.json`, and `unittest` cases in `tests/test_alerts.py`.
- **What needed correction / verification:**
  1. `days_to_full` initially risked firing before `lookback_days` transitions existed (e.g., on `2026-09-03` with only 2 transitions); verified against the brief's output and enforced requiring at least `lookback_days` transitions.
  2. `total_gb <= 0` in `days_to_full` would produce negative `remaining_gb` and trigger false alerts; added a guard to skip non-positive `total_gb`.
  3. Test discovery failed initially without `tests/__init__.py` when run from the project root; added `tests/__init__.py` so `python -m unittest discover` works from a clean checkout.
