import json
from datetime import datetime, timedelta
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from src.drives.engine import DriveEngine

RULES = {
    "enabled": True,
    "rules": [
        {
            "id": "active_day_once",
            "once_per_day": True,
            "conditions": [{"field": "accepted_entries_today", "op": "==", "value": 0}],
            "effect": {"drive": "health", "pressure_delta": 0.25, "message": "active-day rule"},
        }
    ],
}


def make_engine(tmp_path, monkeypatch, state_data):
    health_category = MagicMock()
    health_category.weight = 0.7
    config = MagicMock()
    config.workspace.root = str(tmp_path)
    config.state.dir = str(tmp_path / "state")
    config.drives.categories = {"health": health_category}
    config.drives.max_pressure = 5.0
    config.drives.success_decay = 0.5
    config.drives.adaptive_decay = False
    engine = DriveEngine(config=config, state=MagicMock())
    health = engine.drives["health"]
    health.pressure = 0.9
    health.source_data.update({"message": "stale health rule", "rule_id": "stale_rule"})

    rules_path = tmp_path / "skills" / "health-diary" / "config" / "pulse-health-rules.json"
    rules_path.parent.mkdir(parents=True, exist_ok=True)
    rules_path.write_text(json.dumps(RULES), encoding="utf-8")
    state_path = tmp_path / "pulse" / "self" / "health-state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state_data), encoding="utf-8")

    events = []
    monkeypatch.setattr(engine, "_refresh_health_state_bridge", lambda workspace_root: True)
    monkeypatch.setattr(engine, "_health_food_hold_active", lambda workspace_root, *, now: False)
    monkeypatch.setattr("src.drives.engine.thalamus.append", events.append)
    return engine, events, state_path


@pytest.mark.parametrize(
    "state_data",
    [
        {"date": "2026-11-28", "day_status": "waiting_for_wake", "daily_note_exists": True, "accepted_entries_today": 0},
        {"date": None, "day_status": "wake_unknown", "daily_note_exists": False, "accepted_entries_today": 0},
        {"date": "2026-12-08", "day_status": "started", "daily_note_exists": False, "accepted_entries_today": 0},
    ],
    ids=["waiting_for_wake", "wake_unknown", "started_without_note"],
)
def test_unconfirmed_days_skip_rules_and_keep_existing_pressure_but_clear_stale_message(tmp_path, monkeypatch, state_data):
    engine, events, _ = make_engine(tmp_path, monkeypatch, state_data)

    engine._refresh_health_rules()

    health = engine.drives["health"]
    assert health.pressure == pytest.approx(0.9)
    assert health.source_data == {}
    assert events == []
    assert not (tmp_path / "state" / "health-rules-fired.json").exists()


@pytest.mark.parametrize(
    "case,date_value,omit_date",
    [
        ("missing", None, True),
        ("null", None, False),
        ("malformed", "2026-2-09", False),
        ("impossible_calendar_day", "2026-02-30", False),
        ("future_day", "__future__", False),
    ],
    ids=["missing", "null", "malformed", "impossible_calendar_day", "future_day"],
)
def test_started_with_invalid_active_date_signals_failure_without_calendar_fallback(tmp_path, monkeypatch, case, date_value, omit_date):
    state_data = {"day_status": "started", "daily_note_exists": True, "accepted_entries_today": 0}
    if date_value == "__future__":
        date_value = (datetime.now(ZoneInfo("Europe/Moscow")).date() + timedelta(days=1)).isoformat()
    if not omit_date:
        state_data["date"] = date_value
    engine, events, _ = make_engine(tmp_path, monkeypatch, state_data)

    engine._refresh_health_rules()

    health = engine.drives["health"]
    assert health.pressure == pytest.approx(1.4)
    assert health.source_data["rule_id"] == "health_state_date_invalid"
    assert "date invalid" in health.source_data["message"]
    assert [event["type"] for event in events] == ["health_state_date_invalid"]
    fired = json.loads((tmp_path / "state" / "health-rules-fired.json").read_text(encoding="utf-8"))
    assert fired == {"_date_invalid": "health_state_date_invalid_v1"}


def test_started_old_active_date_keeps_once_per_day_key(tmp_path, monkeypatch):
    active_date = (datetime.now(ZoneInfo("Europe/Moscow")).date() - timedelta(days=2)).isoformat()
    engine, events, _ = make_engine(
        tmp_path,
        monkeypatch,
        {"date": active_date, "day_status": "started", "daily_note_exists": True, "accepted_entries_today": 0},
    )

    engine._refresh_health_rules()
    engine._refresh_health_rules()

    assert engine.drives["health"].pressure == pytest.approx(1.15)
    assert [event["type"] for event in events] == ["health_rule"]
    fired = json.loads((tmp_path / "state" / "health-rules-fired.json").read_text(encoding="utf-8"))
    assert {key for key in fired if key != "_cooldowns"} == {active_date}
    assert fired[active_date] == ["active_day_once"]
    assert fired["_cooldowns"] == {}


def test_invalid_date_signals_once_until_real_recovery(tmp_path, monkeypatch):
    state = {"day_status": "started", "daily_note_exists": True, "accepted_entries_today": 0}
    engine, events, state_path = make_engine(tmp_path, monkeypatch, state)
    fired_path = tmp_path / "state" / "health-rules-fired.json"
    previous_fires = {"2026-11-28": ["other_rule"], "_cooldowns": {}}
    fired_path.parent.mkdir(exist_ok=True)
    fired_path.write_text(json.dumps(previous_fires), encoding="utf-8")

    engine._refresh_health_rules()
    assert engine.drives["health"].pressure == pytest.approx(1.4)
    assert [event["type"] for event in events] == ["health_state_date_invalid"]
    engine._refresh_health_rules()
    engine._refresh_health_rules()
    assert engine.drives["health"].pressure == pytest.approx(1.4)
    assert engine.drives["health"].source_data["rule_id"] == "health_state_date_invalid"
    assert [event["type"] for event in events] == ["health_state_date_invalid"]
    assert json.loads(fired_path.read_text(encoding="utf-8")) == {
        **previous_fires, "_date_invalid": "health_state_date_invalid_v1"
    }

    engine, events, state_path = make_engine(tmp_path, monkeypatch, state)
    engine._refresh_health_rules()
    state_path.write_text(json.dumps({**state, "day_status": "wake_unknown"}), encoding="utf-8")
    engine._refresh_health_rules()
    state_path.write_text(json.dumps(state), encoding="utf-8")
    engine._refresh_health_rules()
    assert engine.drives["health"].pressure == pytest.approx(0.9)
    assert engine.drives["health"].source_data["rule_id"] == "health_state_date_invalid"
    assert events == []

    date = (datetime.now(ZoneInfo("Europe/Moscow")).date() - timedelta(days=2)).isoformat()
    state_path.write_text(json.dumps({**state, "date": date}), encoding="utf-8")
    engine._refresh_health_rules()
    engine._refresh_health_rules()
    assert engine.drives["health"].pressure == pytest.approx(1.15)
    assert [event["type"] for event in events] == ["health_rule"]
    assert json.loads(fired_path.read_text(encoding="utf-8")) == {
        **previous_fires, date: ["active_day_once"]
    }

    state_path.write_text(json.dumps(state), encoding="utf-8")
    engine._refresh_health_rules()
    engine._refresh_health_rules()
    assert engine.drives["health"].pressure == pytest.approx(1.65)
    assert [event["type"] for event in events] == ["health_rule", "health_state_date_invalid"]
