from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def test_early_stage_items_cannot_enter_demography_model():
    from app.research.demography_21c import EVIDENCE, model_eligible

    assert any(item.status.startswith("phase") for item in EVIDENCE)
    assert not any(model_eligible(item) for item in EVIDENCE)


def test_scenario_ranges_are_bounded_and_breakthrough_is_sensitivity_only():
    from app.research.demography_21c import project_scenarios

    out = project_scenarios(1000, 10, 100, 80, net_migration=0)
    assert set(out) == {"baseline", "healthspan", "breakthrough"}
    assert out["baseline"] == {"low": 1200.0, "high": 1200.0}
    assert out["healthspan"]["low"] <= out["healthspan"]["high"]
    assert out["breakthrough"]["high"] >= out["healthspan"]["high"]


def test_render_is_source_linked_and_contains_guardrails():
    from app.research.demography_21c import render_demography_21c

    text = render_demography_21c()
    assert "21st-century demography" in text
    assert "Clinical advances below are not converted" in text
    assert "https://clinicaltrials.gov/study/NCT05120830" in text
    assert "single forecast" in text


def test_weekly_brief_includes_demography_section(monkeypatch, tmp_path):
    import types

    from app.admin import claims
    from app.care import providers
    from app.research import journal_watch
    from app.sync import health_os_brief

    monkeypatch.setattr(health_os_brief, "_goal_status", lambda config, today: "## 🎯 Goals")
    monkeypatch.setattr(health_os_brief, "_system_health", lambda config, today: "## ⚙️ System")
    monkeypatch.setattr(providers, "render_care_summary", lambda config, today: "")
    monkeypatch.setattr(providers, "render_lab_slip", lambda config, today: "")
    monkeypatch.setattr(claims, "render_claims_summary", lambda config, today: "")
    monkeypatch.setattr(journal_watch, "load_latest_journal_watch", lambda config: None)

    out = health_os_brief.build_brief(types.SimpleNamespace(data_dir=tmp_path), __import__("datetime").date(2026, 10, 31))
    assert "## 🌍 21st-century demography" in out["markdown"]


def test_invalid_projection_inputs_fail_loudly():
    import pytest

    from app.research.demography_21c import project_scenarios

    with pytest.raises(ValueError):
        project_scenarios(1000, -1, 100, 80)

