import json
import subprocess
from types import SimpleNamespace


class FixedDateTime:
    @classmethod
    def now(cls):
        from datetime import datetime

        return datetime(2026, 4, 30, 17, 30)


def _patch_health_check(monkeypatch, tmp_path, data):
    from pulse.src.integrations.sayr.health_diary import SayrHealthDiaryIntegration

    check_script = tmp_path / "check-daily-note.sh"
    check_script.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(SayrHealthDiaryIntegration, "CHECK_SCRIPT", check_script)
    monkeypatch.setattr(
        SayrHealthDiaryIntegration,
        "HEALTH_MESSAGE_STATE",
        tmp_path / "health-message-state.json",
    )

    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout=json.dumps(data),
            stderr="",
        )

    monkeypatch.setattr("pulse.src.integrations.sayr.health_diary.subprocess.run", fake_run)
    monkeypatch.setattr("pulse.src.integrations.sayr.health_diary.datetime", FixedDateTime)
    return SayrHealthDiaryIntegration()


def test_food_line_is_quiet_for_two_hours_then_can_return(monkeypatch, tmp_path):
    data = {
        "has_real_food_today": True,
        "food_grace_active": False,
        "meal_grace_active": False,
        "meals_substantial": 1,
        "sleep_logged": False,
    }
    integration = _patch_health_check(monkeypatch, tmp_path, data)

    monkeypatch.setattr("pulse.src.integrations.sayr.health_diary.time.time", lambda: 1000.0)
    first = integration._build_health_block(record_food_reminder=True)
    assert "Нормальных приёмов пищи пока: 1" in first
    assert "Запись про сон сегодня ещё не видна" in first

    monkeypatch.setattr("pulse.src.integrations.sayr.health_diary.time.time", lambda: 1000.0 + 3600)
    second = integration._build_health_block(record_food_reminder=True)
    assert "Нормальных приёмов пищи пока: 1" not in second
    assert "Запись про сон сегодня ещё не видна" not in second

    monkeypatch.setattr("pulse.src.integrations.sayr.health_diary.time.time", lambda: 1000.0 + 7200)
    third = integration._build_health_block(record_food_reminder=True)
    assert "Нормальных приёмов пищи пока: 1" in third
    assert "Запись про сон сегодня ещё не видна" in third


def test_food_preflight_does_not_create_cooldown_state(monkeypatch, tmp_path):
    data = {
        "has_real_food_today": True,
        "food_grace_active": False,
        "meal_grace_active": False,
        "meals_substantial": 1,
        "sleep_logged": False,
    }
    integration = _patch_health_check(monkeypatch, tmp_path, data)

    monkeypatch.setattr("pulse.src.integrations.sayr.health_diary.time.time", lambda: 2000.0)
    preview = integration._build_health_block(record_food_reminder=False)
    assert "Нормальных приёмов пищи пока: 1" in preview
    assert not integration.HEALTH_MESSAGE_STATE.exists()


def test_food_state_change_is_reported_immediately(monkeypatch, tmp_path):
    data = {
        "has_real_food_today": False,
        "food_grace_active": False,
        "meal_grace_active": False,
        "meals_substantial": 0,
        "sleep_logged": False,
    }
    integration = _patch_health_check(monkeypatch, tmp_path, data)

    monkeypatch.setattr("pulse.src.integrations.sayr.health_diary.time.time", lambda: 3000.0)
    first = integration._build_health_block(record_food_reminder=True)
    assert "Еды сегодня пока не видно" in first

    data["has_real_food_today"] = True
    data["meals_substantial"] = 1
    monkeypatch.setattr("pulse.src.integrations.sayr.health_diary.time.time", lambda: 3000.0 + 600)
    changed = integration._build_health_block(record_food_reminder=True)
    assert "Нормальных приёмов пищи пока: 1" in changed
    assert "Еду уже поднимал недавно" not in changed


def test_recent_substantial_meal_suppresses_low_food_nudge(monkeypatch, tmp_path):
    data = {
        "has_real_food_today": True,
        "food_grace_active": False,
        "meal_grace_active": True,
        "meal_grace_until": "17:00",
        "meals_substantial": 1,
        "sleep_logged": True,
    }
    integration = _patch_health_check(monkeypatch, tmp_path, data)

    block = integration._build_health_block(record_food_reminder=True)
    assert "Нормальных приёмов пищи пока: 1" not in block
    assert block == ""


def test_health_food_drive_builds_only_food_and_requires_dialogue(monkeypatch, tmp_path):
    data = {
        "has_real_food_today": True,
        "food_grace_active": False,
        "meal_grace_active": False,
        "meals_substantial": 1,
        "sleep_logged": False,
    }
    integration = _patch_health_check(monkeypatch, tmp_path, data)

    block = integration._build_health_block(
        record_food_reminder=True,
        only_kind="food",
    )

    assert "Нормальных приёмов пищи пока: 1" in block
    assert "не завершай вызванный Pulse ход молча" in block
    assert "defer-food-pressure.py --hours 2" in block
    assert "Запись про сон" not in block


def test_health_food_prompt_uses_owned_protocol_without_missing_banner(monkeypatch, tmp_path):
    from pulse.src.core.config import PulseConfig
    from pulse.src.drives.engine import Drive
    from pulse.src.evaluator.priority import TriggerDecision

    data = {
        "has_real_food_today": True,
        "food_grace_active": False,
        "meal_grace_active": False,
        "meals_substantial": 1,
        "sleep_logged": False,
    }
    integration = _patch_health_check(monkeypatch, tmp_path, data)
    drive = Drive(name="health_food", category="health", pressure=0.7, weight=0.7)

    message = integration.build_trigger_message(
        TriggerDecision(
            should_trigger=True,
            reason="single_drive_threshold: health_food",
            total_pressure=0.7,
            top_drive=drive,
        ),
        PulseConfig(),
    )

    assert "Top drive: health_food" in message
    assert "HEALTH DAILY CHECK" in message
    assert "не завершай вызванный Pulse ход молча" in message
    assert "defer-food-pressure.py --hours 2" in message
    assert "Drive-specific protocol missing" not in message
    assert "Запись про сон" not in message


