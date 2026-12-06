import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

from pulse.src.core.config import PulseConfig
from pulse.src.core.daemon import PulseDaemon
from pulse.src.drives.engine import Drive
from pulse.src.evaluator.priority import TriggerDecision
from pulse.src.integrations.sayr.git_pulse import (
    analyze_git_drive,
    execute_git_maintenance,
)
from pulse.src.integrations.sayr.health_diary import SayrHealthDiaryIntegration


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True,
    )


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test")
    (repo / "tracked.txt").write_text("initial\n", encoding="utf-8")
    _git(repo, "add", "tracked.txt")
    _git(repo, "commit", "-m", "initial")
    return repo


def _decision(repo_path: str, repo_name: str = "workspace") -> TriggerDecision:
    drive = Drive(name=f"{repo_name}_git", category=f"{repo_name}_git", pressure=2.0, weight=1.0)
    drive.source_data["git"] = {
        "repo_name": repo_name,
        "repo_path": repo_path,
        "reasons": ["dirty_worktree"],
        "pressure_dirty": True,
        "stale_push": False,
        "commits_ahead": 0,
        "commits_behind": 0,
    }
    return TriggerDecision(
        should_trigger=True,
        reason=f"single_drive_threshold: {repo_name}_git",
        total_pressure=2.0,
        top_drive=drive,
    )


def test_analyze_git_drive_returns_commit_needed_with_files(tmp_path):
    repo = _repo(tmp_path)
    (repo / "tracked.txt").write_text("changed\n", encoding="utf-8")
    (repo / "new.txt").write_text("new\n", encoding="utf-8")

    action = analyze_git_drive(_decision(str(repo)))

    assert action is not None
    assert action.kind == "commit_needed"
    assert action.headline == "ЗАКОММИТЬ ВОТ ЭТО РЕПО"
    assert action.dirty_files == ["tracked.txt", "new.txt"]


def test_executor_fails_closed_for_directory_that_is_not_a_git_repo(tmp_path):
    repo = tmp_path / "not-a-repo"
    repo.mkdir()

    result = execute_git_maintenance(
        _decision(str(repo)), receipt_dir=tmp_path / "receipts",
    )

    assert result is not None
    assert result.outcome == "blocked"
    assert result.resolves_drive is False


def test_executor_commits_only_safe_workspace_additions(tmp_path):
    repo = _repo(tmp_path)
    (repo / "tracked.txt").write_text("keep uncommitted\n", encoding="utf-8")
    (repo / "memory").mkdir()
    (repo / "memory" / "2026-08-30.md").write_text("new memory\n", encoding="utf-8")
    (repo / "memory" / "empty.md").write_text("", encoding="utf-8")
    (repo / "other.md").write_text("outside allowlist\n", encoding="utf-8")

    result = execute_git_maintenance(
        _decision(str(repo)), receipt_dir=tmp_path / "receipts",
    )

    assert result is not None
    assert result.outcome == "committed_partial"
    assert result.resolves_drive is False
    assert result.committed_files == ["memory/2026-08-30.md"]
    assert set(result.remaining_files) == {"tracked.txt", "other.md"}
    assert result.deleted_files == ["memory/empty.md"]
    assert "- deleted_empty_files:\n  - memory/empty.md" in result.as_message()
    assert _git(repo, "show", "--format=", "--name-only", "HEAD").stdout.strip() == "memory/2026-08-30.md"
    assert Path(result.receipt_path).exists()


def test_executor_commits_modified_workspace_dreams_file(tmp_path):
    repo = _repo(tmp_path)
    (repo / "DREAMS.md").write_text("before\n", encoding="utf-8")
    _git(repo, "add", "DREAMS.md")
    _git(repo, "commit", "-m", "add dreams")
    (repo / "DREAMS.md").write_text("after\n", encoding="utf-8")

    result = execute_git_maintenance(_decision(str(repo)), receipt_dir=tmp_path / "receipts")

    assert result is not None
    assert result.outcome == "committed"
    assert result.committed_files == ["DREAMS.md"]
    assert _git(repo, "show", "HEAD:DREAMS.md").stdout == "after\n"


