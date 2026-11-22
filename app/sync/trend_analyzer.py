"""7-day trend analysis for the primary wearable (Fitbit Air)."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


def load_oura_history(
    data_dir: Path, day: date, num_days: int = 7
) -> List[Dict[str, Any]]:
    """Load the last N days of Oura daily payloads from JSON files.

    Returns list sorted by date ascending (oldest first).
    """
    history = []
    for i in range(num_days):
        d = day - timedelta(days=i)
        path = data_dir / f"daily_{d.isoformat()}.json"
        if path.exists():
            try:
                payload = json.loads(path.read_text())
                payload["_date"] = d.isoformat()
                history.append(payload)
            except (json.JSONDecodeError, OSError):
                continue
    history.reverse()  # oldest first
    return history


def load_fitbit_history(
    data_dir: Path, day: date, num_days: int = 7
) -> List[Dict[str, Any]]:
    """Load Fitbit Air history from canonical fitbit_<date>.json files."""
    history = []
    for i in range(num_days):
        d = day - timedelta(days=i)
        path = data_dir / f"fitbit_{d.isoformat()}.json"
        if path.exists():
            try:
                payload = json.loads(path.read_text())
                payload["_date"] = d.isoformat()
                history.append(payload)
            except (json.JSONDecodeError, OSError):
                continue
    history.reverse()
    return history


def load_primary_wearable_history(
    data_dir: Path, day: date, num_days: int = 7
) -> List[Dict[str, Any]]:
    """Load a continuous history while migrating from Oura to Fitbit Air.

    Fitbit is authoritative whenever a Fitbit payload exists for a date. Older
    Oura payloads remain readable as a historical fallback; they are never
    overwritten or deleted by the migration.
    """
    history = []
    for i in range(num_days):
        d = day - timedelta(days=i)
        fitbit_path = data_dir / f"fitbit_{d.isoformat()}.json"
        oura_path = data_dir / f"daily_{d.isoformat()}.json"
        path = fitbit_path if fitbit_path.exists() else oura_path
        if not path.exists():
            continue
        try:
            payload = json.loads(path.read_text())
            payload["_date"] = d.isoformat()
            payload.setdefault("source", "fitbit" if path == fitbit_path else "oura")
            _drop_fallback_stages(payload)
            hold_unfinished_night(payload)
            if path == fitbit_path and oura_path.exists():
                try:
                    payload = overlay_ring_recovery(
                        payload, json.loads(oura_path.read_text())
                    )
                except (json.JSONDecodeError, OSError):
                    pass
            history.append(payload)
        except (json.JSONDecodeError, OSError):
            continue
    history.reverse()
    return history


# Sleep-stage minutes from a non-Air night (the Pebble via Health Connect)
# are not comparable: 2026-10-06..10 read 131–262 min deep with 0 REM, and
# the 10-16 plan called a normal 71 min deep "declining" against that
# inflated average. Keep the night's total, drop its stages.
_STAGE_KEYS = ("deep_sleep_min", "rem_sleep_min", "light_sleep_min")


def _drop_fallback_stages(payload: Dict[str, Any]) -> None:
    src = payload.get("sleep_source")
    if src and src != "fitbit":
        for key in _STAGE_KEYS:
            payload.pop(key, None)


# The 07:40 sync usually lands while he is still asleep (nights run to about
# 07:45-08:30 Paris), so the watch has only uploaded the first hours: on
# 2026-11-14, -15 and -20 a 7.3 h, 7.8 h and 6.5 h night read as 4.5 h, 4.2 h
# and 4.8 h, a "short night" alert went out each time and the 11-15 plan
# warned about "driving after only 4.2 hours of sleep". A night whose last
# recorded minute is this recent is not a finished night.
UNFINISHED_NIGHT_HOURS = 3.0
_NIGHT_KEYS = ("sleep_hours", "deep_sleep_min", "rem_sleep_min", "light_sleep_min", "efficiency")


def night_is_unfinished(payload: Dict[str, Any], now: Optional[datetime] = None) -> bool:
    """True when the record's sleep ended so recently it may still be running."""
    raw = payload.get("sleep_end")
    if not raw or not payload.get("sleep_hours"):
        return False
    try:
        end = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return False
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    age_h = ((now or datetime.now(timezone.utc)) - end).total_seconds() / 3600
    return -1.0 <= age_h < UNFINISHED_NIGHT_HOURS