def test_iron_gap_prompt_has_separate_once_per_day_state(monkeypatch, tmp_path):
    data = {
        "date": "2026-04-30",
        "has_real_food_today": True,
        "food_grace_active": True,
        "meal_grace_active": False,
        "meals_substantial": 1,
        "sleep_logged": True,
        "iron_rich_signal_ready": True,
        "iron_rich_gap_days": 3,
        "iron_rich_window_dates": ["2026-04-29", "2026-04-28", "2026-04-27"],
    }
    integration = _patch_health_check(monkeypatch, tmp_path, data)
    integration.HEALTH_MESSAGE_STATE.write_text(
        json.dumps({
            "food": {
                "last_reminder_ts": 900.0,
                "last_key": integration._food_reminder_key(data),
            }
        }),
        encoding="utf-8",
    )

    monkeypatch.setattr("pulse.src.integrations.sayr.health_diary.time.time", lambda: 1000.0)
    first = integration._build_health_block(record_food_reminder=True, only_kind="food")
    assert "Отдельный спокойный факт" in first
    assert "говядину или мидии" in first
    assert "БАДы не предлагай" in first
    assert "не запускай для него двухчасовой" in first
    assert "Нормальных приёмов пищи" not in first

    monkeypatch.setattr("pulse.src.integrations.sayr.health_diary.time.time", lambda: 1000.0 + 7200)
    second = integration._build_health_block(record_food_reminder=True, only_kind="food")
    assert "Отдельный спокойный факт" not in second

    data["iron_rich_signal_ready"] = False
    data["iron_rich_meal"] = True
    reset = integration._build_health_block(record_food_reminder=True, only_kind="food")
    assert "Отдельный спокойный факт" not in reset


def test_iron_clarification_asks_one_exact_question_and_stays_pending(monkeypatch, tmp_path):
    clarification = {
        "kind": "ambiguous_entry",
        "date": "2026-04-28",
        "text": "морепродукты",
        "question": "2026-04-28: «морепродукты» — это были мидии/устрицы или креветки/рыба?",
    }
    data = {
        "date": "2026-04-30",
        "has_real_food_today": True,
        "food_grace_active": True,
        "meal_grace_active": False,
        "meals_substantial": 1,
        "sleep_logged": True,
        "iron_rich_signal_ready": False,
        "iron_rich_gap_days": None,
        "iron_rich_clarification_needed": True,
        "iron_rich_clarification": clarification,
    }
    integration = _patch_health_check(monkeypatch, tmp_path, data)

    monkeypatch.setattr("pulse.src.integrations.sayr.health_diary.time.time", lambda: 1000.0)
    first = integration._build_health_block(record_food_reminder=True, only_kind="food")
    assert "окно пока unknown" in first
    assert clarification["question"] in first
    assert first.count("?") == 1
    assert "штатным health-diary маршрутом" in first
    assert "Если Лиса не помнит" in first
    assert "не запускай для него defer-food-pressure.py" in first
    saved = json.loads(integration.HEALTH_MESSAGE_STATE.read_text(encoding="utf-8"))
    assert saved["iron_clarification"]["status"] == "awaiting_lisa"
    assert saved["iron_clarification"]["pending"] == clarification

    monkeypatch.setattr("pulse.src.integrations.sayr.health_diary.time.time", lambda: 1000.0 + 7200)
    repeated = integration._build_health_block(record_food_reminder=True, only_kind="food")
    assert clarification["question"] not in repeated


def test_unknown_drive_still_fails_closed_when_protocol_is_missing(monkeypatch, tmp_path):
    from pulse.src.core.config import PulseConfig
    from pulse.src.drives.engine import Drive
    from pulse.src.evaluator.priority import TriggerDecision
    from pulse.src.integrations.default import DefaultIntegration

    monkeypatch.setattr(
        "pulse.src.integrations.default.CORTEX_PULSE_PATH",
        tmp_path / "missing-cortex.md",
    )
    drive = Drive(name="unknown_drive", category="unknown", pressure=1.0, weight=1.0)
    message = DefaultIntegration().build_trigger_message(
        TriggerDecision(
            should_trigger=True,
            reason="single_drive_threshold: unknown_drive",
            total_pressure=1.0,
            top_drive=drive,
        ),
        PulseConfig(),
    )

    assert "Drive-specific protocol missing for unknown_drive" in message


def test_emotions_build_reuses_suppress_preflight_verdict(monkeypatch):
    from pulse.src.integrations.sayr.health_diary import SayrHealthDiaryIntegration

    integration = SayrHealthDiaryIntegration()
    calls = {"count": 0}

    def fake_preflight():
        calls["count"] += 1
        return {
            "action": "write_diary_note",
            "reason": "new-or-rotated-topic",
            "data": {
                "mood": "warm",
                "intensity": 0.72,
                "primary_topic": "Fresh topic",
                "prompt": "Write fresh topic",
            },
        }

    monkeypatch.setattr(integration, "_emotions_preflight", fake_preflight)
    decision = SimpleNamespace(top_drive=SimpleNamespace(name="emotions", pressure=1.0))

    assert integration.suppress_trigger(decision, config=None) is None
    block = integration._build_emotions_block()

    assert calls["count"] == 1
    assert "Fresh topic" in block
    assert "Write fresh topic" in block