def test_executor_deletes_only_direct_untracked_empty_memory_markdown(tmp_path):
    repo = _repo(tmp_path)
    memory = repo / "memory"
    (memory / "nested").mkdir(parents=True)
    (memory / "empty.md").write_text("", encoding="utf-8")
    (memory / "nested" / "empty.md").write_text("", encoding="utf-8")
    (memory / "empty.txt").write_text("", encoding="utf-8")
    (memory / "link.md").symlink_to("missing-target.md")
    (memory / "note.md").write_text("note\n", encoding="utf-8")

    result = execute_git_maintenance(_decision(str(repo)), receipt_dir=tmp_path / "receipts")

    assert result is not None
    assert result.deleted_files == ["memory/empty.md"]
    assert not (memory / "empty.md").exists()
    assert (memory / "nested" / "empty.md").exists()
    assert (memory / "empty.txt").exists()
    assert (memory / "link.md").is_symlink()
    assert result.committed_files == ["memory/note.md"]


def test_executor_commits_obsidian_markdown_and_resolves_clean_repo(tmp_path):
    repo = _repo(tmp_path)
    (repo / "Дневник").mkdir()
    (repo / "Дневник" / "мысль.md").write_text("текст\n", encoding="utf-8")

    result = execute_git_maintenance(
        _decision(str(repo), "obsidian"), receipt_dir=tmp_path / "receipts",
    )

    assert result is not None
    assert result.outcome == "committed"
    assert result.resolves_drive is True
    assert result.committed_files == ["Дневник/мысль.md"]
    assert _git(repo, "status", "--short").stdout == ""


def test_executor_leaves_obsidian_authorized_review_files_for_sayr(tmp_path):
    repo = _repo(tmp_path)
    (repo / "health_diary").mkdir()
    (repo / "lair" / "recipes").mkdir(parents=True)
    (repo / "health_diary" / "2026-09-20.md").write_text("private\n", encoding="utf-8")
    (repo / "lair" / "recipes" / "bread-cooked-together.md").write_text("private\n", encoding="utf-8")
    (repo / "unknown.md").write_text("unknown\n", encoding="utf-8")

    result = execute_git_maintenance(_decision(str(repo), "obsidian"), receipt_dir=tmp_path / "receipts")

    assert result is not None
    assert result.outcome == "committed_partial"
    assert result.committed_files == ["unknown.md"]
    assert set(result.authorized_review_files) == {
        "health_diary/2026-09-20.md", "lair/recipes/bread-cooked-together.md",
    }
    assert result.remaining_files == [
        "health_diary/2026-09-20.md", "lair/recipes/bread-cooked-together.md",
    ]
    message = result.as_message()
    assert "authorized_files_for_sayr_review:" in message
    assert "inspect_all_remaining_files_semantically_before_treating_any_as_a_user_decision" in message
    assert "remaining_files_for_sayr_review:" not in message


def test_executor_omits_lisa_decision_section_for_only_authorized_obsidian_files(tmp_path):
    repo = _repo(tmp_path)
    (repo / "health_diary").mkdir()
    (repo / "health_diary" / "2026-09-20.md").write_text("private\n", encoding="utf-8")

    result = execute_git_maintenance(_decision(str(repo), "obsidian"), receipt_dir=tmp_path / "receipts")

    assert result is not None
    assert result.outcome == "no_safe_slice"
    assert result.remaining_files == ["health_diary/2026-09-20.md"]
    message = result.as_message()
    assert "authorized_files_for_sayr_review:" in message
    assert "remaining_files_for_sayr_review:" not in message
    assert "perform_bounded_read_only_diagnosis_now" in message


