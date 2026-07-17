"""Access layer for the single central application database
(database/app.db).

Per the revised architecture, there is exactly ONE SQLite file for the
entire application. User-management tables (``users``, ``jira_projects``,
``scheduler_jobs``) and every business-data table (``jira_tasks``,
``reminders``, ``replies``, ``parsed_updates``, ``suggested_updates``,
``reports``, ``execution_logs``) all live here, with business tables
carrying a ``user_id`` column that every query filters on. This keeps
per-user data logically isolated without needing per-user database
files - only reports/logs/templates/temp files stay on a per-user path
on disk (see ``src/workspace/user_workspace.py``).

This module intentionally does NOT contain any code that writes to
Jira - it only stores/retrieves rows. Jira reads happen in
``src/jira/client.py``; the only Jira WRITE path in the whole
application is ``src/manual_apply/apply_service.py``.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

from src.models.domain import JiraIssue, ParsedUpdate, ReceivedReply, ReminderEmail
from src.reminders.lifecycle import ReminderLifecycleStatus, coerce, validate_transition
from src.security.dpapi import decrypt_secret, encrypt_secret
from src.security.password_hashing import hash_password, verify_password
from src.users.models import JiraProjectConfig, SchedulerSettings, UserProfile, WeeklyScheduleEntry

logger = logging.getLogger(__name__)


class CentralDatabaseError(Exception):
    """Raised for unrecoverable central-database failures."""


class CentralDatabase:
    """Repository for the entire application's data: users, their Jira
    project/scheduler configuration, and all per-user business data,
    every business row scoped by ``user_id``."""

    def __init__(self, db_path: Path, schema_path: Path, busy_timeout_ms: int = 5000) -> None:
        self._db_path = db_path
        self._schema_path = schema_path
        self._busy_timeout_ms = busy_timeout_ms
        self._db_path.parent.mkdir(parents=True, exist_ok=True)

    def initialize_schema(self) -> None:
        if not self._schema_path.exists():
            raise CentralDatabaseError(f"Schema file not found: {self._schema_path}")
        schema_sql = self._schema_path.read_text(encoding="utf-8")
        with self._connect() as conn:
            try:
                conn.executescript(schema_sql)
                self._run_web_platform_migrations(conn)
            except sqlite3.Error as exc:
                raise CentralDatabaseError("Failed to initialize database schema") from exc
        logger.info("Central database schema initialized at %s", self._db_path)

    @staticmethod
    def _run_web_platform_migrations(conn: sqlite3.Connection) -> None:
        """Apply additive migrations needed by the multi-user web workspace.

        The original application calls its account table ``users`` (rather
        than ``UserProfile``).  It is the canonical UserProfile store, so the
        foreign key below deliberately targets it instead of creating a second
        source of truth for user accounts.
        """
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(users)")}
        if "email" not in columns:
            conn.execute("ALTER TABLE users ADD COLUMN email TEXT")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS UserFilters (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                project_name TEXT NOT NULL,
                project_key TEXT NOT NULL,
                jql_query TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_user_filters_user ON UserFilters(user_id)"
        )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        try:
            conn = sqlite3.connect(str(self._db_path), timeout=self._busy_timeout_ms / 1000)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            # WAL mode lets readers proceed concurrently with a single
            # writer instead of the whole database file being locked for
            # the duration of a write (the default rollback-journal
            # behavior) - important here since several users' scheduler
            # threads, plus admin_cli.py, may all be reading/writing this
            # one central database at the same time. WAL is a persistent,
            # one-time property of the database file, so setting it on
            # every connection is a fast no-op once already enabled.
            conn.execute("PRAGMA journal_mode = WAL")
            # Safe to relax from the default FULL synchronous level when
            # using WAL: still durable across application crashes, only
            # trades away protection against an OS crash/power loss at
            # the exact moment of a checkpoint - an acceptable tradeoff
            # for this workload in exchange for meaningfully less disk
            # I/O per write.
            conn.execute("PRAGMA synchronous = NORMAL")
        except sqlite3.OperationalError as exc:
            raise CentralDatabaseError(f"Could not open database at {self._db_path}: {exc}") from exc

        try:
            yield conn
            conn.commit()
        except sqlite3.OperationalError as exc:
            conn.rollback()
            message = str(exc).lower()
            if "locked" in message or "busy" in message:
                raise CentralDatabaseError(
                    "Database is locked/busy - another process or thread is writing to it "
                    "and the busy timeout was exceeded"
                ) from exc
            raise CentralDatabaseError(f"Database operation failed: {exc}") from exc
        except sqlite3.Error as exc:
            conn.rollback()
            raise CentralDatabaseError(f"Database operation failed: {exc}") from exc
        finally:
            conn.close()

    # ==================================================================
    # User management
    # ==================================================================
    def create_user(
        self,
        username: str,
        app_password: str,
        jira_base_url: str,
        jira_username: str,
        jira_secret: str,
        report_recipient_email: str,
        workspace_path: str,
        outlook_account: str,
        timezone: str = "UTC",
    ) -> int:
        """Create a new user. The app password is hashed (never stored
        plaintext); the Jira secret is DPAPI-encrypted (never stored
        plaintext). Neither is ever logged.

        ``outlook_account`` is REQUIRED - which Outlook mailbox/account
        this user's reminders are sent from and replies are read from.
        This matters as soon as more than one Outlook account is
        configured on the machine running the service.
        """
        if not outlook_account:
            raise ValueError(
                "outlook_account is required - specify which Outlook mailbox/account "
                "this user's reminders and replies use."
            )

        password_hash, password_salt = hash_password(app_password)
        jira_secret_encrypted = encrypt_secret(jira_secret)

        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO users
                    (username, password_hash, password_salt, jira_base_url, jira_username,
                     jira_secret_encrypted, outlook_account, report_recipient_email,
                     workspace_path, timezone)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    username, password_hash, password_salt, jira_base_url, jira_username,
                    jira_secret_encrypted, outlook_account, report_recipient_email,
                    workspace_path, timezone,
                ),
            )
            user_id = int(cur.lastrowid)
        logger.info("Created user '%s' (user_id=%d)", username, user_id)
        return user_id

    def update_jira_credentials(self, user_id: int, jira_base_url: str, jira_username: str, jira_secret: str) -> None:
        jira_secret_encrypted = encrypt_secret(jira_secret)
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE users
                SET jira_base_url = ?, jira_username = ?, jira_secret_encrypted = ?, updated_at = datetime('now')
                WHERE user_id = ?
                """,
                (jira_base_url, jira_username, jira_secret_encrypted, user_id),
            )
        logger.info("Updated Jira credentials for user_id=%d (secret not logged)", user_id)

    def verify_app_login(self, username: str, app_password: str) -> Optional[int]:
        """Return the user_id if the app password is correct, else None.
        Never logs the password."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT user_id, password_hash, password_salt FROM users WHERE username = ? AND is_active = 1",
                (username,),
            ).fetchone()

        if row is None:
            return None
        if verify_password(app_password, row["password_hash"], row["password_salt"]):
            return int(row["user_id"])
        return None

    def verify_user_credentials(self, username: str, password: str) -> Optional[dict[str, object]]:
        """Validate a web login and return safe session fields only.

        Passwords are verified against the existing PBKDF2 ``password_hash``
        and ``password_salt`` columns; neither credentials nor Jira secrets
        are returned to the caller.
        """
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT user_id, username, password_hash, password_salt,
                       COALESCE(email, report_recipient_email) AS email
                FROM users
                WHERE username = ? AND is_active = 1
                """,
                (username,),
            ).fetchone()
        if row is None or not verify_password(password, row["password_hash"], row["password_salt"]):
            return None
        return {"id": int(row["user_id"]), "username": row["username"], "email": row["email"]}

    def get_user_profile(self, user_id: int) -> Optional[UserProfile]:
        """Load a fully resolved :class:`UserProfile`, including the
        DECRYPTED Jira secret. The caller is responsible for keeping this
        object in memory only for as long as needed."""
        with self._connect() as conn:
            user_row = conn.execute(
                "SELECT * FROM users WHERE user_id = ? AND is_active = 1", (user_id,)
            ).fetchone()
            if user_row is None:
                return None

            project_rows = conn.execute(
                "SELECT project_key, jql_query, is_enabled FROM jira_projects "
                "WHERE user_id = ? ORDER BY project_key",
                (user_id,),
            ).fetchall()

            job_rows = conn.execute(
                "SELECT * FROM scheduler_jobs WHERE user_id = ? AND is_enabled = 1", (user_id,)
            ).fetchall()

        jira_secret = decrypt_secret(user_row["jira_secret_encrypted"])

        reminder_schedule: list[WeeklyScheduleEntry] = []
        # None = not configured, or explicitly disabled (is_enabled=0) -
        # never silently defaulted to some interval. Job rows are only
        # loaded here when is_enabled=1 (see the query above), so a
        # disabled 'poll_replies' job simply never sets this.
        poll_interval: Optional[int] = None
        job_timezone: Optional[str] = None
        for job in job_rows:
            if job["job_type"] == "send_reminders" and job["weekly_schedule_json"]:
                for entry in json.loads(job["weekly_schedule_json"]):
                    reminder_schedule.append(WeeklyScheduleEntry(**entry))
            elif job["job_type"] == "poll_replies" and job["poll_interval_minutes"]:
                poll_interval = int(job["poll_interval_minutes"])
            if job["timezone"]:
                job_timezone = job["timezone"]

        user_timezone = user_row["timezone"] or "UTC"

        return UserProfile(
            user_id=int(user_row["user_id"]),
            username=user_row["username"],
            jira_base_url=user_row["jira_base_url"],
            jira_username=user_row["jira_username"],
            jira_secret=jira_secret,
            outlook_account=user_row["outlook_account"],
            report_recipient_email=user_row["report_recipient_email"],
            workspace_path=user_row["workspace_path"],
            timezone=user_timezone,
            jira_projects=[
                JiraProjectConfig(
                    project_key=r["project_key"], jql_query=r["jql_query"], is_enabled=bool(r["is_enabled"])
                )
                for r in project_rows
            ],
            scheduler=SchedulerSettings(
                reminder_schedule=reminder_schedule,
                reply_poll_interval_minutes=poll_interval,
                # A job-level timezone override wins; otherwise fall back
                # to the user's own timezone.
                timezone=job_timezone or user_timezone,
            ),
            is_active=bool(user_row["is_active"]),
        )

    def list_active_user_ids(self) -> list[int]:
        with self._connect() as conn:
            rows = conn.execute("SELECT user_id FROM users WHERE is_active = 1").fetchall()
            return [int(r["user_id"]) for r in rows]

    def list_active_users(self) -> list[sqlite3.Row]:
        """Return safe, lightweight rows for every active user."""
        with self._connect() as conn:
            return conn.execute(
                "SELECT user_id, username, COALESCE(email, report_recipient_email) AS email "
                "FROM users WHERE is_active = 1 ORDER BY username"
            ).fetchall()

    # ==================================================================
    # Dynamic web-managed JQL filters
    # ==================================================================
    def add_user_filter(self, user_id: int, project_name: str, project_key: str, jql_query: str) -> int:
        """Add a JQL tracker owned by exactly one user."""
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO UserFilters (user_id, project_name, project_key, jql_query) "
                "VALUES (?, ?, ?, ?)",
                (user_id, project_name.strip(), project_key.strip().upper(), jql_query.strip()),
            )
            return int(cursor.lastrowid)

    def get_user_filters(self, user_id: int) -> list[sqlite3.Row]:
        """Fetch both active and inactive filters belonging to ``user_id``."""
        with self._connect() as conn:
            return conn.execute(
                "SELECT id, user_id, project_name, project_key, jql_query, is_active, created_at "
                "FROM UserFilters WHERE user_id = ? ORDER BY id DESC",
                (user_id,),
            ).fetchall()

    def list_users_summary(self) -> list[sqlite3.Row]:
        """Lightweight listing for the admin CLI (no secrets)."""
        with self._connect() as conn:
            return conn.execute(
                "SELECT user_id, username, jira_base_url, jira_username, report_recipient_email, "
                "is_active, created_at FROM users ORDER BY username"
            ).fetchall()

    def set_user_active(self, user_id: int, is_active: bool) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET is_active = ?, updated_at = datetime('now') WHERE user_id = ?",
                (int(is_active), user_id),
            )

    # ==================================================================
    # Jira projects (each with its own optional JQL)
    # ==================================================================
    def add_or_update_project(
        self, user_id: int, project_key: str, jql_query: Optional[str] = None, is_enabled: bool = True
    ) -> None:
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT project_row_id FROM jira_projects WHERE user_id = ? AND project_key = ?",
                (user_id, project_key),
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE jira_projects SET jql_query = ?, is_enabled = ? WHERE project_row_id = ?",
                    (jql_query, int(is_enabled), existing["project_row_id"]),
                )
            else:
                conn.execute(
                    "INSERT INTO jira_projects (user_id, project_key, jql_query, is_enabled) "
                    "VALUES (?, ?, ?, ?)",
                    (user_id, project_key, jql_query, int(is_enabled)),
                )

    def remove_project(self, user_id: int, project_key: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM jira_projects WHERE user_id = ? AND project_key = ?", (user_id, project_key)
            )

    def list_projects(self, user_id: int) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM jira_projects WHERE user_id = ? ORDER BY project_key", (user_id,)
            ).fetchall()

    def set_user_timezone(self, user_id: int, timezone: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET timezone = ?, updated_at = datetime('now') WHERE user_id = ?",
                (timezone, user_id),
            )

    # ==================================================================
    # Scheduler jobs
    # ==================================================================
    def set_reminder_schedule(
        self, user_id: int, entries: list[WeeklyScheduleEntry], timezone: Optional[str] = None
    ) -> None:
        schedule_json = json.dumps([e.model_dump() for e in entries])
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT job_id FROM scheduler_jobs WHERE user_id = ? AND job_type = 'send_reminders'",
                (user_id,),
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE scheduler_jobs SET weekly_schedule_json = ?, timezone = ?, "
                    "updated_at = datetime('now') WHERE job_id = ?",
                    (schedule_json, timezone, existing["job_id"]),
                )
            else:
                conn.execute(
                    "INSERT INTO scheduler_jobs (user_id, job_type, weekly_schedule_json, timezone) "
                    "VALUES (?, 'send_reminders', ?, ?)",
                    (user_id, schedule_json, timezone),
                )

    def set_reply_poll_interval(
        self, user_id: int, minutes: int, timezone: Optional[str] = None
    ) -> None:
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT job_id FROM scheduler_jobs WHERE user_id = ? AND job_type = 'poll_replies'",
                (user_id,),
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE scheduler_jobs SET poll_interval_minutes = ?, timezone = ?, "
                    "updated_at = datetime('now') WHERE job_id = ?",
                    (minutes, timezone, existing["job_id"]),
                )
            else:
                conn.execute(
                    "INSERT INTO scheduler_jobs (user_id, job_type, poll_interval_minutes, timezone) "
                    "VALUES (?, 'poll_replies', ?, ?)",
                    (user_id, minutes, timezone),
                )

    def set_job_enabled(self, user_id: int, job_type: str, is_enabled: bool) -> None:
        """Enable/disable a specific job type ('send_reminders' or
        'poll_replies') for a user without deleting its configuration."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE scheduler_jobs SET is_enabled = ?, updated_at = datetime('now') "
                "WHERE user_id = ? AND job_type = ?",
                (int(is_enabled), user_id, job_type),
            )

    def list_scheduler_jobs(self, user_id: int) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM scheduler_jobs WHERE user_id = ? ORDER BY job_type", (user_id,)
            ).fetchall()

    # ==================================================================
    # jira_tasks
    # ==================================================================
    def save_jira_tasks(self, user_id: int, project_key: str, issues: list[JiraIssue]) -> None:
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT OR IGNORE INTO jira_tasks
                    (user_id, jira_key, project_key, summary, due_date, assignee_email,
                     assignee_name, status, resolution)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        user_id, i.jira_key, project_key, i.summary, i.due_date, i.assignee_email,
                        i.assignee_display_name, i.status, i.resolution,
                    )
                    for i in issues
                ],
            )

    # ==================================================================
    # reminders
    # ==================================================================
    def count_reminders_sent_today(self, user_id: int) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "SELECT COUNT(*) AS cnt FROM reminders WHERE user_id = ? AND date(sent_time) = date('now')",
                (user_id,),
            )
            return int(cur.fetchone()["cnt"])

    def save_reminder(self, user_id: int, reminder: ReminderEmail) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO reminders
                    (reminder_id, user_id, conversation_id, conversation_index, entry_id,
                     recipient_email, subject, sent_time, jira_keys, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    reminder.reminder_id, user_id, reminder.conversation_id, reminder.conversation_index,
                    reminder.entry_id, reminder.recipient_email, reminder.subject,
                    reminder.sent_time.isoformat(sep=" ", timespec="seconds"),
                    ",".join(reminder.jira_keys), reminder.status,
                ),
            )

    def get_reminder_by_id(self, user_id: int, reminder_id: str) -> Optional[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM reminders WHERE user_id = ? AND reminder_id = ?", (user_id, reminder_id)
            ).fetchone()

    def get_reminder_by_conversation_id(self, user_id: int, conversation_id: str) -> Optional[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM reminders WHERE user_id = ? AND conversation_id = ?",
                (user_id, conversation_id),
            ).fetchone()

    def list_reminders(self, user_id: int, lifecycle_status: Optional[str] = None) -> list[sqlite3.Row]:
        with self._connect() as conn:
            if lifecycle_status:
                return conn.execute(
                    "SELECT * FROM reminders WHERE user_id = ? AND lifecycle_status = ? "
                    "ORDER BY sent_time DESC",
                    (user_id, lifecycle_status),
                ).fetchall()
            return conn.execute(
                "SELECT * FROM reminders WHERE user_id = ? ORDER BY sent_time DESC", (user_id,)
            ).fetchall()

    def transition_reminder_lifecycle(self, user_id: int, reminder_id: str, target_status: ReminderLifecycleStatus) -> None:
        """Move a reminder's lifecycle status forward, validating the
        transition against the allowed state graph (src/reminders/lifecycle.py).
        Raises :class:`~src.reminders.lifecycle.InvalidLifecycleTransitionError`
        if the transition isn't allowed - callers should let that
        propagate (it indicates a logic bug, not a normal runtime
        condition) rather than silently swallowing it.
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT lifecycle_status FROM reminders WHERE user_id = ? AND reminder_id = ?",
                (user_id, reminder_id),
            ).fetchone()
            if row is None:
                raise CentralDatabaseError(f"No reminder '{reminder_id}' found for user_id={user_id}")

            current = coerce(row["lifecycle_status"])
            validate_transition(current, target_status)

            conn.execute(
                "UPDATE reminders SET lifecycle_status = ?, lifecycle_updated_at = datetime('now') "
                "WHERE user_id = ? AND reminder_id = ?",
                (target_status.value, user_id, reminder_id),
            )
        logger.info(
            "Reminder %s (user_id=%d) lifecycle: %s -> %s",
            reminder_id, user_id, current.value, target_status.value,
        )

    # ==================================================================
    # replies / parsed_updates (read-only w.r.t. Jira - purely storage)
    # ==================================================================
    def known_reply_entry_ids(self, user_id: int) -> set[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT entry_id FROM replies WHERE user_id = ?", (user_id,)
            ).fetchall()
            return {row["entry_id"] for row in rows}

    def list_replies(self, user_id: int) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM replies WHERE user_id = ? ORDER BY reply_id ASC", (user_id,)
            ).fetchall()

    def save_reply(self, user_id: int, reply: ReceivedReply) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO replies
                    (user_id, reminder_id, conversation_id, entry_id, sender_email,
                     subject, received_time, raw_body, processed)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    user_id, reply.reminder_id, reply.conversation_id, reply.entry_id,
                    reply.sender_email, reply.subject,
                    reply.received_time.isoformat(sep=" ", timespec="seconds") if reply.received_time else None,
                    reply.raw_body,
                ),
            )
            return int(cur.lastrowid)

    def mark_reply_processed(self, reply_id: int) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE replies SET processed = 1 WHERE reply_id = ?", (reply_id,))

    def save_parsed_updates(self, user_id: int, reply_id: int, updates: list[ParsedUpdate]) -> list[int]:
        update_ids = []
        with self._connect() as conn:
            for u in updates:
                cur = conn.execute(
                    """
                    INSERT INTO parsed_updates
                        (user_id, reply_id, jira_key, status, requested_due_date, comment,
                         is_valid, validation_warnings)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        user_id, reply_id, u.jira_key, u.status, u.requested_due_date, u.comment,
                        int(u.is_valid), json.dumps(u.validation_warnings),
                    ),
                )
                update_ids.append(int(cur.lastrowid))
        return update_ids

    def list_parsed_updates_for_reply(self, user_id: int, reply_id: int) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM parsed_updates WHERE user_id = ? AND reply_id = ? ORDER BY update_id ASC",
                (user_id, reply_id),
            ).fetchall()

    # ==================================================================
    # suggested_updates (computed by the read-only suggestion service;
    # never written to Jira from here - see src/manual_apply/)
    # ==================================================================
    def save_suggested_update(self, user_id: int, update_id: int, suggestion: dict) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO suggested_updates
                    (user_id, update_id, jira_key, current_status, suggested_status,
                     status_update_required, status_transition_valid, status_transition_id,
                     current_due_date, suggested_due_date, due_date_update_required,
                     is_terminal_protected)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id, update_id, suggestion["jira_key"],
                    suggestion.get("current_status"), suggestion.get("suggested_status"),
                    int(suggestion.get("status_update_required", False)),
                    suggestion.get("status_transition_valid"),
                    suggestion.get("status_transition_id"),
                    suggestion.get("current_due_date"), suggestion.get("suggested_due_date"),
                    int(suggestion.get("due_date_update_required", False)),
                    int(suggestion.get("is_terminal_protected", False)),
                ),
            )
            return int(cur.lastrowid)

    def get_pending_suggestions(self, user_id: int) -> list[sqlite3.Row]:
        """Suggestions that have not yet been applied - what the admin CLI's
        review/apply screen lists."""
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM suggested_updates WHERE user_id = ? AND applied_at IS NULL "
                "ORDER BY suggestion_id ASC",
                (user_id,),
            ).fetchall()

    def get_suggestion_by_id(self, user_id: int, suggestion_id: int) -> Optional[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM suggested_updates WHERE user_id = ? AND suggestion_id = ?",
                (user_id, suggestion_id),
            ).fetchone()

    def mark_suggestion_applied(self, suggestion_id: int, applied_result: dict) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE suggested_updates SET applied_at = datetime('now'), applied_result = ? "
                "WHERE suggestion_id = ?",
                (json.dumps(applied_result), suggestion_id),
            )

    def mark_suggestion_conflict(self, suggestion_id: int, conflict_details: str) -> None:
        """Flag a suggestion as conflicting with Jira's live state (the
        issue changed since the suggestion was computed). Deliberately
        does NOT set applied_at - a conflicted suggestion is still
        "pending" but must be recomputed and re-reviewed by the PM
        before it can ever be applied. See src/manual_apply/apply_service.py.
        """
        with self._connect() as conn:
            conn.execute(
                "UPDATE suggested_updates SET has_conflict = 1, conflict_details = ? WHERE suggestion_id = ?",
                (conflict_details, suggestion_id),
            )
        logger.warning("Suggestion %d flagged as conflicting: %s", suggestion_id, conflict_details)

    # ==================================================================
    # reports (versioned - every significant change generates a NEW
    # version; previous versions' files and rows are never overwritten)
    # ==================================================================
    def reserve_report_version(self, user_id: int, trigger_reason: str) -> tuple[int, int]:
        """Atomically claim the next report version number for a user and
        insert a placeholder row for it (empty file paths, zero rows).

        This exists to close a race: computing "the next version" and
        inserting the report row used to be two separate round trips
        (``get_next_report_version()`` then ``save_report()``), so two
        report-generation runs for the same user overlapping in time
        could both compute the same "next" version and the second
        ``INSERT`` would fail on the ``UNIQUE(user_id, version)``
        constraint. Here, the version is computed with a subquery INSIDE
        the same INSERT statement, in the same transaction - SQLite
        serializes writers, so a second concurrent caller's INSERT
        blocks (up to the busy timeout) until the first commits, and
        then correctly computes the next version including that just-
        inserted row. No two calls can ever be assigned the same version.

        Call :meth:`finalize_report_files` once the report's files have
        been written using the returned version number. Returns
        ``(report_id, version)``.
        """
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO reports (user_id, version, trigger_reason, row_count)
                SELECT :user_id, COALESCE(MAX(version), 0) + 1, :trigger_reason, 0
                FROM reports WHERE user_id = :user_id
                """,
                {"user_id": user_id, "trigger_reason": trigger_reason},
            )
            report_id = int(cur.lastrowid)
            row = conn.execute(
                "SELECT version FROM reports WHERE report_id = ?", (report_id,)
            ).fetchone()
            version = int(row["version"])
        return report_id, version

    def finalize_report_files(
        self,
        report_id: int,
        html_path: Optional[str],
        xlsx_path: Optional[str],
        csv_path: Optional[str],
        row_count: int,
    ) -> None:
        """Fill in the file paths/row count for a report row previously
        reserved by :meth:`reserve_report_version`."""
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE reports
                SET html_path = ?, xlsx_path = ?, csv_path = ?, row_count = ?
                WHERE report_id = ?
                """,
                (html_path, xlsx_path, csv_path, row_count, report_id),
            )

    def mark_report_emailed(self, report_id: int, emailed_to: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE reports SET emailed_at = datetime('now'), emailed_to = ? WHERE report_id = ?",
                (emailed_to, report_id),
            )

    def get_latest_report(self, user_id: int) -> Optional[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM reports WHERE user_id = ? ORDER BY version DESC LIMIT 1", (user_id,)
            ).fetchone()

    def list_report_versions(self, user_id: int) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM reports WHERE user_id = ? ORDER BY version DESC", (user_id,)
            ).fetchall()

    def fetch_report_rows(self, user_id: int) -> list[sqlite3.Row]:
        """One row per (employee, jira task) combining reminder, reply,
        validation, and suggestion status, scoped to a single user.

        Every scheduled reminder run inserts a fresh ``jira_tasks``
        snapshot for each still-overdue issue (and can re-mention the
        same key in a new ``reminders`` row), so this deliberately
        selects only the LATEST snapshot/reminder/reply per Jira key -
        without this, the report would accumulate a duplicate,
        increasingly stale row for every issue on every past run instead
        of showing its current state once.
        """
        query = """
            WITH latest_task AS (
                SELECT jt.*
                FROM jira_tasks jt
                WHERE jt.user_id = :user_id
                  AND jt.fetched_at = (
                      SELECT MAX(jt2.fetched_at) FROM jira_tasks jt2
                      WHERE jt2.user_id = jt.user_id AND jt2.jira_key = jt.jira_key
                  )
            ),
            latest_reminder AS (
                SELECT lt.jira_key AS jira_key, r.reminder_id AS reminder_id, r.sent_time AS sent_time
                FROM latest_task lt
                JOIN reminders r
                    ON r.user_id = :user_id
                   AND instr(',' || r.jira_keys || ',', ',' || lt.jira_key || ',') > 0
                WHERE r.sent_time = (
                    SELECT MAX(r2.sent_time) FROM reminders r2
                    WHERE r2.user_id = :user_id
                      AND instr(',' || r2.jira_keys || ',', ',' || lt.jira_key || ',') > 0
                )
            ),
            latest_reply AS (
                SELECT lrem.jira_key AS jira_key, rep.reply_id AS reply_id, rep.received_time AS received_time
                FROM latest_reminder lrem
                JOIN replies rep ON rep.user_id = :user_id AND rep.reminder_id = lrem.reminder_id
                WHERE rep.received_time = (
                    SELECT MAX(rep2.received_time) FROM replies rep2
                    WHERE rep2.user_id = :user_id AND rep2.reminder_id = lrem.reminder_id
                )
            )
            SELECT
                lt.assignee_name        AS employee,
                lt.jira_key             AS jira_key,
                lt.summary              AS summary,
                lt.status               AS current_jira_status,
                lt.due_date             AS current_due_date,
                lrem.reminder_id        AS reminder_id,
                lrem.sent_time          AS reminder_sent_time,
                pu.status               AS reported_status,
                pu.requested_due_date   AS requested_due_date,
                pu.comment              AS comment,
                pu.is_valid             AS parsed_is_valid,
                pu.validation_warnings  AS validation_warnings,
                lreply.received_time    AS reply_time,
                su.suggested_status     AS suggested_status,
                su.suggested_due_date   AS suggested_due_date,
                su.status_update_required AS status_update_required,
                su.due_date_update_required AS due_date_update_required,
                su.status_transition_valid AS status_transition_valid,
                su.is_terminal_protected AS is_terminal_protected,
                su.has_conflict          AS has_conflict,
                su.conflict_details       AS conflict_details,
                su.applied_at            AS applied_at,
                CASE WHEN lreply.reply_id IS NOT NULL THEN 'Yes' ELSE 'No' END AS reply_received
            FROM latest_task lt
            LEFT JOIN latest_reminder lrem ON lrem.jira_key = lt.jira_key
            LEFT JOIN latest_reply lreply ON lreply.jira_key = lt.jira_key
            LEFT JOIN parsed_updates pu
                ON pu.user_id = :user_id AND pu.reply_id = lreply.reply_id AND pu.jira_key = lt.jira_key
            LEFT JOIN suggested_updates su
                ON su.user_id = :user_id AND su.update_id = pu.update_id
            ORDER BY employee, lt.jira_key
        """
        with self._connect() as conn:
            return conn.execute(query, {"user_id": user_id}).fetchall()

    def get_reminder_id_for_update(self, user_id: int, update_id: int) -> Optional[str]:
        """Trace a parsed_updates row back to the reminder it originated
        from (update -> reply -> reminder), for reminder-lifecycle closure."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT rem.reminder_id AS reminder_id
                FROM parsed_updates pu
                JOIN replies rep ON rep.reply_id = pu.reply_id AND rep.user_id = pu.user_id
                JOIN reminders rem ON rem.reminder_id = rep.reminder_id AND rem.user_id = pu.user_id
                WHERE pu.user_id = ? AND pu.update_id = ?
                """,
                (user_id, update_id),
            ).fetchone()
            return row["reminder_id"] if row else None

    def all_suggestions_applied_for_reminder(self, user_id: int, reminder_id: str) -> bool:
        """True if every suggestion tied to this reminder's Jira keys has
        been applied. Used to decide whether a reminder's lifecycle can
        move to Closed. Returns False if there are no suggestions at all
        (nothing to close on yet)."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT su.applied_at AS applied_at
                FROM suggested_updates su
                JOIN parsed_updates pu ON pu.update_id = su.update_id AND pu.user_id = su.user_id
                JOIN replies rep ON rep.reply_id = pu.reply_id AND rep.user_id = pu.user_id
                WHERE su.user_id = ? AND rep.reminder_id = ?
                """,
                (user_id, reminder_id),
            ).fetchall()
        if not rows:
            return False
        return all(row["applied_at"] is not None for row in rows)

    # ==================================================================
    # execution_logs
    # ==================================================================
    def start_execution_log(self, job_name: str, user_id: Optional[int] = None) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO execution_logs (user_id, job_name, status) VALUES (?, ?, 'RUNNING')",
                (user_id, job_name),
            )
            return int(cur.lastrowid)

    def finish_execution_log(self, execution_id: int, status: str, details: str = "") -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE execution_logs
                SET finished_at = datetime('now'), status = ?, details = ?
                WHERE execution_id = ?
                """,
                (status, details, execution_id),
            )