def test_emotions_preflight_never_completes_an_old_source(monkeypatch, tmp_path):
    from pulse.src.integrations.sayr import health_diary
    from pulse.src.integrations.sayr.health_diary import SayrHealthDiaryIntegration

    landscape = tmp_path / "emotional-landscape.json"
    landscape.write_text(
        json.dumps(
            {
                "primary_topic": "fixture-topic",
                "source_thought": "semantic-garden/sayr-thoughts/old.md",
                "reflection_completed": False,
                "prompt": "Make one semantic step",
            }
        ),
        encoding="utf-8",
    )
    integration = SayrHealthDiaryIntegration()
    monkeypatch.setattr(integration, "EMOTIONAL_LANDSCAPE", landscape)
    monkeypatch.setattr(health_diary, "_run_emotions_update", lambda: None)
    monkeypatch.setattr(health_diary, "_latest_emotions_thought_age_hours", lambda: 4.0)

    verdict = integration._emotions_preflight()

    assert verdict["action"] == "write_diary_note"
    assert verdict["data"]["reflection_completed"] is False


def test_emotions_write_contract_contains_no_shell_command(monkeypatch):
    from pulse.src.integrations.sayr.health_diary import SayrHealthDiaryIntegration

    integration = SayrHealthDiaryIntegration()

    monkeypatch.setattr(
        integration,
        "_emotions_preflight",
        lambda: {
            "action": "write_diary_note",
            "reason": "new-or-rotated-topic",
            "data": {
                "mood": "warm",
                "intensity": 0.72,
                "primary_topic": "Ясность как нежность",
                "prompt": "Напиши короткое размышление",
            },
        },
    )

    block = integration._build_emotions_block()

    assert "webhook is only the transport" in block
    assert "Visible reply: write only the living note" in block
    assert "Продолжаю мысль" in block
    assert "<exact Topic from this block>" in block
    assert "without a mandatory three-heading template" in block
    assert "Save/completion: handled mechanically" in block
    assert "openclaw-safe-run" not in block
    assert "--text" not in block
    assert "call `/home/lisa" not in block


def test_emotions_write_message_omits_generic_drive_protocol(monkeypatch):
    from pulse.src.integrations.sayr.health_diary import SayrHealthDiaryIntegration

    integration = SayrHealthDiaryIntegration()

    monkeypatch.setattr(
        integration,
        "_emotions_preflight",
        lambda: {
            "action": "write_diary_note",
            "reason": "new-or-rotated-topic",
            "data": {
                "mood": "reflective",
                "intensity": 0.68,
                "primary_topic": "Импровизация без аварийности",
                "prompt": "Напиши Лисе короткое размышление в 3 бита",
            },
        },
    )

    decision = SimpleNamespace(
        reason="combined_threshold",
        top_drive=SimpleNamespace(name="emotions", pressure=0.47),
        top_drive_pressure_snapshot=0.47,
        total_pressure=0.47,
    )
    config = SimpleNamespace(openclaw=SimpleNamespace(message_prefix="[PULSE]"))

    message = integration.build_trigger_message(decision, config)

    assert "Top drive: emotions" in message
    assert "EMOTIONAL LANDSCAPE" in message
    assert "- Mode: write_diary_note" in message
    assert "Visible reply: write only the living note" in message
    assert "Drive-specific protocol:" not in message
    assert "### 4. `drive = emotions`" not in message
    assert "читаeт `emotional-landscape.json`" not in message
    assert "читает `emotional-landscape.json`" not in message


def _patch_unfinished_paths(monkeypatch, tmp_path, hypotheses):
    from pulse.src.integrations.sayr.health_diary import SayrHealthDiaryIntegration

    hypotheses_path = tmp_path / "hypotheses.json"
    hypotheses_path.write_text(json.dumps({"hypotheses": hypotheses}), encoding="utf-8")
    monkeypatch.setattr(SayrHealthDiaryIntegration, "HYPOTHESES", hypotheses_path)
    monkeypatch.setattr(SayrHealthDiaryIntegration, "CURIOSITY", tmp_path / "curiosity.json")
    monkeypatch.setattr(SayrHealthDiaryIntegration, "GOALS_SNAPSHOT", tmp_path / "goals-snapshot.json")
    monkeypatch.setattr(SayrHealthDiaryIntegration, "AUTONOMOUS_TASKS", tmp_path / "autonomous-tasks.md")
    monkeypatch.setattr(SayrHealthDiaryIntegration, "UNFINISHED_NO_ACTION_TRACE", tmp_path / "empty-unfinished-trace.jsonl")
    monkeypatch.setattr(SayrHealthDiaryIntegration, "TAIL_TRIAGE_PROTOCOL", tmp_path / "tail-triage-protocol.md")
    monkeypatch.setattr(SayrHealthDiaryIntegration, "SAYR_THOUGHTS_PROTOCOL", tmp_path / "missing-protocol.md")
    monkeypatch.setattr(SayrHealthDiaryIntegration, "SAYR_THOUGHTS_INDEX", tmp_path / "missing-index.md")
    monkeypatch.setattr(SayrHealthDiaryIntegration, "SAYR_THOUGHTS_PROCESS", tmp_path / "missing-process.md")
    return SayrHealthDiaryIntegration()