def test_result_message_distinguishes_allowlist_limit_from_remaining_review(tmp_path):
    repo = _repo(tmp_path)
    (repo / "health_diary").mkdir()
    (repo / "health_diary" / "note.md").write_text("private\n", encoding="utf-8")
    (repo / "unknown.bin").write_bytes(b"unknown")

    result = execute_git_maintenance(_decision(str(repo), "obsidian"), receipt_dir=tmp_path / "receipts")

    assert result is not None
    message = result.as_message()
    assert "authorized_files_for_sayr_review:" in message
    assert "remaining_files_for_sayr_review:" in message
    assert "inspect_all_remaining_files_semantically_before_treating_any_as_a_user_decision" in message


def test_executor_deletes_only_empty_memory_files_and_resolves_clean_repo(tmp_path):
    repo = _repo(tmp_path)
    memory = repo / "memory"
    memory.mkdir()
    (memory / "empty-one.md").write_text("", encoding="utf-8")
    (memory / "empty-two.md").write_text("", encoding="utf-8")

    result = execute_git_maintenance(_decision(str(repo)), receipt_dir=tmp_path / "receipts")

    assert result is not None
    assert result.outcome == "cleaned"
    assert result.resolves_drive is True
    assert result.committed_files == []
    assert result.deleted_files == ["memory/empty-one.md", "memory/empty-two.md"]
    assert result.remaining_files == []
    assert "deleted_empty_files:" in result.as_message()
    assert _git(repo, "status", "--short").stdout == ""


def test_executor_preserves_trailing_spaces_and_accepts_ordinary_large_markdown(tmp_path):
    repo = _repo(tmp_path)
    (repo / "memory").mkdir()
    content = "Markdown hard break  \n" + ("x" * (600 * 1024)) + "\n"
    note = repo / "memory" / "large.md"
    note.write_text(content, encoding="utf-8")

    result = execute_git_maintenance(
        _decision(str(repo)), receipt_dir=tmp_path / "receipts",
    )

    assert result is not None
    assert result.outcome == "committed"
    assert result.committed_files == ["memory/large.md"]
    assert _git(repo, "show", "HEAD:memory/large.md").stdout == content


