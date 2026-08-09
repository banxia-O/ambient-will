from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ambientwill.hermes_session_bridge import (
    append_sent_assistant,
    find_feedback_after,
    is_synthetic_user_message,
    reconcile_sent_receipts,
)


def _create_state_db(path: Path) -> None:
    with sqlite3.connect(path) as connection:
        connection.executescript(
            """
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                user_id TEXT,
                chat_id TEXT,
                started_at REAL NOT NULL,
                ended_at REAL
            );
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT,
                timestamp REAL NOT NULL,
                platform_message_id TEXT,
                display_kind TEXT
            );
            """
        )


def _session(
    path: Path,
    session_id: str,
    *,
    source: str = "weixin",
    user_id: str = "peer-1",
    started_at: float = 0,
    ended_at: float | None = None,
) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?)",
            (session_id, source, user_id, user_id, started_at, ended_at),
        )


def _message(
    path: Path,
    session_id: str,
    role: str,
    content: str,
    timestamp: float,
    *,
    display_kind: str | None = None,
) -> int:
    with sqlite3.connect(path) as connection:
        cursor = connection.execute(
            """INSERT INTO messages
               (session_id, role, content, timestamp, display_kind)
               VALUES (?, ?, ?, ?, ?)""",
            (session_id, role, content, timestamp, display_kind),
        )
        return int(cursor.lastrowid)


@pytest.mark.parametrize(
    "content",
    [
        "[ASYNC DELEGATION BATCH COMPLETE task=1]",
        "[CONTEXT COMPACTION — REFERENCE ONLY] prior context",
        "[CONTEXT COMPACTION] Summary of prior turns",
        "[CONTEXT SUMMARY]: compressed history",
        "[Your active task list was preserved across context compression] items",
    ],
)
def test_known_internal_user_prefixes_are_synthetic(content: str) -> None:
    assert is_synthetic_user_message(content)


def test_ordinary_bracketed_user_text_is_not_synthetic() -> None:
    assert not is_synthetic_user_message("[emoji] hello")


def test_indented_internal_user_prefix_is_still_synthetic() -> None:
    assert is_synthetic_user_message("  [ASYNC DELEGATION BATCH COMPLETE task=1]")


