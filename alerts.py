"""CLI tool for evaluating server disk and inode capacity exhaustion alerts."""

from __future__ import annotations

import argparse
import csv
import json
import sys
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

REQUIRED_CSV_COLUMNS = ("date", "host", "used_gb", "total_gb", "inode_pct")


@dataclass(frozen=True)
class Snapshot:
    """Single daily disk and inode telemetry snapshot for one host."""

    day: date
    host: str
    used_gb: Decimal
    total_gb: Decimal
    inode_pct: Decimal


@dataclass(frozen=True)
class Alert:
    """A triggered alert event for a host on a specific day."""

    day: date
    rule_id: str
    host: str
    message: str


def _parse_decimal(raw: str, field_name: str) -> Decimal:
    text = raw.strip()
    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid numeric value for {field_name}: {raw!r}") from exc
    if not value.is_finite():
        raise ValueError(f"Non-finite value for {field_name}: {raw!r}")
    return value


def _fmt_num(value: Decimal) -> str:
    normalized = value.normalize()
    if normalized == normalized.to_integral_value():
        return str(int(normalized))
    return format(normalized, "f")


def _rule_sort_key(rule_id: str) -> tuple[int, int, str]:
    if rule_id.isdigit():
        return (0, int(rule_id), rule_id)
    return (1, 0, rule_id)


def load_snapshots(csv_path: str | Path) -> dict[str, list[Snapshot]]:
    """Load daily snapshots from CSV, deduplicate per (host, date), and sort by date."""
    path = Path(csv_path)
    by_host_and_day: dict[str, dict[date, Snapshot]] = {}

    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            return {}

        headers = {name.strip() for name in reader.fieldnames if name is not None}
        missing = [col for col in REQUIRED_CSV_COLUMNS if col not in headers]
        if missing:
            raise ValueError(f"CSV missing required columns: {', '.join(missing)}")

        for line_num, raw_row in enumerate(reader, start=2):
            row = {k.strip(): (v or "").strip() for k, v in raw_row.items() if k is not None}
            if not any(row.values()):
                continue

            host = row["host"]
            if not host:
                raise ValueError(f"Row {line_num}: missing host")

            try:
                day = date.fromisoformat(row["date"])
            except ValueError as exc:
                raise ValueError(f"Row {line_num}: invalid date {row['date']!r}") from exc

            used_gb = _parse_decimal(row["used_gb"], "used_gb")
            total_gb = _parse_decimal(row["total_gb"], "total_gb")
            inode_pct = _parse_decimal(row["inode_pct"], "inode_pct")

            snapshot = Snapshot(
                day=day,
                host=host,
                used_gb=used_gb,
                total_gb=total_gb,
                inode_pct=inode_pct,
            )
            by_host_and_day.setdefault(host, {})[day] = snapshot

    return {
        host: [day_map[d] for d in sorted(day_map)]
        for host, day_map in by_host_and_day.items()
    }


def load_rules(json_path: str | Path) -> list[dict[str, Any]]:
    """Load and validate rule definitions from a JSON file."""
    path = Path(json_path)
    with path.open("r", encoding="utf-8-sig") as handle:
        data = json.load(handle)

    if not isinstance(data, list):
        raise ValueError("Rules file must contain a JSON array of rule objects")

    for idx, rule in enumerate(data):
        if not isinstance(rule, dict):
            raise ValueError(f"Rule at index {idx} must be a JSON object")
        for key in ("id", "host", "type"):
            if key not in rule or str(rule[key]).strip() == "":
                raise ValueError(f"Rule at index {idx} missing required field {key!r}")
        rule_type = rule["type"]
        if rule_type not in RULE_EVALUATORS:
            raise ValueError(f"Rule {rule['id']!r} has unknown type {rule_type!r}")

    return data


def _disk_util_pct(snapshot: Snapshot) -> Decimal | None:
    if snapshot.total_gb <= 0:
        return None
    return (snapshot.used_gb * Decimal("100")) / snapshot.total_gb


def eval_utilization_pct(snapshots: list[Snapshot], rule: dict[str, Any]) -> list[Alert]:
    """Fire when disk utilization >= threshold_pct; re-arm strictly below threshold - hysteresis."""
    rule_id = str(rule["id"])
    threshold = _parse_decimal(str(rule["threshold_pct"]), "threshold_pct")
    hysteresis = _parse_decimal(str(rule.get("hysteresis_pct", 0)), "hysteresis_pct")
    if hysteresis < 0:
        raise ValueError(f"Rule {rule_id!r}: hysteresis_pct must be >= 0")

    reset_below = threshold - hysteresis
    alerts: list[Alert] = []
    active = False

    for snap in snapshots:
        util = _disk_util_pct(snap)
        if util is None:
            continue
        if not active:
            if util >= threshold:
                alerts.append(
                    Alert(
                        day=snap.day,
                        rule_id=rule_id,
                        host=snap.host,
                        message=f"utilization_pct >= {_fmt_num(threshold)}%",
                    )
                )
                active = True
        elif util < reset_below:
            active = False

    return alerts