def _patch_curiosity_paths(monkeypatch, tmp_path, questions):
    from pulse.src.integrations.sayr.health_diary import SayrHealthDiaryIntegration

    curiosity_path = tmp_path / "curiosity.json"
    curiosity_path.write_text(json.dumps({"questions": questions}), encoding="utf-8")
    monkeypatch.setattr(SayrHealthDiaryIntegration, "CURIOSITY", curiosity_path)
    monkeypatch.setattr(SayrHealthDiaryIntegration, "CURIOSITY_NO_ACTION_TRACE", tmp_path / "empty-curiosity-trace.jsonl")
    monkeypatch.setattr(SayrHealthDiaryIntegration, "SAYR_THOUGHTS_PROTOCOL", tmp_path / "missing-protocol.md")
    monkeypatch.setattr(SayrHealthDiaryIntegration, "SAYR_THOUGHTS_INDEX", tmp_path / "missing-index.md")
    monkeypatch.setattr(SayrHealthDiaryIntegration, "SAYR_THOUGHTS_PROCESS", tmp_path / "missing-process.md")
    return SayrHealthDiaryIntegration()


def test_unfinished_open_hypotheses_route_to_bounded_review(monkeypatch, tmp_path):
    integration = _patch_unfinished_paths(
        monkeypatch,
        tmp_path,
        [
            {"id": "closed", "outcome": {"summary": "done"}},
            {"id": "h4", "title": "Empty unfinished routing", "outcome": None},
        ],
    )

    verdict = integration._unfinished_preflight(record_trace=True)
    assert verdict["action"] == "bounded_review_one_hypothesis"
    assert verdict["reason"] == "open_hypotheses_count=1"
    assert not integration.UNFINISHED_NO_ACTION_TRACE.exists()

    block = integration._build_unfinished_block()
    assert "hypothesis `h4`" in block
    assert "open_hypotheses_count: 1" in block


def test_unfinished_skips_hypotheses_deferred_by_not_touch_until(monkeypatch, tmp_path):
    integration = _patch_unfinished_paths(
        monkeypatch,
        tmp_path,
        [
            {
                "id": "h2",
                "title": "Deferred emotions review",
                "outcome": None,
                "not_touch_until": "2999-05-05T14:25:45+03:00",
            },
            {
                "id": "h3",
                "title": "Available review",
                "outcome": None,
            },
        ],
    )

    verdict = integration._unfinished_preflight(record_trace=True)
    assert verdict["action"] == "bounded_review_one_hypothesis"
    assert verdict["reason"] == "open_hypotheses_count=1"
    assert verdict["object"]["id"] == "h3"
    assert not integration.UNFINISHED_NO_ACTION_TRACE.exists()


def test_unfinished_suppresses_when_all_hypotheses_deferred(monkeypatch, tmp_path):
    integration = _patch_unfinished_paths(
        monkeypatch,
        tmp_path,
        [
            {
                "id": "h5",
                "title": "Deferred topic rotation observation",
                "outcome": None,
                "not_touch_until": "2999-05-05T13:40:00+03:00",
            }
        ],
    )

    verdict = integration._unfinished_preflight(record_trace=True)
    assert verdict["action"] == "no_action"
    assert "all open hypotheses are deferred by not_touch_until" in verdict["reason"]

    trace = integration.UNFINISHED_NO_ACTION_TRACE.read_text(encoding="utf-8")
    record = json.loads(trace.strip())
    assert record["action"] == "no_action"
    assert record["outcome"] == "not_actionable_now"
    assert "not_touch_until" in record["reason"]
    assert record["discharge"] == "strong"
    assert verdict["discharge"] == "strong"
    assert verdict["discharge_until"].startswith("2999-05-05T13:40:00")


def test_unfinished_defers_resume_condition_until_topic_refresh_evidence(monkeypatch, tmp_path):
    integration = _patch_unfinished_paths(
        monkeypatch,
        tmp_path,
        [
            {
                "id": "h5",
                "title": "Topic rotation observation",
                "outcome": None,
                "next_step": "Wait for concrete emotions evidence only: topic_pool_exhausted/needs_topic_refresh becomes true or trigger/runtime block shows action=propose_topic_refresh.",
                "resume_condition": "Resume h5 only if concrete emotions evidence appears: topic_pool_exhausted/needs_topic_refresh true or action=propose_topic_refresh in runtime/trigger evidence.",
            }
        ],
    )
    landscape_path = tmp_path / "emotional-landscape.json"
    landscape_path.write_text(
        json.dumps({"topic_pool_exhausted": False, "needs_topic_refresh": False}),
        encoding="utf-8",
    )
    monkeypatch.setattr(type(integration), "EMOTIONAL_LANDSCAPE", landscape_path)

    verdict = integration._unfinished_preflight(record_trace=True)

    assert verdict["action"] == "no_action"
    assert "resume_condition" in verdict["reason"]
    trace = integration.UNFINISHED_NO_ACTION_TRACE.read_text(encoding="utf-8")
    record = json.loads(trace.strip())
    assert record["action"] == "no_action"
    assert record["outcome"] == "not_actionable_now"
    assert record["discharge"] == "strong"


def test_unfinished_resume_condition_allows_topic_refresh_evidence(monkeypatch, tmp_path):
    integration = _patch_unfinished_paths(
        monkeypatch,
        tmp_path,
        [
            {
                "id": "h5",
                "title": "Topic rotation observation",
                "outcome": None,
                "resume_condition": "Resume h5 only if concrete emotions evidence appears: topic_pool_exhausted/needs_topic_refresh true or action=propose_topic_refresh in runtime/trigger evidence.",
            }
        ],
    )
    landscape_path = tmp_path / "emotional-landscape.json"
    landscape_path.write_text(
        json.dumps({"topic_pool_exhausted": True, "needs_topic_refresh": True}),
        encoding="utf-8",
    )
    monkeypatch.setattr(type(integration), "EMOTIONAL_LANDSCAPE", landscape_path)

    verdict = integration._unfinished_preflight(record_trace=True)

    assert verdict["action"] == "bounded_review_one_hypothesis"
    assert verdict["object"]["id"] == "h5"