def test_assistant_message_after_send_is_not_feedback(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    _create_state_db(db_path)
    _session(db_path, "session-a")
    _message(db_path, "session-a", "assistant", "outbound", 101)

    assert find_feedback_after(db_path, "weixin", "peer-1", 100) is None


def test_real_user_message_after_send_is_feedback(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    _create_state_db(db_path)
    _session(db_path, "session-a")
    message_id = _message(db_path, "session-a", "user", "reply", 101)

    feedback = find_feedback_after(db_path, "weixin", "peer-1", 100)

    assert feedback is not None
    assert feedback.message_id == message_id
    assert feedback.session_id == "session-a"
    assert feedback.timestamp == 101


def test_synthetic_user_message_after_send_is_not_feedback(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    _create_state_db(db_path)
    _session(db_path, "session-a")
    _message(
        db_path,
        "session-a",
        "user",
        "[CONTEXT COMPACTION — REFERENCE ONLY] prior context",
        101,
    )

    assert find_feedback_after(db_path, "weixin", "peer-1", 100) is None


def test_bookkeeping_user_row_with_display_kind_is_not_feedback(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    _create_state_db(db_path)
    _session(db_path, "session-a")
    _message(
        db_path,
        "session-a",
        "user",
        "model changed",
        101,
        display_kind="model_switch",
    )

    assert find_feedback_after(db_path, "weixin", "peer-1", 100) is None


def test_feedback_search_crosses_session_rotation(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    _create_state_db(db_path)
    _session(db_path, "old-session", started_at=10, ended_at=110)
    _session(db_path, "new-session", started_at=110)
    message_id = _message(db_path, "new-session", "user", "reply", 120)

    feedback = find_feedback_after(db_path, "weixin", "peer-1", 100)

    assert feedback is not None
    assert feedback.message_id == message_id
    assert feedback.session_id == "new-session"


def test_feedback_search_ignores_other_source_and_user(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    _create_state_db(db_path)
    _session(db_path, "other-user", user_id="peer-2")
    _session(db_path, "other-source", source="cli")
    _message(db_path, "other-user", "user", "reply", 101)
    _message(db_path, "other-source", "user", "reply", 102)

    assert find_feedback_after(db_path, "weixin", "peer-1", 100) is None


class _FakeSessionDB:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def append_message(self, session_id: str, role: str, **kwargs: object) -> int:
        self.calls.append({"session_id": session_id, "role": role, **kwargs})
        return 42

    def close(self) -> None:
        return None


def test_append_uses_public_sessiondb_with_real_send_timestamp(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    _create_state_db(db_path)
    _session(db_path, "session-a")
    fake = _FakeSessionDB()
    sent_at = datetime(2026, 1, 2, 3, 4, tzinfo=UTC)

    message_id = append_sent_assistant(
        db_path,
        "session-a",
        "outbound",
        sent_at,
        "event-1",
        session_db_factory=lambda _path: fake,
    )

    assert message_id == 42
    assert fake.calls == [
        {
            "session_id": "session-a",
            "role": "assistant",
            "content": "outbound",
            "platform_message_id": "ambientwill:event-1",
            "timestamp": sent_at,
        }
    ]


def test_append_is_idempotent_by_event_id(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    _create_state_db(db_path)
    _session(db_path, "session-a")
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """INSERT INTO messages
               (session_id, role, content, timestamp, platform_message_id)
               VALUES (?, 'assistant', ?, ?, ?)""",
            ("session-a", "outbound", 100, "ambientwill:event-1"),
        )
    fake = _FakeSessionDB()

    message_id = append_sent_assistant(
        db_path,
        "session-a",
        "outbound",
        datetime.fromtimestamp(100, UTC),
        "event-1",
        session_db_factory=lambda _path: fake,
    )

    assert message_id == 1
    assert fake.calls == []


def test_reconcile_records_feedback_once_and_persists_provenance(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "state.db"
    _create_state_db(db_path)
    _session(db_path, "session-a")
    message_id = _message(db_path, "session-a", "user", "reply", 101)
    state = {
        "version": 1,
        "events": {
            "event-1": {
                "status": "sent",
                "sent_at": datetime.fromtimestamp(100, UTC).isoformat(),
                "session_id": "session-a",
            }
        },
    }
    calls: list[str] = []
    saves: list[dict[str, object]] = []

    reconcile_sent_receipts(
        state,
        db_path=db_path,
        source="weixin",
        user_id="peer-1",
        record_feedback=calls.append,
        save_state=lambda current: saves.append(current.copy()),
    )
    reconcile_sent_receipts(
        state,
        db_path=db_path,
        source="weixin",
        user_id="peer-1",
        record_feedback=calls.append,
        save_state=lambda current: saves.append(current.copy()),
    )

    receipt = state["events"]["event-1"]
    assert calls == [
        datetime.fromtimestamp(101, UTC).isoformat(timespec="microseconds")
    ]
    assert receipt["feedback_message_id"] == message_id
    assert receipt["feedback_session_id"] == "session-a"
    assert receipt["feedback_at"] == datetime.fromtimestamp(101, UTC).isoformat(
        timespec="microseconds"
    )
    assert len(saves) == 1


def test_reconcile_does_nothing_for_non_sent_receipts(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    _create_state_db(db_path)
    _session(db_path, "session-a")
    _message(db_path, "session-a", "user", "reply", 101)
    state = {
        "version": 1,
        "events": {
            "unknown": {
                "status": "delivery_unknown",
                "sent_at": "2026-01-01T00:00:00+00:00",
            },
            "quiet": {"status": "suppressed", "sent_at": "2026-01-01T00:00:00+00:00"},
        },
    }
    calls: list[str] = []

    reconcile_sent_receipts(
        state,
        db_path=db_path,
        source="weixin",
        user_id="peer-1",
        record_feedback=calls.append,
        save_state=lambda _state: pytest.fail("must not save"),
    )

    assert calls == []


def test_historical_sent_receipt_without_generated_message_only_records_feedback(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "state.db"
    _create_state_db(db_path)
    _session(db_path, "session-a")
    _message(db_path, "session-a", "user", "reply", 101)
    state = {
        "version": 1,
        "events": {
            "event-1": {
                "status": "sent",
                "sent_at": datetime.fromtimestamp(100, UTC).isoformat(),
            }
        },
    }
    fake = _FakeSessionDB()

    reconcile_sent_receipts(
        state,
        db_path=db_path,
        source="weixin",
        user_id="peer-1",
        record_feedback=lambda _at: None,
        save_state=lambda _state: None,
        session_db_factory=lambda _path: fake,
    )

    assert fake.calls == []
    assert state["events"]["event-1"]["feedback_session_id"] == "session-a"


def test_append_failure_is_fail_closed_before_feedback(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    _create_state_db(db_path)
    _session(db_path, "session-a")
    _message(db_path, "session-a", "user", "reply", 101)
    state = {
        "version": 1,
        "events": {
            "event-1": {
                "status": "sent",
                "sent_at": datetime.fromtimestamp(100, UTC).isoformat(),
                "session_id": "session-a",
                "generated_message": "outbound",
            }
        },
    }

    def broken_factory(_path: Path) -> _FakeSessionDB:
        raise RuntimeError("unavailable")

    calls: list[str] = []
    with pytest.raises(RuntimeError, match="unavailable"):
        reconcile_sent_receipts(
            state,
            db_path=db_path,
            source="weixin",
            user_id="peer-1",
            record_feedback=calls.append,
            save_state=lambda _state: None,
            session_db_factory=broken_factory,
        )

    assert calls == []
    assert "feedback_at" not in state["events"]["event-1"]


def test_receipts_reconcile_in_sent_time_order_not_event_id_order(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "state.db"
    _create_state_db(db_path)
    _session(db_path, "session-a")
    _message(db_path, "session-a", "user", "first reply", 101)
    _message(db_path, "session-a", "user", "second reply", 201)
    state = {
        "version": 1,
        "events": {
            "a-newer": {
                "status": "sent",
                "sent_at": datetime.fromtimestamp(200, UTC).isoformat(),
            },
            "z-older": {
                "status": "sent",
                "sent_at": datetime.fromtimestamp(100, UTC).isoformat(),
            },
        },
    }
    calls: list[str] = []

    reconcile_sent_receipts(
        state,
        db_path=db_path,
        source="weixin",
        user_id="peer-1",
        record_feedback=calls.append,
        save_state=lambda _state: None,
    )

    assert calls == [
        datetime.fromtimestamp(101, UTC).isoformat(timespec="microseconds"),
        datetime.fromtimestamp(201, UTC).isoformat(timespec="microseconds"),
    ]


def test_existing_feedback_marker_does_not_skip_missing_session_writeback(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "state.db"
    _create_state_db(db_path)
    _session(db_path, "session-a")
    state = {
        "version": 1,
        "events": {
            "event-1": {
                "status": "sent",
                "sent_at": datetime.fromtimestamp(100, UTC).isoformat(),
                "session_id": "session-a",
                "generated_message": "outbound",
                "feedback_at": datetime.fromtimestamp(101, UTC).isoformat(),
            }
        },
    }
    fake = _FakeSessionDB()

    reconcile_sent_receipts(
        state,
        db_path=db_path,
        source="weixin",
        user_id="peer-1",
        record_feedback=lambda _at: pytest.fail("feedback is already recorded"),
        save_state=lambda _state: None,
        session_db_factory=lambda _path: fake,
    )

    assert len(fake.calls) == 1
    assert state["events"]["event-1"]["session_message_id"] == 42