def eval_daily_growth_gb(snapshots: list[Snapshot], rule: dict[str, Any]) -> list[Alert]:
    """Fire on the first day daily GB increase >= min_delta_gb for streak_days consecutive days."""
    rule_id = str(rule["id"])
    min_delta = _parse_decimal(str(rule["min_delta_gb"]), "min_delta_gb")
    streak_days = int(rule["streak_days"])
    if streak_days < 1:
        raise ValueError(f"Rule {rule_id!r}: streak_days must be >= 1")

    alerts: list[Alert] = []
    streak = 0
    was_active = False

    for i in range(1, len(snapshots)):
        prev_snap = snapshots[i - 1]
        curr_snap = snapshots[i]
        gap_days = (curr_snap.day - prev_snap.day).days

        if gap_days != 1:
            # Missing day breaks a consecutive-day growth streak.
            streak = 0
            was_active = False
            continue

        delta_gb = curr_snap.used_gb - prev_snap.used_gb
        if delta_gb >= min_delta:
            streak += 1
        else:
            streak = 0

        is_active = streak >= streak_days
        if is_active and not was_active:
            alerts.append(
                Alert(
                    day=curr_snap.day,
                    rule_id=rule_id,
                    host=curr_snap.host,
                    message=f"daily_growth_gb >= {_fmt_num(min_delta)}GB ({streak_days}d)",
                )
            )
        was_active = is_active

    return alerts


def eval_days_to_full(snapshots: list[Snapshot], rule: dict[str, Any]) -> list[Alert]:
    """Fire on the first day remaining_gb / avg_daily_growth <= max_days_left over lookback transitions."""
    rule_id = str(rule["id"])
    lookback_days = int(rule["lookback_days"])
    max_days_left = _parse_decimal(str(rule["max_days_left"]), "max_days_left")
    if lookback_days < 1:
        raise ValueError(f"Rule {rule_id!r}: lookback_days must be >= 1")

    alerts: list[Alert] = []
    active = False

    for i in range(lookback_days, len(snapshots)):
        window_start = snapshots[i - lookback_days]
        curr_snap = snapshots[i]
        elapsed_days = (curr_snap.day - window_start.day).days
        if elapsed_days <= 0:
            active = False
            continue

        avg_daily_growth = (curr_snap.used_gb - window_start.used_gb) / Decimal(elapsed_days)
        if avg_daily_growth <= 0:
            active = False
            continue

        if curr_snap.total_gb <= 0:
            continue

        remaining_gb = curr_snap.total_gb - curr_snap.used_gb
        days_left = remaining_gb / avg_daily_growth

        if days_left <= max_days_left:
            if not active:
                alerts.append(
                    Alert(
                        day=curr_snap.day,
                        rule_id=rule_id,
                        host=curr_snap.host,
                        message=f"days_to_full <= {_fmt_num(max_days_left)}d ({lookback_days}d)",
                    )
                )
                active = True
        else:
            active = False

    return alerts


def eval_inode_divergence(snapshots: list[Snapshot], rule: dict[str, Any]) -> list[Alert]:
    """Fire on the first day (inode_pct - disk_util_pct) >= min_gap_pct after being below it."""
    rule_id = str(rule["id"])
    min_gap = _parse_decimal(str(rule["min_gap_pct"]), "min_gap_pct")

    alerts: list[Alert] = []
    prev_gap: Decimal | None = None

    for snap in snapshots:
        util = _disk_util_pct(snap)
        if util is None:
            prev_gap = None
            continue

        gap = snap.inode_pct - util
        if prev_gap is not None and prev_gap < min_gap and gap >= min_gap:
            alerts.append(
                Alert(
                    day=snap.day,
                    rule_id=rule_id,
                    host=snap.host,
                    message=f"inode_divergence >= {_fmt_num(min_gap)}%",
                )
            )
        prev_gap = gap

    return alerts


RULE_EVALUATORS: dict[str, Callable[[list[Snapshot], dict[str, Any]], list[Alert]]] = {
    "utilization_pct": eval_utilization_pct,
    "daily_growth_gb": eval_daily_growth_gb,
    "days_to_full": eval_days_to_full,
    "inode_divergence": eval_inode_divergence,
}


def evaluate_alerts(
    snapshots_by_host: dict[str, list[Snapshot]],
    rules: list[dict[str, Any]],
) -> list[Alert]:
    """Evaluate all rules across loaded snapshots and sort alerts by date then rule id."""
    alerts: list[Alert] = []
    for rule in rules:
        evaluator = RULE_EVALUATORS[rule["type"]]
        host_snapshots = snapshots_by_host.get(str(rule["host"]), [])
        alerts.extend(evaluator(host_snapshots, rule))

    alerts.sort(key=lambda alert: (alert.day, _rule_sort_key(alert.rule_id)))
    return alerts


def format_alert(alert: Alert) -> str:
    """Format a single alert line for CLI output."""
    return f"{alert.day.isoformat()} {alert.rule_id} {alert.host} {alert.message}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Evaluate daily server disk and inode usage alerts."
    )
    parser.add_argument("disk_usage_csv", help="Path to the daily disk usage CSV file.")
    parser.add_argument("rules_json", help="Path to the alert rules JSON file.")
    args = parser.parse_args(argv)

    try:
        snapshots_by_host = load_snapshots(args.disk_usage_csv)
        rules = load_rules(args.rules_json)
        alerts = evaluate_alerts(snapshots_by_host, rules)
    except (OSError, ValueError, json.JSONDecodeError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    for alert in alerts:
        print(format_alert(alert))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
