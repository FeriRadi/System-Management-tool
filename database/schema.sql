-- =============================================================================
-- Single central SQLite database (database/app.db).
--
-- Per your revised requirement, there is ONE database file for the whole
-- application - every per-user table carries a `user_id` column and all
-- per-user queries filter on it. Only reports, logs, templates, and
-- temporary files live in per-user folders on disk
-- (users/<username>/{reports,logs,templates,tmp}) - see
-- src/workspace/user_workspace.py. Nothing business-data-related is
-- stored per-user-on-disk anymore.
-- =============================================================================

PRAGMA foreign_keys = ON;

-- ---------------------------------------------------------------------------
-- users: one row per project manager / application user
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS users (
    user_id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    username                TEXT NOT NULL UNIQUE,       -- application login username
    password_hash           TEXT NOT NULL,               -- PBKDF2 hash (src/security/password_hashing.py)
    password_salt           TEXT NOT NULL,

    -- Jira connection. The secret is NEVER stored in plaintext:
    -- jira_secret_encrypted is a Windows-DPAPI-protected blob, base64-encoded,
    -- decryptable only by the same Windows user account on the same machine.
    -- See src/security/dpapi.py.
    jira_base_url            TEXT NOT NULL,
    jira_username             TEXT NOT NULL,
    jira_secret_encrypted     TEXT NOT NULL,

    outlook_account            TEXT NOT NULL,             -- REQUIRED: which Outlook account/mailbox to
                                                            -- send reminders from and monitor replies in
                                                            -- (important when multiple Outlook accounts
                                                            -- are configured on the same machine)
    report_recipient_email    TEXT NOT NULL,              -- where generated reports are emailed

    workspace_path             TEXT NOT NULL,             -- users/<username> (reports/logs/templates/tmp only)
    timezone                    TEXT NOT NULL DEFAULT 'UTC', -- IANA tz name (e.g. "Europe/Istanbul"),
                                                              -- used to interpret this user's scheduled
                                                              -- weekday/time entries and poll interval
    is_active                  INTEGER NOT NULL DEFAULT 1, -- 0/1 - disable a user without deleting them

    created_at                  TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at                   TEXT NOT NULL DEFAULT (datetime('now'))
);

-- ---------------------------------------------------------------------------
-- jira_projects: which Jira projects this user's scheduler should search,
-- EACH WITH ITS OWN EXPLICIT JQL. There is no global default JQL - if a
-- project has no jql_query configured, the reminder job skips it and
-- logs a warning (see the scheduler/workflow module that reads this
-- table; enforced in application code, not the schema, so an admin can
-- still add a project before finishing its JQL configuration).
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS jira_projects (
    project_row_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL REFERENCES users (user_id) ON DELETE CASCADE,
    project_key     TEXT NOT NULL,   -- e.g. SACU2802, BCCM0236, PEPS
    jql_query       TEXT,            -- REQUIRED for this project to actually be searched;
                                      -- NULL/empty => skipped with a warning, never defaulted
    is_enabled      INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (user_id, project_key)
);

CREATE INDEX IF NOT EXISTS idx_jira_projects_user ON jira_projects (user_id);

