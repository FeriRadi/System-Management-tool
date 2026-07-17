"""Reminder lifecycle status model.

Tracks a reminder email's life independently of its transport status
(``reminders.status`` = SENT/FAILED, which only says whether the email
send itself succeeded). This is purely a bookkeeping/reporting aid - it
never triggers a Jira write.

State machine::

               ┌──────────────────────────────┐
               ▼                              │
    Sent ──► Replied ──► Report Updated ──► Closed
      │                       ▲
      └──► No Reply ──────────┘

* ``Sent``            - reminder email was sent; no reply seen yet.
* ``Replied``          - at least one reply has been matched and parsed
                         for this reminder.
* ``No Reply``         - a report was generated and this reminder is
                         still unanswered past the configured threshold
                         (see ``reporting.no_reply_after_hours`` in
                         config.yaml).
* ``Report Updated``   - the most recent report version reflects this
                         reminder's current state (Replied or No Reply).
                         A fresh reply arriving after this can move the
                         reminder back to ``Replied`` (the loop-back
                         edge above), so the next report regenerates it.
* ``Closed``           - terminal. Set once every suggestion tied to
                         this reminder's Jira keys has been applied (or
                         the PM manually closes it out).
"""
from __future__ import annotations

from enum import Enum


class ReminderLifecycleStatus(str, Enum):
    SENT = "Sent"
    REPLIED = "Replied"
    NO_REPLY = "No Reply"
    REPORT_UPDATED = "Report Updated"
    CLOSED = "Closed"


# Adjacency list of allowed (from -> {to, ...}) transitions. Any
# transition not listed here is rejected by validate_transition().
_ALLOWED_TRANSITIONS: dict[ReminderLifecycleStatus, set[ReminderLifecycleStatus]] = {
    ReminderLifecycleStatus.SENT: {
        ReminderLifecycleStatus.REPLIED,
        ReminderLifecycleStatus.NO_REPLY,
    },
    ReminderLifecycleStatus.REPLIED: {
        ReminderLifecycleStatus.REPORT_UPDATED,
    },
    ReminderLifecycleStatus.NO_REPLY: {
        ReminderLifecycleStatus.REPORT_UPDATED,
        # A late reply can still arrive while flagged No Reply.
        ReminderLifecycleStatus.REPLIED,
    },
    ReminderLifecycleStatus.REPORT_UPDATED: {
        ReminderLifecycleStatus.CLOSED,
        # A new reply after a report was generated re-opens tracking.
        ReminderLifecycleStatus.REPLIED,
    },
    ReminderLifecycleStatus.CLOSED: set(),  # terminal
}


class InvalidLifecycleTransitionError(Exception):
    """Raised when code attempts a transition that isn't in the allowed graph."""


def validate_transition(
    current: ReminderLifecycleStatus, target: ReminderLifecycleStatus
) -> None:
    """Raise :class:`InvalidLifecycleTransitionError` if moving from
    ``current`` to ``target`` isn't an allowed edge. A no-op transition
    (target == current) is always allowed (idempotent re-application)."""
    if current == target:
        return
    allowed = _ALLOWED_TRANSITIONS.get(current, set())
    if target not in allowed:
        raise InvalidLifecycleTransitionError(
            f"Cannot transition reminder lifecycle from '{current.value}' to '{target.value}'"
        )


def coerce(value: str) -> ReminderLifecycleStatus:
    """Parse a raw string (e.g. from the database) into the enum,
    raising ValueError with a clear message on an unrecognized value."""
    try:
        return ReminderLifecycleStatus(value)
    except ValueError as exc:
        raise ValueError(f"Unrecognized reminder lifecycle status: '{value}'") from exc