def test_unfinished_all_deferred_suppression_fully_discharges_drive(monkeypatch, tmp_path):
    integration = _patch_unfinished_paths(
        monkeypatch,
        tmp_path,
        [
            {
                "id": "h5",
                "title": "Deferred topic rotation observation",
                "outcome": None,
                "not_touch_until": "2999-05-05T13:40:00+03:00",
            }
        ],
    )
    decision = SimpleNamespace(top_drive=SimpleNamespace(name="unfinished", pressure=1.37))

    suppression = integration.suppress_trigger(decision, config=None)

    assert suppression is not None
    assert suppression["feedback"]["drives_addressed"] == ["unfinished"]
    assert suppression["feedback"]["decay_overrides"] == {"unfinished": 1.37}


def test_empty_unfinished_without_object_requests_strong_discharge(monkeypatch, tmp_path):
    integration = _patch_unfinished_paths(monkeypatch, tmp_path, [])

    verdict = integration._unfinished_preflight(record_trace=True)

    assert verdict["action"] == "no_action"
    assert verdict["discharge"] == "strong"
    record = json.loads(integration.UNFINISHED_NO_ACTION_TRACE.read_text(encoding="utf-8").strip())
    assert record["discharge"] == "strong"
    assert record["pressure_relief"]["confirm_no_object"] is True
    assert record["pressure_relief"]["stop_cleanly"] == "pressure relieved; no new action required"


def test_empty_unfinished_hands_off_to_existing_curiosity_object(monkeypatch, tmp_path):
    integration = _patch_unfinished_paths(monkeypatch, tmp_path, [])
    integration.CURIOSITY.write_text(
        json.dumps({"questions": [{"id": "c1", "text": "Как держать хвосты мягко?", "status": "open"}]}),
        encoding="utf-8",
    )

    verdict = integration._unfinished_preflight(record_trace=True)
    assert verdict["action"] == "handoff_to_curiosity"
    assert "handoff target curiosity object found" in verdict["reason"]
    assert not integration.UNFINISHED_NO_ACTION_TRACE.exists()

    block = integration._build_unfinished_block()
    assert "Empty-unfinished handoff contract" in block
    assert "handoff_to: curiosity" in block
    assert "Как держать хвосты мягко?" in block
    assert "handoff_rule" in block
    assert "no_embedded_target_logic" in block