def hold_unfinished_night(payload: Dict[str, Any], now: Optional[datetime] = None) -> None:
    """Blank the sleep totals of a night that may still be in progress.

    The partial figure is kept under ``provisional_sleep_hours`` for display;
    everything that judges the night (anomalies, averages, the plan) sees "not
    measured yet", which it already handles.
    """
    if not night_is_unfinished(payload, now):
        return
    payload["provisional_sleep_hours"] = payload.get("sleep_hours")
    payload["sleep_provisional"] = True
    for key in _NIGHT_KEYS:
        if key in payload:
            payload[key] = 0


# Recovery metrics the Oura ring measures and the phone relay never delivers.
_RING_RECOVERY_KEYS = (
    "sleep_hours", "sleep_quality", "deep_sleep_min", "rem_sleep_min",
    "light_sleep_min", "efficiency", "hrv", "resting_hr", "avg_hr",
    "avg_breath", "readiness_score", "temp_deviation", "spo2",
)


def _ring_reported(oura: Dict[str, Any]) -> bool:
    """Same rule as pipeline.oura_data_is_fresh, kept local to avoid a cycle."""
    signals = 0
    for key in ("sleep_hours", "hrv", "readiness_score", "resting_hr", "sleep_quality"):
        try:
            if float(oura.get(key) or 0) > 0:
                signals += 1
        except (TypeError, ValueError):
            continue
    return signals >= 2


