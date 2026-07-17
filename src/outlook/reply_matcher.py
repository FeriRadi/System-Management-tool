"""Matches incoming Outlook messages to previously sent reminders, parses
them against the fixed reply template, validates the result, and stores
everything - all for a single user's data, scoped by ``user_id``.

Matching precedence:

1. ConversationID (Outlook's own thread identifier) against
   ``reminders.conversation_id``.
2. Reminder ID embedded in the subject line (``REM-YYYYMMDD-NNN``)
   against ``reminders.reminder_id``.

A message that matches neither is unrelated and is ignored. A message
whose EntryID has already been recorded in ``replies`` is a duplicate
and is skipped (Outlook can occasionally surface the same item more than
once during polling).

This module never contacts Jira and never writes to Jira - it is purely
Outlook-inbox-to-database plumbing, plus driving the reminder lifecycle
state machine (``Sent``/``No Reply`` -> ``Replied``).
"""
from __future__ import annotations

import logging
import re
from typing import Iterable

from src.config_loader import Settings
from src.models.domain import ParsedUpdate, ReceivedReply
from src.outlook.client import OutlookMessage
from src.parser.reply_parser import parse_reply_body, strip_html
from src.reminders.lifecycle import InvalidLifecycleTransitionError, ReminderLifecycleStatus
from src.storage.central_database import CentralDatabase
from src.validation.validators import validate_update

logger = logging.getLogger(__name__)

_REMINDER_ID_RE = re.compile(r"\bREM-\d{8}-\d{3}\b")


class ReplyMatcher:
    """Processes a batch of inbox messages for a single user."""

    def __init__(self, settings: Settings, database: CentralDatabase) -> None:
        self._settings = settings
        self._database = database

    def process_messages(self, user_id: int, messages: Iterable[OutlookMessage]) -> int:
        """Process every message in ``messages`` for ``user_id``.
        Returns the number of NEW replies that were matched and stored
        (duplicates and unrelated emails are not counted).
        """
        known_entry_ids = self._database.known_reply_entry_ids(user_id)
        processed_count = 0

        for message in messages:
            if message.entry_id in known_entry_ids:
                continue  # already processed in a previous poll

            reminder_row = self._match_to_reminder(user_id, message)
            if reminder_row is None:
                continue  # unrelated email, ignore

            self._process_single_reply(user_id, message, reminder_row)
            processed_count += 1

        return processed_count

    # ------------------------------------------------------------------
    # Matching
    # ------------------------------------------------------------------
    def _match_to_reminder(self, user_id: int, message: OutlookMessage):
        if message.conversation_id:
            match = self._database.get_reminder_by_conversation_id(user_id, message.conversation_id)
            if match:
                return match

        reminder_id = self._extract_reminder_id_from_subject(message.subject)
        if reminder_id:
            match = self._database.get_reminder_by_id(user_id, reminder_id)
            if match:
                return match

        return None

    @staticmethod
    def _extract_reminder_id_from_subject(subject: str) -> str | None:
        match = _REMINDER_ID_RE.search(subject or "")
        return match.group(0) if match else None

    # ------------------------------------------------------------------
    # Processing a single matched reply
    # ------------------------------------------------------------------
    def _process_single_reply(self, user_id: int, message: OutlookMessage, reminder_row) -> None:
        body = message.body or strip_html(message.html_body)

        reply = ReceivedReply(
            reminder_id=reminder_row["reminder_id"],
            conversation_id=message.conversation_id,
            entry_id=message.entry_id,
            sender_email=message.sender_email or "unknown@unknown.invalid",
            subject=message.subject,
            received_time=message.received_time,
            raw_body=body,
        )
        reply_id = self._database.save_reply(user_id, reply)

        parsed = parse_reply_body(body)
        if not parsed.is_valid_template:
            logger.warning(
                "Reply %s for reminder %s (user_id=%d) did not match the expected template: %s",
                message.entry_id, reminder_row["reminder_id"], user_id, parsed.parse_errors,
            )

        known_keys = set((reminder_row["jira_keys"] or "").split(","))
        validated_updates: list[ParsedUpdate] = [
            validate_update(u, known_keys, self._settings) for u in parsed.updates
        ]

        self._database.save_parsed_updates(user_id, reply_id, validated_updates)
        self._database.mark_reply_processed(reply_id)

        self._advance_lifecycle_to_replied(user_id, reminder_row["reminder_id"])

    def _advance_lifecycle_to_replied(self, user_id: int, reminder_id: str) -> None:
        """Move the reminder's lifecycle status to Replied.

        Valid from Sent or No Reply (and a no-op if already Replied,
        since transition_reminder_lifecycle treats same-state as a no-op).
        If the reminder is already Report Updated or Closed, a fresh
        reply still legitimately re-opens it back to Replied (see the
        state graph in src/reminders/lifecycle.py) - the only case that
        should never happen is Closed, which is intentionally terminal;
        if that occurs it's logged rather than raised, since a late
        reply on a closed item shouldn't crash the whole polling batch.
        """
        try:
            self._database.transition_reminder_lifecycle(
                user_id, reminder_id, ReminderLifecycleStatus.REPLIED
            )
        except InvalidLifecycleTransitionError as exc:
            logger.warning(
                "Reply received for reminder %s (user_id=%d) but its lifecycle status could not "
                "advance to Replied: %s. The reply and parsed updates were still stored.",
                reminder_id, user_id, exc,
            )
