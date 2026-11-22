"""Watch-silence detection is origin-based, and ring nights fill recovery gaps."""
from __future__ import annotations

import json
import sys
import types
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.sync.pipeline import (  # noqa: E402
    describe_device_silence,
    payload_devices,
    payload_has_watch_data,
    watch_silence,
)
from app.sync.trend_analyzer import (  # noqa: E402
    load_primary_wearable_history,
    overlay_ring_recovery,
)

PIXEL = "raw:com.google.step_count.cumulative:Google:Pixel 10 Pro:c64f62b7:Step Counter"
FITBIT = "raw:com.google.sleep.segment:com.fitbit.FitbitMobile:health_platform"


def _phone_day(steps=12000):
    return {"steps": steps, "sleep_hours": 0.0, "hrv": 0.0, "resting_hr": 0,
            "spo2": 0.0, "via": "google_health", "data_origins": [PIXEL]}


def test_phone_steps_alone_are_not_watch_data():
    assert not payload_has_watch_data(_phone_day())
    assert not payload_has_watch_data(None)


def test_watch_origin_recovery_metric_or_cloud_pull_count():
    assert payload_has_watch_data(dict(_phone_day(), data_origins=[PIXEL, FITBIT]))
    assert payload_has_watch_data(dict(_phone_day(), sleep_hours=6.8))
    assert payload_has_watch_data(dict(_phone_day(), via="fitbit_web_api"))
    assert payload_has_watch_data(dict(_phone_day(), data_origins=["raw:x:Core Devices:Pebble 2"]))


def _write(tmp_path, name, payload):
    (tmp_path / name).write_text(json.dumps(payload))


def test_watch_silence_counts_back_to_last_watch_day(tmp_path):
    cfg = types.SimpleNamespace(data_dir=tmp_path)
    for i, d in enumerate(("2026-09-05", "2026-09-04", "2026-09-03")):
        _write(tmp_path, f"fitbit_{d}.json", _phone_day())
    _write(tmp_path, "fitbit_2026-09-02.json", dict(_phone_day(), sleep_hours=7.1))
    s = watch_silence(cfg, date(2026, 9, 5))
    assert (s["silent_days"], s["last_watch_date"], s["phone_only"]) == (3, "2026-09-02", True)


def test_watch_silence_zero_when_today_has_watch_data(tmp_path):
    cfg = types.SimpleNamespace(data_dir=tmp_path)
    _write(tmp_path, "fitbit_2026-09-05.json", dict(_phone_day(), hrv=22.0))
    s = watch_silence(cfg, date(2026, 9, 5))
    assert s["silent_days"] == 0 and s["last_watch_date"] == "2026-09-05"
    assert s["phone_only"] is False


def test_watch_silence_without_any_files(tmp_path):
    cfg = types.SimpleNamespace(data_dir=tmp_path)
    s = watch_silence(cfg, date(2026, 9, 5), lookback_days=5)
    assert s["silent_days"] == 6 and s["last_watch_date"] is None
    assert s["phone_only"] is False  # nothing arrived at all — not the masked case


def _ring_night():
    return {"sleep_hours": 6.4, "hrv": 19.0, "resting_hr": 61, "readiness_score": 71,
            "deep_sleep_min": 70, "steps": 0, "source": "oura"}


def test_overlay_fills_only_missing_recovery_from_a_real_night():
    m = overlay_ring_recovery(_phone_day(), _ring_night())
    assert m["sleep_hours"] == 6.4 and m["hrv"] == 19.0 and m["resting_hr"] == 61
    assert m["steps"] == 12000  # activity stays the phone/watch's
    assert m["recovery_source"] == "oura"


def test_overlay_ignores_stubs_and_never_overwrites_measured_values():
    stub = {"sleep_hours": 0.0, "hrv": 0.0, "resting_hr": 0, "readiness_score": 0}
    assert overlay_ring_recovery(_phone_day(), stub) == _phone_day()
    assert overlay_ring_recovery(_phone_day(), None) == _phone_day()
    watch = dict(_phone_day(), sleep_hours=7.5)
    m = overlay_ring_recovery(watch, _ring_night())
    assert m["sleep_hours"] == 7.5 and m["hrv"] == 19.0


def test_history_overlays_ring_nights_onto_fitbit_days(tmp_path):
    _write(tmp_path, "fitbit_2026-08-26.json", _phone_day())
    _write(tmp_path, "daily_2026-08-26.json", _ring_night())
    _write(tmp_path, "fitbit_2026-08-27.json", _phone_day())
    _write(tmp_path, "daily_2026-08-27.json", {"sleep_hours": 0.0, "hrv": 0.0})
    h = load_primary_wearable_history(tmp_path, date(2026, 8, 27), num_days=2)
    assert [d["_date"] for d in h] == ["2026-08-26", "2026-08-27"]
    assert h[0]["hrv"] == 19.0 and h[0]["recovery_source"] == "oura"
    assert h[1]["hrv"] == 0.0 and "recovery_source" not in h[1]
    assert h[0]["source"] == "fitbit"