def overlay_ring_recovery(
    fitbit: Dict[str, Any], oura: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    """Fill a Fitbit-file day's missing recovery metrics from a real ring night.

    The Fitbit file wins whenever it exists, so the sporadic Oura nights the
    Sunday sweep captures (real sleep, HRV, RHR) never reached the advisor,
    anomaly detector, retro or brief — the 2026-08-30 brief said "No recovery
    data" while holding five ring nights. Only fills keys the Fitbit payload
    left at 0/None, only from a night that actually passed the ring's
    freshness rule, and stamps ``recovery_source="oura"`` so renderers can
    say where the sleep came from. Activity stays the watch/phone's.
    """
    if not oura or not _ring_reported(oura):
        return fitbit
    merged = dict(fitbit)
    filled = False
    for key in _RING_RECOVERY_KEYS:
        value = oura.get(key)
        if value in (None, 0, 0.0):
            continue
        if merged.get(key) in (None, 0, 0.0):
            merged[key] = value
            filled = True
    if filled:
        merged["recovery_source"] = "oura"
    return merged


# Activity totals that keep accumulating until midnight. At the 08:00 run the
# running day's file holds a few hundred steps, which is not a day's worth.
_RUNNING_TOTAL_KEYS = ("steps", "active_minutes", "active_calories", "calories")


def settle_running_day(
    history: List[Dict[str, Any]], running_day: str
) -> List[Dict[str, Any]]:
    """Drop the running day's activity totals before averaging or trending.

    2026-09-27's plan read "today 520 vs a 7-day average of 10,662.9" as "steps
    are the one clear declining pattern" and built its backup action on it:
    the 520 were the steps taken before 08:00, averaged in as a full day and
    counted in the "recent 3 days" of the trend. Sleep and recovery for the
    running day are last night's and complete, so they stay.
    """
    settled = []
    for day_data in history:
        if day_data.get("_date") == running_day:
            day_data = {
                k: v for k, v in day_data.items() if k not in _RUNNING_TOTAL_KEYS
            }
        settled.append(day_data)
    return settled


_METRIC_KEYS = [
    ("hrv", "avg_hrv"),
    ("resting_hr", "avg_resting_hr"),
    ("sleep_hours", "avg_sleep_hours"),
    ("sleep_quality", "avg_sleep_quality"),
    ("deep_sleep_min", "avg_deep_sleep_min"),
    ("rem_sleep_min", "avg_rem_sleep_min"),
    ("steps", "avg_steps"),
    ("readiness_score", "avg_readiness"),
    ("active_minutes", "avg_active_minutes"),
]


def compute_rolling_averages(history: List[Dict[str, Any]]) -> Dict[str, float]:
    """Compute 7-day rolling averages for key metrics.

    Skips days where the metric is zero or missing.
    """
    averages: Dict[str, float] = {}
    for src_key, avg_key in _METRIC_KEYS:
        values = []
        for day_data in history:
            val = day_data.get(src_key)
            if val is not None and val != 0:
                try:
                    values.append(float(val))
                except (TypeError, ValueError):
                    continue
        if values:
            averages[avg_key] = sum(values) / len(values)
    return averages


def compute_metric_trends(history: List[Dict[str, Any]]) -> Dict[str, str]:
    """Compare recent 3 days vs previous 4 days for each metric.

    Returns dict: {"hrv": "improving", "sleep_quality": "declining", ...}
    For metrics where higher is better (hrv, sleep, steps, readiness):
      recent > old → improving
    For resting_hr: lower is better (inverted).
    """
    if len(history) < 4:
        return {}

    inverted = {"resting_hr"}  # lower is better
    trends: Dict[str, str] = {}

    for src_key, _ in _METRIC_KEYS:
        old_vals = []
        recent_vals = []
        split = max(len(history) - 3, 1)

        for day_data in history[:split]:
            val = day_data.get(src_key)
            if val is not None and val != 0:
                try:
                    old_vals.append(float(val))
                except (TypeError, ValueError):
                    continue

        for day_data in history[split:]:
            val = day_data.get(src_key)
            if val is not None and val != 0:
                try:
                    recent_vals.append(float(val))
                except (TypeError, ValueError):
                    continue

        if not old_vals or not recent_vals:
            continue

        old_avg = sum(old_vals) / len(old_vals)
        recent_avg = sum(recent_vals) / len(recent_vals)

        if old_avg == 0:
            trends[src_key] = "stable"
            continue

        pct_change = (recent_avg - old_avg) / abs(old_avg)

        if src_key in inverted:
            pct_change = -pct_change  # invert so lower HR = improving

        if pct_change > 0.05:
            trends[src_key] = "improving"
        elif pct_change < -0.05:
            trends[src_key] = "declining"
        else:
            trends[src_key] = "stable"

    return trends


def format_trend_section(
    averages: Dict[str, float],
    trends: Dict[str, str],
    today_data: Optional[Dict[str, Any]],
    history: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """Format a markdown section for the AI prompt showing 7-day context."""
    if not averages:
        return ""

    lines = ["## 7-Day Metric Trends"]

    display = [
        ("hrv", "avg_hrv", "HRV", "ms"),
        ("resting_hr", "avg_resting_hr", "Resting HR", "bpm"),
        ("sleep_hours", "avg_sleep_hours", "Sleep", "hrs"),
        ("deep_sleep_min", "avg_deep_sleep_min", "Deep Sleep", "min"),
        ("rem_sleep_min", "avg_rem_sleep_min", "REM Sleep", "min"),
        ("steps", "avg_steps", "Steps", ""),
        ("readiness_score", "avg_readiness", "Readiness", "/100"),
        ("sleep_quality", "avg_sleep_quality", "Sleep Score", "/100"),
    ]

    unmeasured = False
    for src_key, avg_key, label, unit in display:
        avg_val = averages.get(avg_key)
        if avg_val is None:
            continue
        raw_today = today_data.get(src_key) if today_data else None
        trend_dir = trends.get(src_key, "N/A")
        # A missing metric arrives here as 0. Printing "today 0.0 hrs" tells the
        # model the user slept zero hours, when in truth the 07:40 sync ran
        # before the phone uploaded the night. The averages and trend directions
        # already skip zeros; only this line was still asserting them.
        if raw_today in (None, "", 0, 0.0):
            unmeasured = True
            today_str = "today not yet measured"
        elif src_key in _RUNNING_TOTAL_KEYS:
            # Not comparable with the average, which only holds complete days.
            if today_data.get("activity_is_previous_day"):
                today_str = f"yesterday {raw_today} {unit}".rstrip()
            else:
                today_str = (
                    f"so far today {raw_today} {unit}".rstrip()
                    + " (day in progress, not a low day)"
                )
        else:
            today_str = f"today {raw_today} {unit}".rstrip()
        lines.append(
            f"- {label}: {today_str}, 7-day avg {avg_val:.1f} {unit} ({trend_dir})"
        )

    if unmeasured:
        lines.append(
            "(\"not yet measured\" = no reading had synced when this ran — "
            "it is an absent value, NOT a zero reading. The 7-day average and "
            "trend for that metric exclude unmeasured days.)"
        )

    # Mixed instruments: when the Fitbit Air is silent the night comes from
    # the Pebble — a different instrument. A sleep "trend" across both is partly
    # a change of device, not of sleep — say so.
    recent = (history or [])[-7:] if history else []
    fallback = [h for h in recent if (h.get("sleep_hours") or 0)
                and (h.get("sleep_source") or "fitbit") != "fitbit"]
    if fallback:
        lines.append(
            f"(Sleep caveat: {len(fallback)} of the last {len(recent)} nights are "
            "Pebble estimates (Fitbit Air silent): a different instrument, with no "
            "HRV / resting HR. Do not read a change in average sleep across the "
            "switch as a real change.)"
        )

    return "\n".join(lines)
