"""Creates and resolves each user's isolated workspace folder tree.

Per the revised architecture, business data lives in ONE central SQLite
database (database/app.db, scoped by `user_id` on every table - see
src/storage/central_database.py). Per-user folders on disk hold only
reports, logs, templates, and temporary files:

    users/<username>/
        reports/    -> generated HTML/Excel/CSV reports
        logs/       -> this user's rotating log file
        templates/  -> optional per-user email template override
        tmp/        -> scratch space for in-progress report generation, etc.
"""
from __future__ import annotations

from pathlib import Path


class UserWorkspace:
    """Resolves paths within one user's isolated workspace, creating the
    folder tree on first use. Does NOT manage any database - that is
    central and shared, see src/storage/central_database.py."""

    def __init__(self, project_root: Path, username: str) -> None:
        self.username = username
        self.root = project_root / "users" / username
        self.reports_dir = self.root / "reports"
        self.logs_dir = self.root / "logs"
        self.templates_dir = self.root / "templates"
        self.tmp_dir = self.root / "tmp"

    def ensure_exists(self) -> None:
        for directory in (self.reports_dir, self.logs_dir, self.templates_dir, self.tmp_dir):
            directory.mkdir(parents=True, exist_ok=True)

    @property
    def log_file_path(self) -> Path:
        return self.logs_dir / "app.log"

    def resolve_template(self, default_template_path: Path) -> Path:
        """Return this user's own email template if they have one under
        ``templates/``, otherwise fall back to the shared default
        template shipped with the application."""
        override = self.templates_dir / default_template_path.name
        return override if override.exists() else default_template_path

    @staticmethod
    def relative_path(project_root: Path, username: str) -> str:
        """The value stored in ``users.workspace_path`` - a project-root-relative
        path, so the database stays portable across machines/drive letters."""
        return str(Path("users") / username)