def test_empty_unfinished_skips_deferred_curiosity_and_routes_to_next_open_question(monkeypatch, tmp_path):
    integration = _patch_unfinished_paths(monkeypatch, tmp_path, [])
    integration.CURIOSITY.write_text(
        json.dumps(
            {
                "questions": [
                    {
                        "id": "c2",
                        "text": "Какой должна быть живая рабочая память Сэйра?",
                        "status": "open",
                        "not_touch_until": "2999-05-20T00:00:00+03:00",
                    },
                    {
                        "id": "c3",
                        "text": "Как постепенно систематизировать размышления Сэйра?",
                        "status": "open",
                        "mode": "sayr_thoughts_consolidation",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    verdict = integration._unfinished_preflight(record_trace=True)
    assert verdict["action"] == "handoff_to_curiosity"
    assert verdict["object"]["object"] == "Как постепенно систематизировать размышления Сэйра?"

    block = integration._build_unfinished_block()
    assert "Как постепенно систематизировать размышления Сэйра?" in block
    assert "Какой должна быть живая рабочая память Сэйра?" not in block


def test_empty_unfinished_without_object_writes_no_action_trace(monkeypatch, tmp_path):
    integration = _patch_unfinished_paths(monkeypatch, tmp_path, [])

    verdict = integration._unfinished_preflight(record_trace=True)
    assert verdict["action"] == "no_action"
    assert "no existing bounded" in verdict["reason"]

    trace = integration.UNFINISHED_NO_ACTION_TRACE.read_text(encoding="utf-8")
    record = json.loads(trace.strip())
    assert record["action"] == "no_action"
    assert record["outcome"] == "not_actionable_now"
    assert record["drive"] == "unfinished"
    assert record["pressure_relief"]["name_pressure"] == "residual unfinished pressure / empty signal"


def test_empty_unfinished_handoff_to_deferred_curiosity_suppresses_both_drives(monkeypatch, tmp_path):
    integration = _patch_unfinished_paths(monkeypatch, tmp_path, [])
    monkeypatch.setattr(type(integration), "CURIOSITY_NO_ACTION_TRACE", tmp_path / "empty-curiosity-trace.jsonl")
    monkeypatch.setattr(
        integration,
        "_unfinished_curiosity_object",
        lambda: {
            "kind": "curiosity",
            "object": "Какой должна быть живая рабочая память Сэйра?",
            "allowed_next_step": "handoff only; target drive owns actionability",
            "result_sink": str(integration.CURIOSITY),
        },
    )
    integration.CURIOSITY.write_text(
        json.dumps({
            "questions": [
                {
                    "id": "c2",
                    "text": "Какой должна быть живая рабочая память Сэйра?",
                    "status": "open",
                    "not_touch_until": "2999-05-20T00:00:00+03:00",
                }
            ]
        }),
        encoding="utf-8",
    )
    decision = SimpleNamespace(top_drive=SimpleNamespace(name="unfinished", pressure=0.45))

    suppression = integration.suppress_trigger(decision, config=None)

    assert suppression is not None
    assert suppression["feedback"]["handoff"]["from"] == "unfinished"
    assert suppression["feedback"]["handoff"]["to"] == "curiosity"
    assert suppression["feedback"]["handoff"]["target_action"] == "no_action"
    assert suppression["feedback"]["decay_overrides"] == {"unfinished": 0.45, "curiosity": 0.45}
    curiosity_record = json.loads(integration.CURIOSITY_NO_ACTION_TRACE.read_text(encoding="utf-8").strip())
    assert curiosity_record["drive"] == "curiosity"
    assert curiosity_record["action"] == "no_action"


def test_empty_unfinished_no_action_contract_names_pressure_relief(monkeypatch, tmp_path):
    integration = _patch_unfinished_paths(monkeypatch, tmp_path, [])

    block = integration._build_unfinished_block()

    assert "pressure_relief" in block
    assert "name the residual pressure" in block
    assert "pressure relieved" in block


def test_empty_unfinished_suppression_summary_names_pressure_relief(monkeypatch, tmp_path):
    integration = _patch_unfinished_paths(monkeypatch, tmp_path, [])
    decision = SimpleNamespace(top_drive=SimpleNamespace(name="unfinished", pressure=0.46))

    suppression = integration.suppress_trigger(decision, config=None)

    assert suppression is not None
    assert "pressure relieved" in suppression["feedback"]["summary"]


def test_empty_unfinished_skips_observation_only_autonomous_tail(monkeypatch, tmp_path):
    integration = _patch_unfinished_paths(monkeypatch, tmp_path, [])
    integration.AUTONOMOUS_TASKS.write_text(
        """
# Autonomous tasks

## Task 001 — goals focus-area extractor cleanup
### Runs
#### Run 2026-05-11 13:35
- **Result**:
  - задача по сути выполнена
- **Open tail**:
  - при следующем реальном goals-trigger посмотреть, не возвращается ли сырой task/system backlog в пользовательскую формулировку
- **Question**:
  - нет
""".strip(),
        encoding="utf-8",
    )

    verdict = integration._unfinished_preflight(record_trace=True)

    assert verdict["action"] == "no_action"
    assert "no existing bounded" in verdict["reason"]
    record = json.loads(integration.UNFINISHED_NO_ACTION_TRACE.read_text(encoding="utf-8").strip())
    assert record["drive"] == "unfinished"
    assert record["discharge"] == "strong"


def test_empty_unfinished_skips_completed_task_with_no_visible_action(monkeypatch, tmp_path):
    integration = _patch_unfinished_paths(monkeypatch, tmp_path, [])
    integration.AUTONOMOUS_TASKS.write_text(
        """
# Autonomous tasks

## Task 011 — any completed fallback task
### Runs
#### Run 2026-05-14 03:54
- **Result**:
  - задача остаётся выполненной; новый living question из fallback-review не появился
- **Open tail**:
  - без изменений: при следующем реальном trigger проверить тон результата
- **Question**:
  - нет
""".strip(),
        encoding="utf-8",
    )

    verdict = integration._unfinished_preflight(record_trace=True)

    assert verdict["action"] == "no_action"
    assert "no existing bounded" in verdict["reason"]
    record = json.loads(integration.UNFINISHED_NO_ACTION_TRACE.read_text(encoding="utf-8").strip())
    assert record["drive"] == "unfinished"
    assert record["discharge"] == "strong"


def test_empty_unfinished_uses_latest_run_and_skips_tail_moved_to_another_task(monkeypatch, tmp_path):
    integration = _patch_unfinished_paths(monkeypatch, tmp_path, [])
    integration.AUTONOMOUS_TASKS.write_text(
        """
# Autonomous tasks

## Task 002 — old map task
#### Run 2026-04-25 13:26
- **Result**:
  - initial map выполнена
- **Open tail**:
  - согласовать с Лисой future code step

#### Run 2026-05-14 09:27
- **What was done**:
  - подтверждено, что старая map уже закрыта, а живой следующий хвост не здесь, а перенесён в Task 003
- **Result**:
  - задача остаётся выполненной; этот empty-`unfinished` сигнал не требует видимого действия для Лисы
- **Open tail**:
  - без изменений: если возвращаться к коду, это отдельный согласованный шаг по Task 003, не повторный mapping Task 002

## Task 003 — current implementation task
#### Run 2026-05-13 12:20
- **Open tail**:
  - отдельным согласованным code-step вне этой правки добавить/проверить pressure-relief trace
""".strip(),
        encoding="utf-8",
    )

    verdict = integration._unfinished_preflight(record_trace=True)

    assert verdict["action"] == "handoff_to_task_crystallization"
    assert "Task 003" in verdict["object"]["object"]
    assert "Task 002" not in verdict["object"]["object"]
    assert not integration.UNFINISHED_NO_ACTION_TRACE.exists()


def test_empty_unfinished_uses_autonomous_task_status_as_source_of_truth(monkeypatch, tmp_path):
    integration = _patch_unfinished_paths(monkeypatch, tmp_path, [])
    integration.AUTONOMOUS_TASKS.write_text(
        """
# Autonomous tasks

## Task 010 — waiting for external event
- **Status**: waiting_external_signal
### Runs
#### Run 2026-05-14 12:00
- **Open tail**:
  - future code step text here is historical noise and must not route this task

## Task 011 — current actionable task
- **Status**: active
### Runs
#### Run 2026-05-14 12:01
- **Open tail**:
  - implement the next bounded source change
""".strip(),
        encoding="utf-8",
    )

    verdict = integration._unfinished_preflight(record_trace=True)

    assert verdict["action"] == "handoff_to_task_crystallization"
    assert "Task 011" in verdict["object"]["object"]
    assert "Task 010" not in verdict["object"]["object"]
    assert not integration.UNFINISHED_NO_ACTION_TRACE.exists()


def test_empty_unfinished_skips_waiting_lisa_done_and_superseded_statuses(monkeypatch, tmp_path):
    integration = _patch_unfinished_paths(monkeypatch, tmp_path, [])
    integration.AUTONOMOUS_TASKS.write_text(
        """
# Autonomous tasks

## Task 010 — waiting Lisa
- **Status**: waiting_lisa
### Runs
#### Run 2026-05-14 12:00
- **Open tail**:
  - согласовать future code step

## Task 011 — done
- **Status**: done
### Runs
#### Run 2026-05-14 12:01
- **Open tail**:
  - open tail text should be ignored

## Task 012 — superseded
- **Status**: superseded
### Runs
#### Run 2026-05-14 12:02
- **Open tail**:
  - moved elsewhere
""".strip(),
        encoding="utf-8",
    )

    verdict = integration._unfinished_preflight(record_trace=True)

    assert verdict["action"] == "no_action"
    assert "no existing bounded" in verdict["reason"]
    record = json.loads(integration.UNFINISHED_NO_ACTION_TRACE.read_text(encoding="utf-8").strip())
    assert record["drive"] == "unfinished"
    assert record["discharge"] == "strong"


def test_empty_unfinished_keeps_actionable_autonomous_tail(monkeypatch, tmp_path):
    integration = _patch_unfinished_paths(monkeypatch, tmp_path, [])
    integration.AUTONOMOUS_TASKS.write_text(
        """
# Autonomous tasks

## Task 003 — unfinished empty-routing integration preflight
### Runs
#### Run 2026-05-04 09:50
- **Open tail**:
  - runtime still needs separately approved Pulse daemon restart/deploy before this affects live wakes
""".strip(),
        encoding="utf-8",
    )

    verdict = integration._unfinished_preflight(record_trace=True)

    assert verdict["action"] == "handoff_to_task_crystallization"
    assert "Task 003" in verdict["object"]["object"]
    assert not integration.UNFINISHED_NO_ACTION_TRACE.exists()


def test_empty_unfinished_routes_to_tail_triage_protocol(monkeypatch, tmp_path):
    integration = _patch_unfinished_paths(monkeypatch, tmp_path, [])
    integration.TAIL_TRIAGE_PROTOCOL.write_text("# Tail triage\n", encoding="utf-8")

    verdict = integration._unfinished_preflight(record_trace=True)

    assert verdict["action"] == "handoff_to_tail_triage"
    assert "handoff target tail_triage object found" in verdict["reason"]
    assert not integration.UNFINISHED_NO_ACTION_TRACE.exists()

    block = integration._build_unfinished_block()
    assert "Empty-unfinished handoff contract" in block
    assert "handoff_to: tail_triage" in block
    assert "rename open tails into traces" in block
    assert str(integration.TAIL_TRIAGE_PROTOCOL) in block


def test_curiosity_open_question_adds_bounded_contract(monkeypatch, tmp_path):
    integration = _patch_curiosity_paths(
        monkeypatch,
        tmp_path,
        [
            {
                "id": "c1",
                "text": "Как мягко встроить Pulse в жизнь Лисы?",
                "status": "open",
                "scope": "relationship/system rhythm",
            }
        ],
    )

    verdict = integration._curiosity_preflight(record_trace=True)
    assert verdict["action"] == "bounded_curiosity_reflection"
    assert verdict["object"]["id"] == "c1"
    assert not integration.CURIOSITY_NO_ACTION_TRACE.exists()

    block = integration._build_curiosity_block()
    assert "Bounded-curiosity contract" in block
    assert "curiosity question `c1`" in block
    assert "not unfinished work" in block
    assert "may crystallize into a bounded hypothesis" in block
    assert "Что заметил" in block
    assert "completion_bookkeeping" in block
    assert "complete-curiosity-question.mjs --id c1 --status resolved" in block
    assert "relationship/system rhythm" in block


def test_curiosity_skips_deferred_question_and_suppresses_empty_permanent_route(monkeypatch, tmp_path):
    integration = _patch_curiosity_paths(
        monkeypatch,
        tmp_path,
        [
            {
                "id": "c2",
                "text": "Какой должна быть живая рабочая память Сэйра?",
                "status": "open",
                "not_touch_until": "2999-05-20T00:00:00+03:00",
            },
            {
                "id": "c3",
                "text": "Как постепенно систематизировать размышления Сэйра?",
                "status": "open",
                "mode": "sayr_thoughts_consolidation",
            },
        ],
    )

    verdict = integration._curiosity_preflight(record_trace=True)
    assert verdict["action"] == "no_action"
    assert verdict["object"] is None
    assert "no concrete topic" in verdict["reason"]

    block = integration._build_curiosity_block()
    assert "object: none" in block
    assert "no concrete topic" in block
    assert "curiosity question `c2`" not in block


def test_curiosity_garden_table_mode_needs_one_concrete_index_topic(monkeypatch, tmp_path):
    integration = _patch_curiosity_paths(
        monkeypatch,
        tmp_path,
        [
            {
                "id": "c3",
                "text": "Как постепенно систематизировать размышления Сэйра?",
                "status": "open",
                "mode": "garden_table_one_bounded_step",
                "allowed_next_step": "garden_table_one_bounded_step",
                "protocol": "pulse/sayr-thoughts-consolidation-protocol.md",
            },
        ],
    )

    verdict = integration._curiosity_preflight(record_trace=True)
    assert verdict["action"] == "no_action"
    assert verdict["object"] is None

    block = integration._build_curiosity_block()
    assert "object: none" in block
    assert "no concrete topic" in block


def test_empty_permanent_curiosity_route_is_suppressed_before_wake(monkeypatch, tmp_path):
    integration = _patch_curiosity_paths(
        monkeypatch,
        tmp_path,
        [
            {
                "id": "c3",
                "text": "Как постепенно систематизировать размышления Сэйра?",
                "status": "open",
                "mode": "sayr_thoughts_consolidation",
            },
        ],
    )
    decision = SimpleNamespace(
        reason="combined_threshold",
        top_drive=SimpleNamespace(name="curiosity", pressure=0.70),
        top_drive_pressure_snapshot=0.70,
        total_pressure=0.70,
    )
    suppression = integration.suppress_trigger(decision, config=None)

    assert suppression is not None
    assert suppression["feedback"]["drives_addressed"] == ["curiosity"]
    assert "no concrete topic" in suppression["feedback"]["summary"]


def test_curiosity_skips_resolved_questions(monkeypatch, tmp_path):
    integration = _patch_curiosity_paths(
        monkeypatch,
        tmp_path,
        [
            {"id": "c1", "text": "Already settled", "status": "resolved", "last_reviewed_at": "2026-05-05T09:34:00Z"},
            {"id": "c2", "text": "Still open", "status": "open"},
        ],
    )

    verdict = integration._curiosity_preflight(record_trace=True)

    assert verdict["action"] == "bounded_curiosity_reflection"
    assert verdict["object"]["id"] == "c2"
    assert not integration.CURIOSITY_NO_ACTION_TRACE.exists()


def test_curiosity_routes_to_permanent_sayr_thoughts_consolidation(monkeypatch, tmp_path):
    integration = _patch_curiosity_paths(
        monkeypatch,
        tmp_path,
        [{"id": "c1", "text": "Already settled", "status": "resolved"}],
    )
    blog_dir = tmp_path / "memory" / "sayr-thoughts" / "blog"
    blog_dir.mkdir(parents=True)
    integration.SAYR_THOUGHTS_PROTOCOL = tmp_path / "pulse" / "sayr-thoughts-consolidation-protocol.md"
    integration.SAYR_THOUGHTS_PROCESS = blog_dir / "PROCESS.md"
    integration.SAYR_THOUGHTS_INDEX = blog_dir / "INDEX.md"
    integration.SAYR_THOUGHTS_PROTOCOL.parent.mkdir(parents=True)
    integration.SAYR_THOUGHTS_PROTOCOL.write_text("protocol", encoding="utf-8")
    integration.SAYR_THOUGHTS_PROCESS.write_text("process", encoding="utf-8")
    integration.SAYR_THOUGHTS_INDEX.write_text(
        "\n".join([
            "| Тема | Файл | Статус | Примечания |",
            "|---|---|---:|---|",
            "| Здоровье как забота | `health.md` | не начато | first |",
        ]),
        encoding="utf-8",
    )

    verdict = integration._curiosity_preflight(record_trace=True)
    assert verdict["action"] == "sayr_thoughts_consolidation"
    assert verdict["object"]["topic"] == "Здоровье как забота"

    block = integration._build_curiosity_block()
    assert "Sayr-thoughts consolidation contract" in block
    assert "permanent curiosity process" in block
    assert "Здоровье как забота" in block
    assert "do not mark this permanent process resolved" in block
    assert not integration.CURIOSITY_NO_ACTION_TRACE.exists()


def test_growth_message_contains_one_question_and_terminal_callback_marker():
    from pulse.src.integrations.sayr.health_diary import SayrHealthDiaryIntegration

    integration = SayrHealthDiaryIntegration()
    growth = SimpleNamespace(
        name="growth",
        pressure=0.8,
        source_data={
            "growth_material": {
                "id": "g1",
                "title": "Ясность — честность",
                "kind": "stable_formula",
                "notes": "говорить прямо и бережно",
                "suggested_home": "MEMORY.md",
            }
        },
    )
    decision = SimpleNamespace(
        reason="combined_threshold",
        top_drive=growth,
        top_drive_pressure_snapshot=0.8,
        total_pressure=0.8,
    )
    config = SimpleNamespace(openclaw=SimpleNamespace(message_prefix="[PULSE]"))

    message = integration.build_trigger_message(decision, config)

    assert "GROWTH CONVERSATION" in message
    assert "item: growth:g1" in message
    assert "one_question_for_lisa" in message
    assert "Show the complete reply to the user." in message
    assert "NO_REPLY" not in message and "HEARTBEAT_OK" not in message
    assert "PULSE_CONVERSATION_CALLBACK_KIND=pulse.conversation.growth:g1" in message
    assert "Drive-specific protocol:" not in message


def test_curiosity_no_open_questions_suppresses_and_discharges(monkeypatch, tmp_path):
    integration = _patch_curiosity_paths(
        monkeypatch,
        tmp_path,
        [{"id": "c1", "text": "Closed", "status": "closed"}],
    )
    decision = SimpleNamespace(top_drive=SimpleNamespace(name="curiosity", pressure=1.23))

    suppression = integration.suppress_trigger(decision, config=None)

    assert suppression is not None
    assert suppression["feedback"]["drives_addressed"] == ["curiosity"]
    assert suppression["feedback"]["decay_overrides"] == {"curiosity": 1.23}

    record = json.loads(integration.CURIOSITY_NO_ACTION_TRACE.read_text(encoding="utf-8").strip())
    assert record["drive"] == "curiosity"
    assert record["action"] == "no_action"
    assert record["discharge"] == "strong"

    block = integration._build_curiosity_block()
    assert "delivery_rule" in block
    assert "visible_reply_if_awake" in block
    assert "do not stay silent" in block
    assert "short diagnostic note" in block


def test_curiosity_contract_allows_bounded_hypothesis_creation_but_forbids_task_creation(monkeypatch, tmp_path):
    integration = _patch_curiosity_paths(
        monkeypatch,
        tmp_path,
        [{"id": "c2", "text": "Какой должна быть живая рабочая память Сэйра?", "status": "open"}],
    )

    block = integration._build_curiosity_block()

    assert "allowed_hypothesis_creation" in block
    assert "one bounded hypothesis candidate" in block
    assert "outcome` unset" in block
    assert "allowed_task_promotion" in block
    assert "no broad search" in block
    assert "no code changes" in block
    assert "no new task creation" in block
    assert "no hypothesis outcome/closure" in block
