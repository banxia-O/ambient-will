from __future__ import annotations

import importlib.util
import re
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "ambientwill-hermes-bridge.py"


def _load_bridge() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ambientwill_hermes_bridge", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _event() -> dict[str, str]:
    return {
        "event_id": "event-1",
        "idempotency_key": "key-1",
        "desire_id": "desire-1",
        "desire_revision": "1",
        "selected_urge_id": "urge-1",
        "cooldown_key": "cooldown-1",
        "message_preview": "preview",
        "delayed_until": "2026-01-01T00:00:00+00:00",
    }


def test_generate_message_uses_normal_persona_on_primary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = _load_bridge()
    calls: list[list[str]] = []

    def fake_run(
        command: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, "hello", "")

    monkeypatch.setattr(bridge.subprocess, "run", fake_run)

    assert bridge.generate_message(_event(), "session-a") == "hello"
    assert len(calls) == 1
    assert "--safe-mode" not in calls[0]
    assert calls[0][calls[0].index("-t") + 1] == "session_search"


def test_generate_message_fallback_keeps_persona_and_tool_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = _load_bridge()
    calls: list[list[str]] = []

    def fake_run(
        command: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        if len(calls) == 1:
            return subprocess.CompletedProcess(command, 1, "", "429 quota")
        return subprocess.CompletedProcess(command, 0, "hello", "")

    monkeypatch.setattr(bridge.subprocess, "run", fake_run)

    assert bridge.generate_message(_event(), "session-a") == "hello"
    assert len(calls) == 2
    assert all("--safe-mode" not in command for command in calls)
    assert all(
        command[command.index("-t") + 1] == "session_search" for command in calls
    )


def test_generate_message_rejects_verbatim_private_preview(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = _load_bridge()
    event = _event()
    monkeypatch.setattr(
        bridge.subprocess,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(
            command, 0, event["message_preview"], ""
        ),
    )

    assert bridge.generate_message(event, "session-a") is None


def test_generate_message_rejects_mechanism_leak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = _load_bridge()
    monkeypatch.setattr(
        bridge.subprocess,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(
            command, 0, "AmbientWill wake event accepted", ""
        ),
    )

    assert bridge.generate_message(_event(), "session-a") is None


@pytest.mark.parametrize(
    "output",
    [
        "Wake-event accepted",
        "__SILENT__\nExplanation",
    ],
)
def test_generate_message_rejects_boundary_variants(
    monkeypatch: pytest.MonkeyPatch,
    output: str,
) -> None:
    bridge = _load_bridge()
    monkeypatch.setattr(
        bridge.subprocess,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0, output, ""),
    )

    assert bridge.generate_message(_event(), "session-a") is None


def test_successful_delivery_marks_sent_and_reconciles_session_without_direct_feedback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = _load_bridge()
    state: dict[str, object] = {"version": 1, "events": {}}
    saves: list[str] = []
    reconciled: list[dict[str, object]] = []
    monkeypatch.setattr(bridge, "latest_weixin_session_id", lambda: "session-a")
    monkeypatch.setattr(bridge, "resolve_target", lambda: "weixin:peer-1")
    monkeypatch.setattr(
        bridge, "generate_message", lambda event, session_id: "outbound"
    )
    monkeypatch.setattr(
        bridge.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, "{}", ""),
    )
    monkeypatch.setattr(
        bridge,
        "save_state",
        lambda current: saves.append(current["events"]["event-1"]["status"]),
    )
    monkeypatch.setattr(bridge, "log", lambda _message: None)
    monkeypatch.setattr(
        bridge,
        "reconcile_hermes_sessions",
        lambda current: reconciled.append(current),
    )
    monkeypatch.setattr(
        bridge,
        "_record_feedback",
        lambda _at: pytest.fail("delivery must not directly record feedback"),
    )

    bridge.deliver(_event(), state)

    receipt = state["events"]["event-1"]
    assert receipt["status"] == "sent"
    assert receipt["session_id"] == "session-a"
    assert "sent_at" in receipt
    assert saves == ["generating", "sending", "sent"]
    assert reconciled == [state]


def test_failed_delivery_has_no_session_or_feedback_side_effects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = _load_bridge()
    state: dict[str, object] = {"version": 1, "events": {}}
    monkeypatch.setattr(bridge, "latest_weixin_session_id", lambda: "session-a")
    monkeypatch.setattr(bridge, "resolve_target", lambda: "weixin:peer-1")
    monkeypatch.setattr(
        bridge, "generate_message", lambda event, session_id: "outbound"
    )
    monkeypatch.setattr(
        bridge.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 1, "", "failed"),
    )
    monkeypatch.setattr(bridge, "save_state", lambda _state: None)
    monkeypatch.setattr(bridge, "log", lambda _message: None)
    monkeypatch.setattr(
        bridge,
        "reconcile_hermes_sessions",
        lambda _state: pytest.fail("failed send must not write a Hermes session"),
    )
    monkeypatch.setattr(
        bridge,
        "_record_feedback",
        lambda _at: pytest.fail("failed send must not record feedback"),
    )

    with pytest.raises(RuntimeError, match="delivery failed"):
        bridge.deliver(_event(), state)

    assert state["events"]["event-1"]["status"] == "delivery_unknown"


def test_repository_script_contains_no_hardcoded_weixin_recipient() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    assert re.search(r'^TARGET\s*=\s*["\']weixin:', source, re.MULTILINE) is None
    assert "AMBIENTWILL_TARGET" in source


def test_feedback_record_is_monotonic_and_older_replies_are_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = _load_bridge()
    commands: list[list[str]] = []

    def fake_run_json(command: list[str]) -> dict[str, object]:
        commands.append(command)
        if "status" in command:
            return {"last_feedback_at": "2026-01-02T00:00:00+00:00"}
        return {"ok": True}

    monkeypatch.setattr(bridge, "run_json", fake_run_json)

    bridge._record_feedback("2026-01-01T00:00:00+00:00")

    assert len(commands) == 1
    assert "status" in commands[0]


def test_suppressed_receipt_cancels_outbox_once_and_persists_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = _load_bridge()
    state: dict[str, object] = {
        "version": 1,
        "events": {"event-1": {"status": "suppressed"}},
    }
    cancelled: list[str] = []
    saves: list[dict[str, object]] = []
    monkeypatch.setattr(bridge, "_cancel_outbox", cancelled.append)
    monkeypatch.setattr(
        bridge,
        "save_state",
        lambda current: saves.append(current["events"]["event-1"].copy()),
    )

    bridge.reconcile_suppressed_outbox(state)
    bridge.reconcile_suppressed_outbox(state)

    assert cancelled == ["event-1"]
    assert state["events"]["event-1"]["outbox_state"] == "cancelled"
    assert len(saves) == 1


def test_delivery_unknown_does_not_cancel_outbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = _load_bridge()
    state: dict[str, object] = {
        "version": 1,
        "events": {"event-1": {"status": "delivery_unknown"}},
    }
    monkeypatch.setattr(
        bridge,
        "_cancel_outbox",
        lambda _event_id: pytest.fail("ambiguous delivery must remain unanswered"),
    )
    monkeypatch.setattr(
        bridge, "save_state", lambda _state: pytest.fail("must not save")
    )

    bridge.reconcile_suppressed_outbox(state)