def test_whatsapp_digest_carries_watch_silent_line(monkeypatch, tmp_path):
    from app.sync import whatsapp_sender as ws

    sent = {}
    monkeypatch.setattr(ws, "_run_openclaw_send", lambda msg, target=None, **_: (sent.setdefault("msg", msg), True)[1])
    monkeypatch.setattr(ws, "_completion_footer", lambda cfg: "✅ footer")
    monkeypatch.setattr(ws, "_yesterday_activity_line", lambda cfg, day: "")
    cfg = types.SimpleNamespace(data_dir=tmp_path, email_to="", smtp_host="")
    advice = {
        "date": "2026-09-06", "model": "codex",
        "advice": "1. **Walk** — after lunch\n2. **Nap** — 14:00",
        "context_summary": {"watch_silent_days": 33, "watch_last_date": "2026-08-04",
                            "watch_devices": "Fitbit Air silent 33d · Pebble never"},
    }
    assert ws.send_whatsapp_advice(cfg, advice) is True
    lines = sent["msg"].splitlines()
    assert lines[0].startswith("🩺 Daily Plan — 2026-09-06")
    assert lines[1] == "❗ Key now"
    assert lines[2].startswith("• ⚠️ Fitbit Air silent 33d · Pebble never (phone steps only")
    assert "google_health_api_auth" in lines[2] and "Sync to Health Connect" in lines[2]


def test_whatsapp_digest_partial_silence_does_not_claim_missing_sleep(monkeypatch, tmp_path):
    # 2026-09-26: only the Pebble was quiet; the digest said "no sleep/HRV"
    # above a footer showing the Fitbit Air's sleep 8.6h and HRV 20.
    from app.sync import whatsapp_sender as ws

    sent = {}
    monkeypatch.setattr(ws, "_run_openclaw_send", lambda msg, target=None, **_: (sent.setdefault("msg", msg), True)[1])
    monkeypatch.setattr(ws, "_completion_footer", lambda cfg: "✅ footer")
    monkeypatch.setattr(ws, "_yesterday_activity_line", lambda cfg, day: "")
    cfg = types.SimpleNamespace(data_dir=tmp_path, email_to="", smtp_host="")
    advice = {
        "date": "2026-09-26", "model": "gemini",
        "advice": "1. **Walk** — after lunch",
        "context_summary": {"watch_devices": "Pebble silent 3d"},
    }
    assert ws.send_whatsapp_advice(cfg, advice) is True
    line = sent["msg"].splitlines()[2]
    assert line.startswith("• ℹ️ Pebble silent 3d — the other watch is reporting")
    assert "no sleep/HRV" not in line and "Sync to Health Connect" in line


def test_whatsapp_digest_has_no_watch_line_when_watch_reports(monkeypatch, tmp_path):
    from app.sync import whatsapp_sender as ws

    sent = {}
    monkeypatch.setattr(ws, "_run_openclaw_send", lambda msg, target=None, **_: (sent.setdefault("msg", msg), True)[1])
    monkeypatch.setattr(ws, "_completion_footer", lambda cfg: "✅ footer")
    monkeypatch.setattr(ws, "_yesterday_activity_line", lambda cfg, day: "")
    cfg = types.SimpleNamespace(data_dir=tmp_path, email_to="", smtp_host="")
    ws.send_whatsapp_advice(cfg, {"date": "2026-09-06", "model": "codex", "advice": "1. **Walk**", "context_summary": {}})
    assert "Watch silent" not in sent["msg"]


PEBBLE = "raw:com.google.step_count.delta:coredevices.coreapp:health_platform"


def test_pebble_official_app_package_is_recognised():
    assert payload_devices(dict(_phone_day(), data_origins=[PIXEL, PEBBLE])) == {"pebble"}
    assert payload_devices(dict(_phone_day(), data_origins=[PIXEL, FITBIT, PEBBLE])) == {"fitbit", "pebble"}
    assert payload_devices(dict(_phone_day(), via="fitbit_web_api")) == {"fitbit"}
    assert payload_devices(_phone_day()) == set()
    assert payload_has_watch_data(dict(_phone_day(), data_origins=[PEBBLE]))
    from app.sync.daily_advisor import _device_sources
    assert _device_sources(dict(_phone_day(), data_origins=[PEBBLE, PIXEL])) == "Pebble, Pixel phone sensors"


