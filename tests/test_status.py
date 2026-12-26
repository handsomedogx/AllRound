"""Only whole-task receipts may signal that the desktop is free."""

from unittest.mock import Mock

import pytest

from allround.companion import FloatingBar
from allround.history import _merge_history
from allround.status import progress_message, state_of


def finished(key="old", state="completed"):
    return {
        "id": key,
        "conversation_id": key,
        "text": "任务",
        "status": state,
        "finished_at": "2026-11-01T11:12:13.123+00:00",
        "result": "完成",
        "error": None,
    }


def snapshot(last=None, active=None, queued=0):
    return {
        "ready": True,
        "mode": "live",
        "queue": {"queued": queued},
        "active_task": active,
        "latest_task": active or last,
        "last_finished_task": last,
    }


def running():
    return {
        "id": "active",
        "conversation_id": "active",
        "text": "正在操作",
        "status": "running",
        "events": [{"kind": "success", "message": "已点击"}],
    }


@pytest.mark.parametrize("state", ["completed", "failed", "interrupted", "cancelled"])
def test_terminal_state_remains_available_without_a_permanent_microphone_label(state):
    bar = FloatingBar.__new__(FloatingBar)
    bar._offline_since = None
    bar.mode = "live"
    bar._voice = ""
    bar.live_on = False
    bar.active = None
    bar.p = {key: key for key in ("rose", "emerald", "amber", "secondary")}
    bar.snapshot = snapshot(finished(state=state))
    assert state_of(bar.snapshot) == state
    label, _, busy, _ = bar._status_visual("")
    assert label == "" and not busy


def test_busy_outranks_successful_step_and_previous_outcome():
    active = running()
    assert state_of(snapshot()) == "idle"
    assert state_of(snapshot(finished(), queued=2)) == "queued"
    assert state_of(snapshot(finished(), active, 1)) == "running"
    assert "等待任务确认" in progress_message(active)
    active["stopping"] = True
    assert state_of(snapshot(finished(), active, 1)) == "stopping"
    assert state_of({"ready": False, "active_task": active}) == "offline"


def test_quick_tasks_and_back_to_back_updates():
    bar = FloatingBar.__new__(FloatingBar)
    bar._initialized = False
    bar._dismissed = None
    bar.history_window = bar.active = bar.last_seen = bar._reply_win = None
    bar.mode = "live"
    bar._draft = Mock()
    bar._draft.get.return_value = ""
    bar._redraw_rich_bar = Mock()
    bar._show_progress = Mock()
    bar._select_chat = Mock()
    bar._show_outcome = Mock()
    bar._apply_snapshot(snapshot(finished()))
    bar._show_outcome.assert_not_called()
    bar._apply_snapshot(snapshot(finished("short")))
    bar._apply_snapshot(snapshot(finished("short")))
    bar._show_outcome.assert_called_once_with(finished("short"))
    bar._apply_snapshot(snapshot(finished("cancelled-later", "cancelled"), running()))
    assert bar._show_outcome.call_count == 1
    bar._show_progress.assert_called_once()
    bar._apply_snapshot(snapshot(finished("active", "failed")))
    bar._show_outcome.assert_called_with(finished("active", "failed"))


def test_refresh_preserves_older_turns_and_updates_the_live_tail():
    old = [{"id": "a"}, {"id": "b", "status": "running"}]
    fresh = [{"id": "b", "status": "completed"}, {"id": "c"}]
    assert _merge_history(old, fresh) == [old[0], *fresh]
    assert _merge_history(old, [{"id": "x"}]) == [{"id": "x"}]
