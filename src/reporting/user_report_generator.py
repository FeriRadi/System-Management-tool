"""Per-user, versioned report generation (HTML/Excel/CSV), emailed to
the configured project manager.

Every call to :meth:`UserReportGenerator.generate_new_version` creates a
NEW version - previous versions' files and database rows are never
overwritten (see ``reports.version`` in ``database/schema.sql`` and
``CentralDatabase.reserve_report_version``/``finalize_report_files``).

Report columns match the approved design exactly: Employee, Jira Key,
Jira Summary, Current Jira Status, Employee Reported Status, Current Due
Date, Requested Due Date, Employee Comment, Reply Time, Reminder ID,
Validation Result, Synchronization Recommendation.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from pathlib import Path
from typing import Optional

import pandas as pd

from src.config_loader import Settings
from src.outlook.client import OutlookClient, OutlookClientError
from src.reminders.lifecycle import InvalidLifecycleTransitionError, ReminderLifecycleStatus
from src.storage.central_database import CentralDatabase
from src.users.models import UserProfile
from src.workspace.user_workspace import UserWorkspace

logger = logging.getLogger(__name__)

# Internal (raw query column) -> report display column, in the exact
# order/naming the approved design specifies.
_DISPLAY_COLUMNS: list[tuple[str, str]] = [
    ("employee", "Employee"),
    ("jira_key", "Jira Key"),
    ("summary", "Jira Summary"),
    ("current_jira_status", "Current Jira Status"),
    ("reported_status", "Employee Reported Status"),
    ("current_due_date", "Current Due Date"),
    ("requested_due_date", "Requested Due Date"),
    ("comment", "Employee Comment"),
    ("reply_time", "Reply Time"),
    ("reminder_id", "Reminder ID"),
    ("validation_result", "Validation Result"),
    ("synchronization_recommendation", "Synchronization Recommendation"),
]


class UserReportGenerator:
    """Builds and emails one new, versioned report for a single user."""

    def __init__(
        self,
        settings: Settings,
        database: CentralDatabase,
        profile: UserProfile,
        outlook_client: Optional[OutlookClient] = None,
    ) -> None:
        self._settings = settings
        self._database = database
        self._profile = profile
        self._workspace = UserWorkspace(settings.project_root, profile.username)
        self._workspace.ensure_exists()
        self._outlook = outlook_client or self._build_outlook_client(settings, profile)

    @staticmethod
    def _build_outlook_client(settings: Settings, profile: UserProfile) -> OutlookClient:
        # Local import to avoid a circular import (reminder_workflow also
        # imports from this package's siblings); this helper builds an
        # OutlookClient scoped to this user's configured mailbox.
        from src.workflows.reminder_workflow import _settings_with_outlook_account

        client = OutlookClient(settings)
        client._settings = _settings_with_outlook_account(settings, profile.outlook_account)
        return client

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def generate_new_version(self, trigger_reason: str, email_report: bool = True) -> int:
        """Generate a new report version for this user and, by default,
        email it to their configured recipient. Returns the new
        ``report_id``.

        Before building the report, advances reminder lifecycle statuses
        (see ``src/reminders/lifecycle.py``): any ``Sent`` reminder older
        than ``reports.no_reply_after_hours`` becomes ``No Reply``, and
        every ``Replied``/``No Reply`` reminder becomes ``Report Updated``
        (since this new report version now reflects its current state).

        The report's version number is reserved atomically (see
        ``CentralDatabase.reserve_report_version``) before any files are
        written, so two overlapping report-generation runs for the same
        user (e.g. a manual ``generate-report`` while the scheduler is
        also generating one) can never end up with the same version
        number.
        """
        self._advance_reminder_lifecycles()

        rows = self._database.fetch_report_rows(self._profile.user_id)
        df = self._build_dataframe(rows)

        report_id, version = self._database.reserve_report_version(self._profile.user_id, trigger_reason)
        html_path, xlsx_path, csv_path = self._write_files(df, version)

        self._database.finalize_report_files(
            report_id, html_path=str(html_path), xlsx_path=str(xlsx_path), csv_path=str(csv_path),
            row_count=len(df),
        )
        logger.info(
            "User %s: generated report version %d (trigger=%s, %d row(s))",
            self._profile.username, version, trigger_reason, len(df),
        )

        if email_report:
            self._email_report(html_path, xlsx_path, csv_path, version, trigger_reason)
            self._database.mark_report_emailed(report_id, self._profile.report_recipient_email)

        return report_id

    # ------------------------------------------------------------------
    # Reminder lifecycle advancement (Sent -> No Reply, Replied/No Reply -> Report Updated)
    # ------------------------------------------------------------------
    def _advance_reminder_lifecycles(self) -> None:
        now = datetime.now(dt_timezone.utc).replace(tzinfo=None)
        threshold = timedelta(hours=self._settings.reports.no_reply_after_hours)

        for row in self._database.list_reminders(self._profile.user_id, lifecycle_status="Sent"):
            sent_time = self._parse_sql_datetime(row["sent_time"])
            if sent_time is None or now - sent_time < threshold:
                continue
            self._safe_transition(row["reminder_id"], ReminderLifecycleStatus.NO_REPLY)

        for status in ("Replied", "No Reply"):
            for row in self._database.list_reminders(self._profile.user_id, lifecycle_status=status):
                self._safe_transition(row["reminder_id"], ReminderLifecycleStatus.REPORT_UPDATED)

    def _safe_transition(self, reminder_id: str, target: ReminderLifecycleStatus) -> None:
        try:
            self._database.transition_reminder_lifecycle(self._profile.user_id, reminder_id, target)
        except InvalidLifecycleTransitionError as exc:
            logger.debug(
                "User %s: reminder %s not transitioned to %s: %s",
                self._profile.username, reminder_id, target.value, exc,
            )

    @staticmethod
    def _parse_sql_datetime(value: Optional[str]) -> Optional[datetime]:
        if not value:
            return None
        try:
            return datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None

    # ------------------------------------------------------------------
    # DataFrame construction
    # ------------------------------------------------------------------
    def _build_dataframe(self, rows) -> pd.DataFrame:
        if not rows:
            return pd.DataFrame(columns=[display for _, display in _DISPLAY_COLUMNS])

        records = []
        for row in rows:
            record = dict(row)
            record["validation_result"] = self._format_validation_result(record)
            record["synchronization_recommendation"] = self._format_sync_recommendation(record)
            records.append(record)

        df = pd.DataFrame(records)
        for internal, _ in _DISPLAY_COLUMNS:
            if internal not in df.columns:
                df[internal] = None

        df = df[[internal for internal, _ in _DISPLAY_COLUMNS]]
        df.columns = [display for _, display in _DISPLAY_COLUMNS]
        return df

    @staticmethod
    def _format_validation_result(record: dict) -> str:
        if record.get("reported_status") is None:
            return "Pending Reply"
        if record.get("parsed_is_valid") in (1, True):
            return "Valid"
        warnings_raw = record.get("validation_warnings")
        try:
            warnings = json.loads(warnings_raw) if warnings_raw else []
        except (json.JSONDecodeError, TypeError):
            warnings = []
        return "Invalid: " + "; ".join(warnings) if warnings else "Invalid"

    @staticmethod
    def _format_sync_recommendation(record: dict) -> str:
        parts: list[str] = []

        if record.get("has_conflict"):
            details = record.get("conflict_details") or "issue changed since suggestion was computed"
            parts.append(f"CONFLICT - review required: {details}")

        if record.get("status_update_required"):
            suggested_status = record.get("suggested_status")
            if record.get("applied_at"):
                parts.append(f"Status updated to '{suggested_status}'")
            elif record.get("is_terminal_protected"):
                parts.append(f"Status change to '{suggested_status}' blocked (terminal status protection)")
            elif record.get("status_transition_valid") is False or record.get("status_transition_valid") == 0:
                parts.append(f"No valid transition currently exists to '{suggested_status}'")
            else:
                parts.append(f"Suggest updating status to '{suggested_status}'")

        if record.get("due_date_update_required"):
            suggested_due_date = record.get("suggested_due_date")
            if record.get("applied_at"):
                parts.append(f"Due date updated to '{suggested_due_date}'")
            else:
                parts.append(f"Suggest updating due date to '{suggested_due_date}'")

        if not parts:
            return "No Jira update suggested"
        return "; ".join(parts)

    # ------------------------------------------------------------------
    # File writing
    # ------------------------------------------------------------------
    def _write_files(self, df: pd.DataFrame, version: int) -> tuple[Path, Path, Path]:
        base_name = f"report_v{version}"
        html_path = self._workspace.reports_dir / f"{base_name}.html"
        xlsx_path = self._workspace.reports_dir / f"{base_name}.xlsx"
        csv_path = self._workspace.reports_dir / f"{base_name}.csv"

        df.to_csv(csv_path, index=False)
        with pd.ExcelWriter(xlsx_path, engine="openpyxl") as writer:
            df.to_excel(writer, index=False, sheet_name="Report")

        html_table = df.to_html(index=False, na_rep="", classes="reminder-report", border=0)
        html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>Jira Reminder Report - v{version}</title>
<style>
    body {{ font-family: Segoe UI, Arial, sans-serif; font-size: 13px; color: #222; }}
    table.reminder-report {{ border-collapse: collapse; width: 100%; }}
    table.reminder-report th, table.reminder-report td {{
        border: 1px solid #ccc; padding: 6px 10px; text-align: left;
    }}
    table.reminder-report th {{ background-color: #0b5394; color: #fff; }}
    table.reminder-report tr:nth-child(even) {{ background-color: #f5f7fa; }}
</style>
</head>
<body>
<h2>Jira Reminder Report - Version {version}</h2>
{html_table}
</body>
</html>"""
        html_path.write_text(html, encoding="utf-8")

        return html_path, xlsx_path, csv_path

    # ------------------------------------------------------------------
    # Emailing
    # ------------------------------------------------------------------
    def _email_report(
        self, html_path: Path, xlsx_path: Path, csv_path: Path, version: int, trigger_reason: str
    ) -> None:
        subject = f"Jira Reminder Report v{version} ({trigger_reason})"
        html_body = html_path.read_text(encoding="utf-8")
        try:
            self._outlook.send_html_email(
                to_email=self._profile.report_recipient_email,
                subject=subject,
                html_body=html_body,
                attachments=[str(xlsx_path), str(csv_path)],
            )
        except OutlookClientError:
            logger.exception(
                "User %s: failed to email report version %d to %s",
                self._profile.username, version, self._profile.report_recipient_email,
            )
