"""The digest stays short: daily-changing content daily, static content collapsed."""
from __future__ import annotations

import json
import sys
import types
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.sync import biomarker_dashboard as bd  # noqa: E402
from app.sync import device_dashboard as dd  # noqa: E402
from app.sync.email_sender import _markdown_to_html  # noqa: E402

PLAN = """## Daily Health Plan — 2026-11-22

### Top 3 for today

1. **Walk** [Easy] | Goal: Energy
   **When:** 12:30 PM
   **Why:** short bouts count ([WHO 2020](https://www.who.int/x)). *Artificial Light* review.
   *Quick alt (2 min):* stroll.

2. **Dim bedroom**

### What to avoid today
- Sauna
"""


def test_markdown_renders_links_italics_numbers_and_no_padding():
    html = _markdown_to_html(PLAN, drop_title=True)
    assert "Daily Health Plan" not in html                    # header already says it
    assert '<a href="https://www.who.int/x"' in html and "](http" not in html
    assert "<em>Quick alt (2 min):</em>" in html and "*Quick" not in html
    assert '<li value="1"' in html and '<li value="2"' in html
    assert "<br>" not in html
    # detail lines live INSIDE their action's <li> (valid list markup)
    first = html[html.index('<li value="1"'):html.index('<li value="2"')]
    assert "When:" in first and first.rstrip().endswith("</li>")


def _trend(direction, first, last, flagged):
    return types.SimpleNamespace(direction=direction, first_value=first, last_value=last,
                                 pct_change=100.0 * (last - first) / first, last_flagged=flagged)


def _fake_labs(monkeypatch, last_date):
    markers = {"morph": types.SimpleNamespace(name_en="Normal morphology", unit="%"),
               "testo": types.SimpleNamespace(name_en="Testosterone total", unit="ng/dL")}
    trends = {"morph": _trend("declining", 20, 1, "low"), "testo": _trend("improving", 442, 682, None)}
    monkeypatch.setattr(bd, "key_biomarkers", lambda cfg, min_points=2: list(markers))
    monkeypatch.setattr(bd, "BY_ID", markers)
    monkeypatch.setattr(bd, "compute_trend", lambda cfg, bid: trends[bid])
    monkeypatch.setattr(bd, "all_series", lambda cfg: {"morph": [types.SimpleNamespace(date=last_date)]})
    return types.SimpleNamespace(server_url="http://x")


def test_labs_collapse_to_a_snapshot_when_nothing_is_new(monkeypatch):
    cfg = _fake_labs(monkeypatch, "2026-08-01")
    assert not bd.labs_are_fresh(cfg, date(2026, 11, 22))
    html = bd.render_email_dashboard_html(cfg)
    assert "Normal morphology" in html and "In range: Testosterone total" in html
    assert "<svg" not in html and len(html) < 2500
    line = bd.render_whatsapp_summary(cfg)
    assert line.count("\n") == 0 and "1 out of range" in line and "1 in range" in line


def test_full_lab_cards_return_for_a_week_after_a_new_result(monkeypatch):
    cfg = _fake_labs(monkeypatch, "2026-11-20")
    assert bd.labs_are_fresh(cfg, date(2026, 11, 22))
    called = {}
    monkeypatch.setattr(bd, "_render_email_dashboard_full_html",
                        lambda c, n=10: called.setdefault("full", "FULL"))
    monkeypatch.setattr(bd, "labs_are_fresh", lambda c, today=None: True)
    assert bd.render_email_dashboard_html(cfg) == "FULL"


def _device_day(tmp, iso, air=12000, peb=12100):
    steps = {k: v for k, v in (("fitbit_air", air), ("pebble", peb)) if v}
    (tmp / f"fitbit_{iso}.json").write_text(json.dumps(dict(
        device_steps=steps, device_sleep_min={"fitbit_air": 420, "pebble": 425} if air else {"pebble": 425},
        steps=air or peb, sleep_hours=7.0, sleep_source="fitbit" if air else "coredevices")))


def test_device_charts_only_on_sunday_and_phone_line_only_on_issue(tmp_path):
    for d in range(15, 22):
        _device_day(tmp_path, f"2026-11-{d}")
    cfg = types.SimpleNamespace(data_dir=tmp_path)
    monday, sunday = date(2026, 11, 23), date(2026, 11, 22)
    assert "night by night" not in dd.render_email_html(cfg, monday)
    assert "night by night" in dd.render_email_html(cfg, sunday)
    assert dd.render_phone_line(cfg, sunday, only_if_issue=True) == ""        # both 7/7 → silent
    for d in (19, 20, 21):                                                     # Air drops out
        _device_day(tmp_path, f"2026-11-{d}", air=0)
    assert "Fitbit Air 4/7" in dd.render_phone_line(cfg, sunday, only_if_issue=True)