def test_legacy_file_without_origins_attributes_recovery_to_fitbit():
    legacy = {"steps": 9000, "sleep_hours": 9.4, "hrv": 0.0, "resting_hr": 0}
    assert payload_devices(legacy) == {"fitbit"}
    assert payload_devices({"steps": 9000, "sleep_hours": 0.0}) == set()
    # A modern file with origins but no watch origin stays unattributed.
    assert payload_devices(dict(_phone_day(), sleep_hours=6.0)) == set()


def test_per_device_silence_and_description(tmp_path):
    cfg = types.SimpleNamespace(data_dir=tmp_path)
    _write(tmp_path, "fitbit_2026-09-05.json", dict(_phone_day(), data_origins=[PIXEL, PEBBLE]))
    _write(tmp_path, "fitbit_2026-09-04.json", _phone_day())
    _write(tmp_path, "fitbit_2026-09-03.json", _phone_day())
    _write(tmp_path, "fitbit_2026-09-02.json", _phone_day())
    _write(tmp_path, "fitbit_2026-09-01.json", dict(_phone_day(), data_origins=[PIXEL, FITBIT]))
    s = watch_silence(cfg, date(2026, 9, 5), lookback_days=10)
    assert s["silent_days"] == 0 and s["last_watch_date"] == "2026-09-05"
    assert s["devices"]["pebble"] == {"label": "Pebble", "silent_days": 0, "last_date": "2026-09-05"}
    assert s["devices"]["fitbit"] == {"label": "Fitbit Air", "silent_days": 4, "last_date": "2026-09-01"}
    assert describe_device_silence(s) == "Fitbit Air silent 4d"
    assert describe_device_silence(s, min_days=5) == ""


def test_description_says_never_for_a_device_with_no_history(tmp_path):
    cfg = types.SimpleNamespace(data_dir=tmp_path)
    for d in ("2026-09-05", "2026-09-04", "2026-09-03"):
        _write(tmp_path, f"fitbit_{d}.json", _phone_day())
    s = watch_silence(cfg, date(2026, 9, 5), lookback_days=3)
    assert describe_device_silence(s) == "Fitbit Air never · Pebble never"


def test_banner_is_device_aware(tmp_path):
    from app.sync.pipeline import watch_banner

    cfg = types.SimpleNamespace(data_dir=tmp_path, server_url="http://192.168.1.35:8000")
    both = {"silent_days": 0, "last_watch_date": "2026-09-11", "devices": {
        "fitbit": {"label": "Fitbit Air", "silent_days": 0, "last_date": "2026-09-11"},
        "pebble": {"label": "Pebble", "silent_days": 0, "last_date": "2026-09-11"}}}
    assert watch_banner(cfg, both) == ""

    pebble_only_silent = {"silent_days": 0, "last_watch_date": "2026-09-11", "devices": {
        "fitbit": {"label": "Fitbit Air", "silent_days": 0, "last_date": "2026-09-11"},
        "pebble": {"label": "Pebble", "silent_days": 5, "last_date": "2026-09-06"}}}
    b = watch_banner(cfg, pebble_only_silent)
    assert b.startswith("ℹ️ Pebble silent 5d — the other watch is reporting normally.")
    assert "missing, not low" not in b and "Pebble: open the Pebble app" in b
    assert "google-health" not in b  # the Fitbit fix is not offered for a Pebble gap

    fitbit_only_silent = {"silent_days": 0, "last_watch_date": "2026-09-11", "devices": {
        "fitbit": {"label": "Fitbit Air", "silent_days": 4, "last_date": "2026-09-07"},
        "pebble": {"label": "Pebble", "silent_days": 0, "last_date": "2026-09-11"}}}
    b = watch_banner(cfg, fitbit_only_silent)
    assert b.startswith("ℹ️ Fitbit Air silent 4d — the other watch is reporting normally.")
    assert "missing, not low" not in b and "/auth/google-health" in b

    none = {"silent_days": 33, "last_watch_date": "2026-08-04", "devices": {
        "fitbit": {"label": "Fitbit Air", "silent_days": 33, "last_date": "2026-08-04"},
        "pebble": {"label": "Pebble", "silent_days": 61, "last_date": None}}}
    b = watch_banner(cfg, none)
    assert b.startswith("### ⚠️ Watch not syncing — Fitbit Air silent 33d · Pebble never (last watch data 2026-08-04)")
    assert "missing, not low" in b and "http://192.168.1.35:8000/auth/google-health" in b and "Pebble:" in b