def test_executor_stages_topic_map_only_for_exact_note_companions(tmp_path):
    def prepare(root: Path, *, unrelated_change: bool) -> tuple[Path, list[str]]:
        root.mkdir()
        repo = _repo(root)
        garden = repo / "semantic-garden" / "sayr-thoughts"
        garden.mkdir(parents=True)
        note_paths = [
            "semantic-garden/sayr-thoughts/first.md",
            "semantic-garden/sayr-thoughts/second.md",
        ]
        families = [
            {
                "id": "first",
                "runtime_hint": "keep",
                "touch_count": 3,
                "last_touched_at": "2026-08-01T00:00:00Z",
            },
            {
                "id": "second",
                "runtime_hint": "keep",
                "touch_count": 7,
                "last_touched_at": "2026-08-02T00:00:00Z",
            },
        ]
        topic_map = garden / "topic-map.json"
        topic_map.write_text(
            json.dumps({"schema": "test", "families": families}, ensure_ascii=False, indent=2)
            + "\n",
            encoding="utf-8",
        )
        _git(repo, "add", "semantic-garden/sayr-thoughts/topic-map.json")
        _git(repo, "commit", "-m", "add topic map")
        texts = ["first result", "second result"]
        for relative_path, text in zip(note_paths, texts, strict=True):
            (repo / relative_path).write_text(text + "\n", encoding="utf-8")
        updated = json.loads(topic_map.read_text(encoding="utf-8"))
        for index, family in enumerate(updated["families"]):
            stamp = f"2026-09-02T00:00:0{index}Z"
            family.update({
                "touch_count": family["touch_count"] + 1,
                "last_touched_at": stamp,
                "last_meaningful_result": texts[index],
                "last_result_source": note_paths[index],
                "last_result_at": stamp,
            })
        if unrelated_change:
            updated["families"][0]["runtime_hint"] = "changed"
        topic_map.write_text(
            json.dumps(updated, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return repo, note_paths

    valid_repo, valid_notes = prepare(tmp_path / "valid", unrelated_change=False)
    valid = execute_git_maintenance(
        _decision(str(valid_repo)), receipt_dir=tmp_path / "valid-receipts",
    )

    assert valid is not None
    assert valid.outcome == "committed"
    assert valid.resolves_drive is True
    assert valid.committed_files == sorted([
        *valid_notes,
        "semantic-garden/sayr-thoughts/topic-map.json",
    ])
    assert _git(valid_repo, "status", "--short").stdout == ""

    invalid_repo, invalid_notes = prepare(tmp_path / "invalid", unrelated_change=True)
    invalid = execute_git_maintenance(
        _decision(str(invalid_repo)), receipt_dir=tmp_path / "invalid-receipts",
    )

    assert invalid is not None
    assert invalid.outcome == "committed_partial"
    assert invalid.resolves_drive is False
    assert invalid.committed_files == invalid_notes
    assert invalid.remaining_files == ["semantic-garden/sayr-thoughts/topic-map.json"]
    assert _git(invalid_repo, "diff", "--name-only").stdout.strip() == (
        "semantic-garden/sayr-thoughts/topic-map.json"
    )


def test_executor_fails_closed_when_index_is_not_empty(tmp_path):
    repo = _repo(tmp_path)
    (repo / "memory").mkdir()
    (repo / "memory" / "new.md").write_text("new\n", encoding="utf-8")
    (repo / "staged.txt").write_text("staged\n", encoding="utf-8")
    _git(repo, "add", "staged.txt")

    result = execute_git_maintenance(
        _decision(str(repo)), receipt_dir=tmp_path / "receipts",
    )

    assert result is not None
    assert result.outcome == "blocked"
    assert result.resolves_drive is False
    assert _git(repo, "diff", "--cached", "--name-only").stdout.strip() == "staged.txt"
    assert "memory/new.md" not in _git(repo, "diff", "--cached", "--name-only").stdout


def test_sayr_receives_result_only_after_deterministic_execution(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    (repo / "memory").mkdir()
    (repo / "memory" / "new.md").write_text("new\n", encoding="utf-8")
    decision = _decision(str(repo))
    integration = SayrHealthDiaryIntegration()
    monkeypatch.setattr(
        "pulse.src.integrations.sayr.git_pulse.DEFAULT_RECEIPT_DIR",
        tmp_path / "receipts",
    )

    suppression = integration.suppress_trigger(decision, PulseConfig())
    message = integration.build_trigger_message(decision, PulseConfig())

    assert suppression is None
    assert "GIT RESULT" in message
    assert "deterministic_no_model" in message
    assert "GIT ACTION" not in message
    assert "analyze_in_settings_context" in message
    assert "bounded read-only diagnosis" in message
    assert "actual repo, remote, destination" in message
    assert "Authorization is limited to its explicitly verified scope and destination" in message
    assert "does not override protective halts or uncertainty or grant blanket Git mutation authority" in message
    assert "send_only_to_the_verified_destination" in message
    assert "Before proposing any commit or push to a publicly accessible destination" in message
    assert "verify repository and remote visibility" in message
    assert "inspect the exact candidate changes for credentials, secrets, and personal/private information" in message
    assert "do not echo sensitive values" in message
    assert "Do not ask for publication approval until after this review" in message
    assert "Preserve drafts" in message
    assert "do not treat the webhook itself as authorization" in message
    assert "current conversation context and verified authorization" in message
    assert "If another actor or automation already recovered" in message
    assert "No permission, a failure relay, or ahead/behind counts alone" in message
    assert "never merely repeat" not in message
    assert "exact action, destination, and preserved work" in message
    assert "public_destination_preflight" in message
    assert decision.top_drive.source_data["git_maintenance_result"]["outcome"] == "committed"


def test_clean_repo_is_resolved_without_agent_wake(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    decision = _decision(str(repo))
    monkeypatch.setattr(
        "pulse.src.integrations.sayr.git_pulse.DEFAULT_RECEIPT_DIR",
        tmp_path / "receipts",
    )

    suppression = SayrHealthDiaryIntegration().suppress_trigger(decision, PulseConfig())

    assert suppression is not None
    assert suppression["reason"] == "git preflight: clean repo"
    assert suppression["feedback"]["drives_addressed"] == ["workspace_git"]


def test_http_202_does_not_decay_unresolved_git_drive(tmp_path):
    decision = _decision(str(_repo(tmp_path)))
    decision.top_drive.source_data["git_maintenance_result"] = {
        "outcome": "no_safe_slice",
        "resolves_drive": False,
    }
    daemon = PulseDaemon.__new__(PulseDaemon)
    daemon.drives = Mock()

    daemon._apply_trigger_drive_outcome(decision, delivery_success=True)

    daemon.drives.on_trigger_success.assert_not_called()
    daemon.drives.on_trigger_failure.assert_not_called()


def test_terminal_git_receipt_resolves_drive_even_if_delivery_fails(tmp_path):
    decision = _decision(str(_repo(tmp_path)))
    decision.top_drive.source_data["git_maintenance_result"] = {
        "outcome": "committed",
        "resolves_drive": True,
    }
    daemon = PulseDaemon.__new__(PulseDaemon)
    daemon.drives = Mock()

    daemon._apply_trigger_drive_outcome(decision, delivery_success=False)

    daemon.drives.on_trigger_success.assert_called_once_with(decision)
    daemon.drives.on_trigger_failure.assert_not_called()


def test_executor_excludes_generated_workspace_files_and_preserves_local_bytes(tmp_path):
    repo = _repo(tmp_path)
    files = {
        "memory/source.md": "# Memory\nA personal observation.  \n",
        "memory/dreaming/BOOTSTRAP.md": "# Bootstrap\nPersonal dreaming rules.\n",
        "memory/dreaming/new-report.md": "# A fresh report\nGenerated processing output.\n",
        "memory/day-notes/new.md": "# Daily assembly\nAssembled text.\n",
        "memory/.dreams/new.md": "# Session corpus\nMigrated index.\n",
        "memory/chat.md": "# Export\n" + "preface\n" * 1200 + "user: hi\nassistant: hello\n",
        "memory/empty-export.md": "# Session\n- **Session Key**: example\n- **Session ID**: 123\n",
        "memory/process.md": "# Deep Sleep 2026-12-06\nReport body\n",
        "semantic-garden/sayr-thoughts/chat.md": "# Conversation\n**пользователь**: привет\n**ассистент**: привет\n",
        "semantic-garden/sayr-thoughts/note.md": "# Note\nExample said: ‘keep this thought’.\n",
    }
    for relative, content in files.items():
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    before = {relative: (repo / relative).read_bytes() for relative in files}
    result = execute_git_maintenance(_decision(str(repo)), receipt_dir=tmp_path / "receipts")
    assert result is not None
    assert set(result.committed_files) == {
        "memory/source.md", "memory/dreaming/BOOTSTRAP.md", "semantic-garden/sayr-thoughts/note.md",
    }
    tracked = set(_git(repo, "ls-files").stdout.splitlines())
    assert tracked == {"tracked.txt", *result.committed_files}
    assert {relative: (repo / relative).read_bytes() for relative in files} == before


def test_obsidian_dialogue_note_keeps_existing_policy(tmp_path):
    repo = _repo(tmp_path)
    (repo / "dialogue.md").write_text("user: hi\nassistant: hello\n", encoding="utf-8")
    result = execute_git_maintenance(_decision(str(repo), "obsidian"), receipt_dir=tmp_path / "receipts")
    assert result is not None
    assert result.committed_files == ["dialogue.md"]
