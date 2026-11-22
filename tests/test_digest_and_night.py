"""The short morning digest, and nights that are still running at 07:40."""
from __future__ import annotations

import json
import sys
import types
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.sync import anomaly_detector, anomaly_research, telegram_bot, trend_analyzer  # noqa: E402
from app.sync import whatsapp_sender as ws  # noqa: E402

PLAN = """## Daily Health Plan — 2026-11-22

### Top 3 for today

1. **Take an easy walk** [Easy] | Goal: Energy | Category: Movement
   **When:** 12:30–12:38 PM, Paris time.
   **Steps:**
   a) Walk on level ground for 6 minutes.
   **Why:** Short bouts count ([WHO 2020](https://www.who.int/x)).

2. **Dim the bedroom** [Easy] | Goal: Both | Category: Sleep
   **When:** 10:55–11:00 PM.
   **Steps:**
   a) Switch off overhead lights.

3. **Book the repeat spermogram** [Easy] | Goal: Fertility | Category: Care
   **When:** 10:00 AM
   **Steps:**
   a) Call the lab.
"""


def _cfg(tmp_path):
    return types.SimpleNamespace(data_dir=tmp_path, timezone=None, email_to="", smtp_host="")


def _night(tmp_path, day: date, hours: float, end: datetime, **extra):
    start = end - timedelta(hours=hours)
    payload = {
        "date": day.isoformat(), "sleep_hours": hours, "deep_sleep_min": 60, "rem_sleep_min": 80,
        "sleep_source": "fitbit", "source": "fitbit", "hrv": 20, "resting_hr": 66, "steps": 9000,
        "sleep_start": start.strftime("%Y-%m-%dT%H:%M:%SZ"), "sleep_end": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    payload.update(extra)
    (tmp_path / f"fitbit_{day.isoformat()}.json").write_text(json.dumps(payload))


# ── Unfinished nights ───────────────────────────────────────────────────

def test_night_that_ended_two_hours_ago_may_still_be_running():
    now = datetime(2026, 11, 20, 6, 41, tzinfo=timezone.utc)
    partial = {"sleep_hours": 4.82, "sleep_end": "2026-11-20T04:49:00Z"}
    assert trend_analyzer.night_is_unfinished(partial, now)
    # the same record read the next morning is a finished night
    assert not trend_analyzer.night_is_unfinished(partial, now + timedelta(days=1))
    assert not trend_analyzer.night_is_unfinished({"sleep_hours": 0, "sleep_end": None}, now)


def test_unfinished_night_keeps_its_partial_total_but_is_not_judged():
    now = datetime(2026, 11, 20, 6, 41, tzinfo=timezone.utc)
    rec = {"sleep_hours": 4.82, "deep_sleep_min": 40, "hrv": 21, "sleep_end": "2026-11-20T04:49:00Z"}
    trend_analyzer.hold_unfinished_night(rec, now)
    assert rec["sleep_hours"] == 0 and rec["deep_sleep_min"] == 0
    assert rec["provisional_sleep_hours"] == 4.82 and rec["sleep_provisional"] is True
    assert rec["hrv"] == 21


def test_half_synced_night_raises_no_short_night_alert(tmp_path):
    today = datetime.now(timezone.utc).date()
    now = datetime.now(timezone.utc)
    for back in range(1, 15):
        d = today - timedelta(days=back)
        _night(tmp_path, d, 7.2, datetime(d.year, d.month, d.day, 6, 30, tzinfo=timezone.utc))
    cfg = _cfg(tmp_path)

    _night(tmp_path, today, 4.5, now - timedelta(hours=2))       # watch synced mid-sleep
    assert not [a for a in anomaly_detector.find_anomalies(cfg, today) if a["key"].startswith("sleep")]

    _night(tmp_path, today, 4.5, now - timedelta(hours=5))       # he really got up early
    assert [a["key"] for a in anomaly_detector.find_anomalies(cfg, today) if a["key"].startswith("sleep")] == ["sleep_short"]


def test_second_pass_alerts_only_on_what_was_not_alerted(monkeypatch, tmp_path):
    cfg, day = _cfg(tmp_path), date(2026, 11, 20)
    sent = []
    monkeypatch.setattr(ws, "_run_openclaw_send", lambda msg, **_: (sent.append(msg), True)[1])
    found = [{"key": "hrv_drift", "severity": "alert", "message": "HRV down", "research": {}}]

    def build(config, today):
        review = {"date": today.isoformat(), "anomalies": [dict(a) for a in found]}
        anomaly_research._path(config, today).write_text(json.dumps(review))
        return review

    monkeypatch.setattr(anomaly_research, "build_anomaly_review", build)
    anomaly_research.run_anomaly_review(cfg, day)                  # 07:41
    found.append({"key": "sleep_short", "severity": "alert", "message": "Sleep 4.6 h", "research": {}})
    review = anomaly_research.run_anomaly_review(cfg, day)         # 10:30, night now complete
    assert len(sent) == 2
    assert "HRV down" in sent[0] and "HRV down" not in sent[1] and "Sleep 4.6 h" in sent[1]
    assert review["alerted_keys"] == ["hrv_drift", "sleep_short"]
    anomaly_research.run_anomaly_review(cfg, day)                  # a third pass stays quiet
    assert len(sent) == 2


# ── The digest ──────────────────────────────────────────────────────────

def _digest(monkeypatch, tmp_path, overdue=None, anomalies=None):
    sent = {}
    monkeypatch.setattr(ws, "_run_openclaw_send", lambda msg, **kw: (sent.update(msg=msg, kw=kw), True)[1])
    monkeypatch.setattr(ws, "_yesterday_activity_line", lambda cfg, day: "⌚ Yesterday: 16,072 steps · sleep 7.6h (watch)")
    monkeypatch.setattr(ws, "_completion_footer", lambda cfg: "✅ footer")
    from app.sync import biomarker_dashboard, checkup_schedule

    monkeypatch.setattr(checkup_schedule, "overdue_lab_visits", lambda cfg, today=None: overdue or [])
    monkeypatch.setattr(anomaly_research, "digest_lines", lambda cfg, day: anomalies or [])
    monkeypatch.setattr(biomarker_dashboard, "render_whatsapp_summary", lambda cfg, **_: "📊 Labs: 4 out of range · 12 in range")
    assert ws.send_whatsapp_advice(_cfg(tmp_path), {"date": "2026-11-22", "model": "m", "advice": PLAN})
    return sent["msg"].splitlines()


def test_digest_is_short_with_what_cannot_wait_first(monkeypatch, tmp_path):
    lines = _digest(
        monkeypatch, tmp_path,
        overdue=[
            {"key": "dental", "name": "Dental cleaning", "category": "dental", "days_overdue": 162},
            {"key": "sperm_analysis", "name": "Sperm analysis (motility + morphology + count)",
             "category": "fertility", "days_overdue": 14},
        ],
        anomalies=["📈 Resting HR up 4 bpm week-over-week → Take a rest day"],
    )
    assert lines[:4] == [
        "🩺 Daily Plan — 2026-11-22",
        "❗ Key now",
        "• 📈 Resting HR up 4 bpm week-over-week → Take a rest day",
        "• 🧪 Overdue: Sperm analysis (14 d) and 1 other check-up — book one lab visit",
    ]
    assert lines[4:8] == [
        "Top 3 today",
        "⚡ 1. Take an easy walk — 12:30–12:38 PM",
        "⚡🌱 2. Dim the bedroom — 10:55–11:00 PM",
        "🌱 3. Book the repeat spermogram — 10:00 AM",
    ]
    assert lines[8] == "📊 Labs: 4 out of range · 12 in range"
    assert len(lines) <= 11
    text = "\n".join(lines)
    assert "Recent papers" not in text and "↳" not in text and "" not in lines


def test_unremarkable_day_has_no_key_block(monkeypatch, tmp_path):
    lines = _digest(monkeypatch, tmp_path)
    assert lines[1] == "Top 3 today" and "❗ Key now" not in lines


def test_plan_command_returns_the_full_plan_as_plain_text(tmp_path):
    cfg, day = _cfg(tmp_path), date(2026, 11, 22)
    assert "No plan stored" in telegram_bot.plan_messages(cfg, day)[0]
    (tmp_path / "advisor").mkdir()
    (tmp_path / "advisor" / "daily_advice_2026-11-22.json").write_text(json.dumps({"advice": PLAN}))
    parts = telegram_bot.plan_messages(cfg, day)
    text = "\n".join(parts)
    assert "Walk on level ground for 6 minutes" in text and "WHO 2020" in text
    assert "**" not in text and "https://" not in text and "###" not in text
    assert all(len(p) <= 4000 for p in parts)