-- Web-managed dynamic JQL trackers.  The canonical user-profile table in
-- this application is named `users` (not `UserProfile`).
CREATE TABLE IF NOT EXISTS UserFilters (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    project_name TEXT NOT NULL,
    project_key  TEXT NOT NULL,
    jql_query    TEXT NOT NULL,
    is_active    INTEGER NOT NULL DEFAULT 1,
    created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_user_filters_user ON UserFilters (user_id);

-- ---------------------------------------------------------------------------
-- scheduler_jobs: this user's reminder schedule + Outlook polling interval.
-- Supports: enable/disable (is_enabled), configurable weekdays+time
-- (weekly_schedule_json, one or more entries), and timezone (falls back
-- to this user's `users.timezone` when NULL here).
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS scheduler_jobs (
    job_id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id                   INTEGER NOT NULL REFERENCES users (user_id) ON DELETE CASCADE,
    job_type                  TEXT NOT NULL,   -- 'send_reminders' or 'poll_replies'

    -- For 'send_reminders': one or more weekday/time pairs, e.g.
    -- [{"day": "saturday", "time": "08:00"}, {"day": "tuesday", "time": "09:00"}]
    weekly_schedule_json      TEXT,

    -- For 'poll_replies': how often (minutes) to check the Outlook inbox.
    poll_interval_minutes     INTEGER,

    -- IANA tz name override for this specific job. NULL => use this
    -- user's `users.timezone`.
    timezone                  TEXT,

    is_enabled                INTEGER NOT NULL DEFAULT 1,
    created_at                TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at                 TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_scheduler_jobs_user ON scheduler_jobs (user_id);

-- ---------------------------------------------------------------------------
-- jira_tasks: snapshot of every overdue issue seen for a user, per run
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS jira_tasks (
    task_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL REFERENCES users (user_id) ON DELETE CASCADE,
    jira_key        TEXT NOT NULL,
    project_key     TEXT NOT NULL,
    summary         TEXT NOT NULL,
    due_date        TEXT,
    assignee_email  TEXT NOT NULL,
    assignee_name   TEXT,
    status          TEXT,
    resolution      TEXT,
    fetched_at      TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (user_id, jira_key, fetched_at)
);

CREATE INDEX IF NOT EXISTS idx_jira_tasks_user ON jira_tasks (user_id);
CREATE INDEX IF NOT EXISTS idx_jira_tasks_key ON jira_tasks (user_id, jira_key);
CREATE INDEX IF NOT EXISTS idx_jira_tasks_assignee ON jira_tasks (user_id, assignee_email);

-- ---------------------------------------------------------------------------
-- reminders: one row per reminder email sent to an assignee
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS reminders (
    reminder_id        TEXT PRIMARY KEY,
    user_id            INTEGER NOT NULL REFERENCES users (user_id) ON DELETE CASCADE,
    conversation_id    TEXT,
    conversation_index TEXT,
    entry_id           TEXT,
    recipient_email    TEXT NOT NULL,
    subject            TEXT NOT NULL,
    sent_time          TEXT NOT NULL DEFAULT (datetime('now')),
    jira_keys          TEXT NOT NULL, -- comma-separated list of keys covered
    status             TEXT NOT NULL DEFAULT 'SENT', -- transport status: SENT / FAILED

    -- Lifecycle status (see src/reminders/lifecycle.py for the state
    -- machine): Sent -> Replied | No Reply -> Report Updated -> Closed.
    -- Distinct from `status` above, which only reflects whether the
    -- SEND itself succeeded.
    lifecycle_status      TEXT NOT NULL DEFAULT 'Sent',
    lifecycle_updated_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_reminders_user ON reminders (user_id);
CREATE INDEX IF NOT EXISTS idx_reminders_conversation ON reminders (user_id, conversation_id);
CREATE INDEX IF NOT EXISTS idx_reminders_recipient ON reminders (user_id, recipient_email);

-- ---------------------------------------------------------------------------
-- replies: raw metadata about every reply email that matched a reminder
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS replies (
    reply_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id           INTEGER NOT NULL REFERENCES users (user_id) ON DELETE CASCADE,
    reminder_id       TEXT REFERENCES reminders (reminder_id),
    conversation_id   TEXT,
    entry_id          TEXT NOT NULL,
    sender_email      TEXT NOT NULL,
    subject           TEXT,
    received_time     TEXT,
    raw_body          TEXT,
    processed         INTEGER NOT NULL DEFAULT 0, -- 0/1
    created_at        TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (user_id, entry_id)
);

CREATE INDEX IF NOT EXISTS idx_replies_user ON replies (user_id);
CREATE INDEX IF NOT EXISTS idx_replies_reminder ON replies (user_id, reminder_id);

-- ---------------------------------------------------------------------------
-- parsed_updates: one row per Jira-key line inside a parsed reply table
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS parsed_updates (
    update_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id             INTEGER NOT NULL REFERENCES users (user_id) ON DELETE CASCADE,
    reply_id            INTEGER NOT NULL REFERENCES replies (reply_id),
    jira_key            TEXT NOT NULL,
    status              TEXT,
    requested_due_date  TEXT,
    comment             TEXT,
    is_valid            INTEGER NOT NULL DEFAULT 1, -- 0/1
    validation_warnings TEXT, -- JSON-encoded list of warning strings
    created_at          TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_parsed_updates_user ON parsed_updates (user_id);
CREATE INDEX IF NOT EXISTS idx_parsed_updates_reply ON parsed_updates (reply_id);
CREATE INDEX IF NOT EXISTS idx_parsed_updates_key ON parsed_updates (user_id, jira_key);

-- ---------------------------------------------------------------------------
-- suggested_updates: computed current-vs-suggested Jira state for review by
-- the project manager. The scheduler/Outlook-polling services that compute
-- these rows are STRICTLY READ-ONLY toward Jira. Nothing here is ever
-- applied automatically - see src/manual_apply/apply_service.py, the ONLY
-- code path that ever writes to Jira, and only for rows a PM explicitly
-- selected via the "Apply Updates" action.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS suggested_updates (
    suggestion_id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id                  INTEGER NOT NULL REFERENCES users (user_id) ON DELETE CASCADE,
    update_id                INTEGER NOT NULL REFERENCES parsed_updates (update_id),
    jira_key                 TEXT NOT NULL,

    current_status            TEXT,
    suggested_status          TEXT,
    status_update_required    INTEGER NOT NULL DEFAULT 0, -- 0/1
    status_transition_valid   INTEGER,                     -- 0/1/NULL (NULL = not checked yet)
    status_transition_id      TEXT,                        -- Jira transition ID, if valid

    current_due_date          TEXT,
    suggested_due_date        TEXT,
    due_date_update_required  INTEGER NOT NULL DEFAULT 0, -- 0/1

    is_terminal_protected      INTEGER NOT NULL DEFAULT 0, -- 0/1 - current status is terminal
    computed_at                 TEXT NOT NULL DEFAULT (datetime('now')),

    -- Conflict detection: ApplyUpdatesService always re-reads the issue
    -- from Jira immediately before applying. If the LIVE current
    -- status/due date no longer match current_status/current_due_date
    -- above (i.e. someone/something changed the issue in Jira since this
    -- suggestion was computed), the update is NOT applied - has_conflict
    -- is set instead, and the PM must have the suggestion recomputed and
    -- review the fresh values before it can be applied.
    has_conflict                INTEGER NOT NULL DEFAULT 0, -- 0/1
    conflict_details             TEXT,

    -- Populated only after a PM explicitly applies this suggestion via
    -- ApplyUpdatesService. NULL means "not yet applied".
    applied_at                   TEXT,
    applied_result                TEXT  -- JSON: {"status_action": ..., "due_date_action": ..., "details": [...]}
);

CREATE INDEX IF NOT EXISTS idx_suggested_updates_user ON suggested_updates (user_id);
CREATE INDEX IF NOT EXISTS idx_suggested_updates_update ON suggested_updates (update_id);
CREATE INDEX IF NOT EXISTS idx_suggested_updates_key ON suggested_updates (user_id, jira_key);
CREATE INDEX IF NOT EXISTS idx_suggested_updates_unapplied ON suggested_updates (user_id, applied_at);

-- ---------------------------------------------------------------------------
-- reports: one row per generated report version (HTML/Excel/CSV set).
-- The files themselves live under users/<username>/reports/ - only
-- metadata (paths, counts, email status) is centralized here.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS reports (
    report_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL REFERENCES users (user_id) ON DELETE CASCADE,
    version         INTEGER NOT NULL,  -- 1, 2, 3... per user; previous versions' files are kept, never overwritten
    trigger_reason  TEXT NOT NULL DEFAULT 'scheduled', -- 'scheduled' | 'new_reply' | 'validation_result' | 'manual_update'
    generated_at    TEXT NOT NULL DEFAULT (datetime('now')),
    html_path       TEXT,
    xlsx_path       TEXT,
    csv_path        TEXT,
    row_count       INTEGER NOT NULL DEFAULT 0,
    emailed_at      TEXT,   -- NULL until successfully emailed to the PM
    emailed_to      TEXT,
    UNIQUE (user_id, version)
);

CREATE INDEX IF NOT EXISTS idx_reports_user ON reports (user_id);

-- ---------------------------------------------------------------------------
-- execution_logs: audit trail of every job run, for every user, plus
-- service-level events (user_id NULL = background-service-level, e.g.
-- "service started").
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS execution_logs (
    execution_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER REFERENCES users (user_id) ON DELETE SET NULL,
    job_name        TEXT NOT NULL, -- send_reminders / poll_replies / generate_report / apply_updates / service
    started_at      TEXT NOT NULL DEFAULT (datetime('now')),
    finished_at     TEXT,
    status          TEXT NOT NULL DEFAULT 'RUNNING', -- RUNNING / SUCCESS / FAILED
    details         TEXT
);

CREATE INDEX IF NOT EXISTS idx_execution_logs_user ON execution_logs (user_id);
