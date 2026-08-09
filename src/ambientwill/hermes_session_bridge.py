"""Hermes transcript and real-user feedback reconciliation for delivery receipts.

All transcript reads use a read-only SQLite connection. Transcript writes go
through Hermes' public ``SessionDB.append_message`` API.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

SYNTHETIC_USER_PREFIXES = (
    "[ASYNC DELEGATION BATCH COMPLETE",
    "[CONTEXT COMPACTION",
    "[CONTEXT SUMMARY]:",
    "[Your active task list was preserved across context compression]",
)
PLATFORM_MESSAGE_PREFIX = "ambientwill:"


@dataclass(frozen=True)
class FeedbackMessage:
    """A genuine user message found after an AmbientWill delivery."""

    message_id: int
    session_id: str
    timestamp: float


class SessionDBLike(Protocol):
    def append_message(
        self,
        session_id: str,
        role: str,
        **kwargs: object,
    ) -> int: ...

    def close(self) -> None: ...


SessionDBFactory = Callable[[Path], SessionDBLike]
StateSaver = Callable[[dict[str, Any]], None]
FeedbackRecorder = Callable[[str], None]


def _readonly_connection(db_path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    return connection


def _aware_datetime(value: str | datetime) -> datetime:
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise RuntimeError("Hermes bridge timestamp must include a timezone")
    return parsed.astimezone(UTC)


def is_synthetic_user_message(content: object) -> bool:
    """Fail closed only for the explicitly known Hermes injection prefixes."""
    return isinstance(content, str) and content.lstrip().startswith(
        SYNTHETIC_USER_PREFIXES
    )


def find_feedback_after(
    db_path: Path,
    source: str,
    user_id: str,
    sent_at: float | datetime,
) -> FeedbackMessage | None:
    """Find the first genuine user reply across all matching peer sessions."""
    threshold = sent_at.timestamp() if isinstance(sent_at, datetime) else float(sent_at)
    with _readonly_connection(db_path) as connection:
        rows = connection.execute(
            """
            SELECT m.id, m.session_id, m.content, m.timestamp
              FROM messages AS m
              JOIN sessions AS s ON s.id = m.session_id
             WHERE s.source = ?
               AND (s.user_id = ? OR s.chat_id = ?)
               AND m.role = 'user'
               AND m.display_kind IS NULL
               AND m.timestamp > ?
             ORDER BY m.timestamp ASC, m.id ASC
            """,
            (source, user_id, user_id, threshold),
        ).fetchall()
    for row in rows:
        if not is_synthetic_user_message(row["content"]):
            return FeedbackMessage(
                message_id=int(row["id"]),
                session_id=str(row["session_id"]),
                timestamp=float(row["timestamp"]),
            )
    return None


def find_session_at(
    db_path: Path,
    source: str,
    user_id: str,
    timestamp: float | datetime,
) -> str | None:
    """Resolve the matching peer session that was current at a given instant."""
    instant = (
        timestamp.timestamp() if isinstance(timestamp, datetime) else float(timestamp)
    )
    with _readonly_connection(db_path) as connection:
        row = connection.execute(
            """
            SELECT id
              FROM sessions
             WHERE source = ?
               AND (user_id = ? OR chat_id = ?)
               AND started_at <= ?
               AND (ended_at IS NULL OR ended_at >= ?)
             ORDER BY started_at DESC, id DESC
             LIMIT 1
            """,
            (source, user_id, user_id, instant, instant),
        ).fetchone()
    return str(row["id"]) if row is not None else None


def _default_session_db_factory(db_path: Path) -> SessionDBLike:
    from hermes_state import SessionDB

    return SessionDB(db_path=db_path)


def append_sent_assistant(
    db_path: Path,
    session_id: str,
    content: str,
    sent_at: str | datetime,
    event_id: str,
    *,
    session_db_factory: SessionDBFactory | None = None,
) -> int:
    """Idempotently append one delivered assistant message via SessionDB."""
    platform_message_id = f"{PLATFORM_MESSAGE_PREFIX}{event_id}"
    with _readonly_connection(db_path) as connection:
        existing = connection.execute(
            """
            SELECT id
              FROM messages
             WHERE session_id = ? AND platform_message_id = ?
             ORDER BY id ASC
             LIMIT 1
            """,
            (session_id, platform_message_id),
        ).fetchone()
    if existing is not None:
        return int(existing["id"])

    factory = session_db_factory or _default_session_db_factory
    session_db = factory(db_path)
    try:
        return session_db.append_message(
            session_id,
            "assistant",
            content=content,
            platform_message_id=platform_message_id,
            timestamp=_aware_datetime(sent_at),
        )
    finally:
        session_db.close()


def reconcile_sent_receipts(
    state: dict[str, Any],
    *,
    db_path: Path,
    source: str,
    user_id: str,
    record_feedback: FeedbackRecorder,
    save_state: StateSaver,
    session_db_factory: SessionDBFactory | None = None,
) -> None:
    """Repair sent transcript rows and record each genuine reply exactly once.

    Any malformed receipt, unavailable database, append failure, feedback CLI
    failure, or state-save failure raises before later side effects. Receipts
    outside ``sent`` are ignored entirely.
    """
    events = state.get("events")
    if not isinstance(events, dict):
        raise TypeError("invalid delivery receipt state")

    def receipt_order(item: tuple[object, object]) -> tuple[float, str]:
        event_id, receipt = item
        if isinstance(receipt, dict) and isinstance(receipt.get("sent_at"), str):
            try:
                sent_timestamp = _aware_datetime(receipt["sent_at"]).timestamp()
            except (RuntimeError, TypeError, ValueError):
                sent_timestamp = float("inf")
        else:
            sent_timestamp = float("inf")
        return sent_timestamp, str(event_id)

    for event_id, receipt in sorted(events.items(), key=receipt_order):
        if not isinstance(event_id, str) or not isinstance(receipt, dict):
            continue
        if receipt.get("status") != "sent":
            continue
        sent_at_value = receipt.get("sent_at")
        if not isinstance(sent_at_value, str):
            continue
        sent_at = _aware_datetime(sent_at_value)

        generated_message = receipt.get("generated_message")
        if isinstance(generated_message, str) and generated_message:
            session_id = receipt.get("session_id")
            if not isinstance(session_id, str) or not session_id:
                session_id = find_session_at(db_path, source, user_id, sent_at)
            if session_id is None:
                raise RuntimeError(
                    f"could not resolve Hermes session for sent event {event_id}"
                )
            message_id = append_sent_assistant(
                db_path,
                session_id,
                generated_message,
                sent_at,
                event_id,
                session_db_factory=session_db_factory,
            )
            if receipt.get("session_message_id") != message_id:
                receipt["session_id"] = session_id
                receipt["session_message_id"] = message_id
                save_state(state)

        if receipt.get("feedback_at") is not None:
            continue

        feedback = find_feedback_after(db_path, source, user_id, sent_at)
        if feedback is None:
            continue
        feedback_at = datetime.fromtimestamp(feedback.timestamp, UTC).isoformat(
            timespec="microseconds"
        )
        record_feedback(feedback_at)
        receipt.update(
            feedback_at=feedback_at,
            feedback_message_id=feedback.message_id,
            feedback_session_id=feedback.session_id,
        )
        save_state(state)
