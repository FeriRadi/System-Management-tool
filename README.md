# Multi-User Jira Reminder & Outlook Reply Tracking System

A Windows background service that, for **each configured project
manager independently**:

1. Searches their configured Jira project(s) - each with its own
   explicit JQL - for overdue, unresolved issues.
2. Groups them by assignee and sends **one** reminder email per
   assignee via that user's own Outlook Desktop account (COM
   automation).
3. Polls their Outlook inbox on their own configured interval, matches
   replies to reminders, and parses them against a **fixed, predefined
   template** (no AI/LLM anywhere in this project).
4. Computes **suggested** Jira updates (status/due date) by comparing
   the employee's reply to the live Jira issue - **read-only**. Nothing
   is ever written to Jira automatically.
5. Generates a **versioned** HTML/Excel/CSV report and emails it to the
   project manager, every time something meaningful changes.
6. Only writes to Jira when the project manager explicitly selects
   suggestions and runs the "Apply Updates" command - and even then,
   re-reads the issue first, detects conflicts, validates the
   transition, and respects terminal-status protection.

No web interface, no REST API, no GUI. Administration is a plain
command-line tool (`admin_cli.py`). The service itself
(`main.py`) is a normal background process today, structured so it can
be wrapped as a genuine Windows Service later without a rewrite.

---

## Table of contents

1. [Architecture overview](#1-architecture-overview)
2. [Folder structure](#2-folder-structure)
3. [Installation](#3-installation)
4. [Configuration files](#4-configuration-files)
5. [Database schema](#5-database-schema)
6. [User guide: setting up your first user](#6-user-guide-setting-up-your-first-user)
7. [admin_cli.py command reference](#7-admin_clipy-command-reference)
8. [Running the background service](#8-running-the-background-service)
9. [The reply template](#9-the-reply-template)
10. [Jira synchronization & manual apply workflow](#10-jira-synchronization--manual-apply-workflow)
11. [Reminder lifecycle & versioned reports](#11-reminder-lifecycle--versioned-reports)
12. [Security notes](#12-security-notes)
13. [Converting to a Windows Service later](#13-converting-to-a-windows-service-later)
14. [Troubleshooting](#14-troubleshooting)
15. [Running the tests](#15-running-the-tests)
16. [Manual steps required on Windows (checklist)](#16-manual-steps-required-on-windows-checklist)
17. [Future extensions (not implemented)](#17-future-extensions-not-implemented)

---

## 1. Architecture overview

```
┌───────────────────────────────────────────────────────────────────┐
│ main.py  (background service entrypoint)                           │
│   BackgroundService.start() -> MultiUserScheduler.start_all()      │
│   -> one UserScheduler thread PER ACTIVE USER                      │
├───────────────────────────────────────────────────────────────────┤
│ admin_cli.py (plain CLI - the ONLY administration interface)       │
│   users, credentials, projects, scheduler config, suggestions,     │
│   and the "Apply Updates" action                                   │
├───────────────────────────────────────────────────────────────────┤
│ src/scheduler/   UserScheduler, MultiUserScheduler, schedule_matcher│
│ src/workflows/   UserReminderWorkflow, UserReplyPollingWorkflow     │
│ src/jira/        JiraClient (REST), JiraSuggestionService (READ-ONLY)│
│ src/manual_apply/ ApplyUpdatesService (the ONLY Jira-write path)    │
│ src/outlook/     OutlookClient (COM), ReplyMatcher                  │
│ src/parser/      Fixed-template reply parser (no AI)                │
│ src/validation/  Reply content validation rules                     │
│ src/reporting/   UserReportGenerator (versioned HTML/Excel/CSV)      │
│ src/reminders/   Reminder lifecycle state machine                   │
│ src/security/    DPAPI credential encryption, password hashing      │
│ src/users/       UserProfile / scheduler / project config models     │
│ src/workspace/   Per-user reports/logs/templates/tmp folder tree     │
│ src/storage/     CentralDatabase - the ONE SQLite database          │
└───────────────────────────────────────────────────────────────────┘
```

**Key architectural rules (enforced, not just documented):**

- **One central SQLite database.** Every business table carries a
  `user_id` column; there is no per-user database file. Only
  `reports/`, `logs/`, `templates/`, and `tmp/` are per-user folders on
  disk (`users/<username>/...`). Logs are isolated per user via
  `src/utils/user_logging.py`: each user's dedicated scheduler thread
  attaches a filtered rotating handler for its whole lifetime, so
  every log record from that user's jobs lands in
  `users/<username>/logs/app.log`, in addition to the shared
  service-level log.
- **Never auto-write to Jira.** The scheduler and Outlook-polling
  services are strictly read-only toward Jira. `ApplyUpdatesService`
  is the *only* code path that ever calls a Jira write endpoint, and
  only when explicitly triggered with PM-selected suggestion IDs.
- **No global default JQL.** Every monitored Jira project must define
  its own JQL. A project without one is skipped, with a warning
  logged - never silently defaulted.
- **Conflict-safe, idempotent apply.** Before applying anything, the
  live Jira issue is re-read. If it changed since the suggestion was
  computed, the suggestion is flagged as a conflict and NOT applied.
  Re-running "Apply Updates" on already-applied suggestions is a safe
  no-op.
- **Background process today, Windows-Service-ready later.**
  `src/service_runner.py`'s `BackgroundService.start()`/`stop()` have no
  console or service-framework dependency, so a future
  `win32serviceutil.ServiceFramework` wrapper is a thin adapter, not a
  rewrite (see [section 13](#13-converting-to-a-windows-service-later)).
- **Credentials are never stored in plaintext.** Jira secrets are
  Windows-DPAPI-encrypted per user; application login passwords are
  salted PBKDF2 hashes. Neither is ever logged.

---

## 2. Folder structure

```
project/
  admin_cli.py            The only administration interface (CLI)
  main.py                 Background service entrypoint
  requirements.txt
  .env.example             Legacy/unused placeholders only - see below
  config/
    config.yaml             Global, non-secret configuration
    logging.yaml             (reference only; real setup is in src/utils/logging_setup.py)
  database/
    schema.sql               The single central database schema
  templates/
    reminder_email.html       Default Jinja2 reminder email template
  users/                     Created automatically per user:
    <username>/
      reports/                 Versioned HTML/Excel/CSV reports
      logs/                     This user's rotating log file
      templates/                Optional per-user email template override
      tmp/                      Scratch space
  src/
    config_loader.py          .env + config.yaml -> validated Settings
    service_runner.py          BackgroundService (start/stop/run_forever)
    models/domain.py           Shared domain models (JiraIssue, SyncResult,
                                ApplyOutcome, ParsedUpdate, ReceivedReply, ...)
    users/models.py            UserProfile, JiraProjectConfig, SchedulerSettings
    security/
      password_hashing.py        App login password hashing (PBKDF2, stdlib)
      dpapi.py                    Jira secret encryption (Windows DPAPI)
    storage/
      central_database.py         CentralDatabase - the single source of truth
    workspace/
      user_workspace.py           Per-user reports/logs/templates/tmp folders
    jira/
      client.py                   Jira REST client (search, get_issue,
                                   transitions, execute_transition, due date,
                                   comments)
      suggestion_service.py        JiraSuggestionService - READ-ONLY
    manual_apply/
      apply_service.py             ApplyUpdatesService - the ONLY Jira-write path
    outlook/
      client.py                    Outlook COM automation wrapper
      reply_matcher.py              Matches/parses/stores replies
    parser/
      reply_parser.py               Fixed-template parser (no AI)
    validation/
      validators.py                 Reply content validation rules
    reminders/
      lifecycle.py                  Reminder lifecycle state machine
    reporting/
      user_report_generator.py       Versioned per-user reports + emailing
    scheduler/
      schedule_matcher.py             Timezone-aware weekday/time matching
      user_scheduler.py                One background thread per user
      multi_user_scheduler.py           Starts/stops all users' schedulers
    workflows/
      reminder_workflow.py              Per-user "send reminders" job body
      reply_polling_workflow.py          Per-user "poll replies" job body
    utils/
      logging_setup.py                  Rotating log configuration (service-level)
      user_logging.py                    Per-user log isolation (thread-local + per-user handler)
      id_generator.py                    Reminder ID generation
  tests/                        pytest test suite (20 files)
```

---

## 3. Installation

**Prerequisites**

- Windows 11
- Python 3.12+
- Microsoft Outlook Desktop, installed and configured with each user's
  mailbox (opened at least once so the MAPI profile exists)
- Access to a Jira Server / Data Center instance via REST API, for each
  project manager

**Steps**

```powershell
git clone <this-repo>
cd project
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
```

`.env` no longer needs real Jira credentials - see [section 4](#4-configuration-files).
Each user's real Jira credentials are configured via `admin_cli.py` and
stored DPAPI-encrypted in the central database.

---

## 4. Configuration files

### `.env`

```
JIRA_BASE_URL=
JIRA_USERNAME=
JIRA_API_TOKEN=
APP_CONFIG_PATH=config/config.yaml
APP_ENVIRONMENT=dev
```

The three `JIRA_*` values are **legacy placeholders only** - they exist
solely as harmless fallback defaults inside `JiraClient`'s constructor
and are never read by the multi-user application at runtime. Leave them
blank. Real per-user Jira credentials are entered interactively (hidden
input) when you run `admin_cli.py create-user`.

### `config/config.yaml`

Non-secret, global configuration. Key sections:

```yaml
jira:
  request_timeout_seconds: 30
  max_results: 200
  verify_ssl: true

outlook:
  inbox_folder_name: "Inbox"
  reply_lookback_days: 7
  send_delay_seconds: 2

email:
  subject_prefix: "[Jira Reminder]"
  reminder_id_prefix: "REM"
  template_file: "templates/reminder_email.html"

database:
  path: "database/app.db"          # the ONE central SQLite database
  schema_file: "database/schema.sql"
  busy_timeout_ms: 5000

reports:
  no_reply_after_hours: 72          # Sent -> No Reply threshold

logging:
  level: "INFO"
  log_folder: "logs"
  max_bytes: 5242880
  backup_count: 10

validation:
  allowed_statuses: ["Completed", "In Progress", "Blocked"]
  date_format: "%Y-%m-%d"

jira_sync:
  enable_status_sync: true
  enable_due_date_sync: true
  enable_comments: true
  allow_terminal_status_override: false
  terminal_statuses: ["Done", "Closed", "Resolved", "Cancelled"]
  status_mapping:
    "Completed": "Done"
    "In Progress": "In Progress"
    "Blocked": "Blocked"
```

`jira_sync.status_mapping` maps the `Status` value an employee types in
a reply (must be one of `validation.allowed_statuses`) to the Jira
status name the suggestion service/apply service will look for a valid
transition to.

**Everything user-specific** (Jira URL/credentials, Outlook account,
projects + their JQL, scheduler days/times/timezone, report recipient)
lives in the central database, managed exclusively via `admin_cli.py` -
never in `config.yaml`.

---

## 5. Database schema

One SQLite file: `database/app.db` (path configurable via
`database.path` in `config.yaml`), created and migrated automatically
on first run of either `main.py` or `admin_cli.py`.

| Table               | Scope        | Purpose |
|----------------------|-------------|---------|
| `users`               | global       | Username, hashed app password, Jira URL/username, DPAPI-encrypted Jira secret, Outlook account, report recipient email, workspace path, timezone, active flag |
| `jira_projects`       | per-user     | Monitored project key + **its own explicit JQL** + enabled flag |
| `scheduler_jobs`      | per-user     | `send_reminders` (weekly day/time entries as JSON) and `poll_replies` (interval minutes), each with enable/disable and an optional timezone override |
| `jira_tasks`          | per-user     | Snapshot of overdue issues seen each run |
| `reminders`           | per-user     | One row per reminder email sent; tracks transport status (SENT/FAILED) AND lifecycle status (Sent/Replied/No Reply/Report Updated/Closed) |
| `replies`             | per-user     | Raw metadata for every reply email matched to a reminder |
| `parsed_updates`      | per-user     | One row per Jira-key line extracted from a reply, with validation results |
| `suggested_updates`   | per-user     | Computed (never auto-applied) current-vs-suggested Jira state, transition validity, terminal-status protection, conflict flag, and (once applied) the result |
| `reports`             | per-user     | Versioned report metadata (`version`, `trigger_reason`, file paths, email status) - never overwritten |
| `execution_logs`      | global + per-user | Audit trail of every job run |

Full DDL: `database/schema.sql`.

**Concurrency:** every connection runs in WAL journal mode (`PRAGMA
journal_mode = WAL`, `synchronous = NORMAL`), so readers (e.g. `admin_cli.py
list-suggestions`) don't block on a writer (e.g. a user's scheduler
thread), and vice versa. Report version numbers are reserved atomically
in a single statement (`CentralDatabase.reserve_report_version`), so two
overlapping report-generation runs for the same user can never be
assigned the same version - verified under real concurrent load (8
threads x 10 reservations, zero collisions).

---

## 6. User guide: setting up your first user

```powershell
python admin_cli.py create-user ^
  --username farzad ^
  --jira-url https://jira.mycompany.com ^
  --jira-username farzad.jira ^
  --report-email farzad.pm@mycompany.com ^
  --outlook-account farzad@mycompany.com ^
  --timezone Europe/Istanbul
```

You'll be prompted (hidden input, never logged):
```
Application password:
Confirm application password:
Jira password / API token:
```

This creates the user, DPAPI-encrypts the Jira secret, and creates
`users/farzad/{reports,logs,templates,tmp}/`.

**Verify the Jira connection:**
```powershell
python admin_cli.py test-connection --username farzad
```

**Add a monitored project (JQL is required - no global default):**
```powershell
python admin_cli.py add-project --username farzad --project-key SACU2802 ^
  --jql "project = SACU2802 AND resolution = Unresolved AND duedate <= now()"
```

**Configure the reminder schedule and reply-poll interval:**
```powershell
python admin_cli.py set-reminder-schedule --username farzad ^
  --entries saturday:08:00 tuesday:09:00 --timezone Europe/Istanbul

python admin_cli.py set-poll-interval --username farzad --minutes 10
```

**Try it manually before waiting for the schedule:**
```powershell
python admin_cli.py run-reminders-now --username farzad
python admin_cli.py poll-replies-now --username farzad
python admin_cli.py generate-report --username farzad
```

**Review and apply suggested Jira updates:**
```powershell
python admin_cli.py list-suggestions --username farzad
python admin_cli.py apply-updates --username farzad --suggestion-ids 1,2
```

Once satisfied, start the background service (see [section 8](#8-running-the-background-service)).

---

## 7. admin_cli.py command reference

| Command | Purpose |
|---|---|
| `create-user` | Create a user (prompts hidden for app password + Jira secret) |
| `list-users` | List all users (no secrets shown) |
| `activate-user` / `deactivate-user` | Enable/disable a user (stops their scheduler on next restart) |
| `update-jira-credentials` | Rotate a user's Jira password/API token (hidden prompt) |
| `set-timezone` | Set a user's timezone |
| `add-project` | Add/update a monitored Jira project with its own JQL |
| `remove-project` | Remove a monitored project |
| `list-projects` | List a user's projects and their JQL |
| `set-reminder-schedule` | Set weekly day:time entries, e.g. `saturday:08:00` |
| `set-poll-interval` | Set the Outlook reply-poll interval (minutes) |
| `enable-job` / `disable-job` | Enable/disable `send_reminders` or `poll_replies` |
| `list-jobs` | Show a user's scheduler configuration |
| `test-connection` | Verify a user's Jira credentials work |
| `run-reminders-now` | Manually trigger the reminder job |
| `poll-replies-now` | Manually trigger the reply-poll job |
| `generate-report` | Manually generate (and email) a new report version |
| `list-suggestions` | List pending Jira update suggestions, with conflict flags |
| `apply-updates` | Apply selected suggestion IDs to Jira (the only write action) |

Every command accepts `--user-id <N>` or `--username <name>`
(mutually exclusive). Run `python admin_cli.py <command> --help` for
full details.

---

## 8. Running the background service

```powershell
python main.py
```

Starts one independent scheduler thread per active user and blocks
until Ctrl+C. Keep this process running (Windows Task Scheduler at
logon, or a process supervisor) for unattended operation - it does not
daemonize itself. See [section 13](#13-converting-to-a-windows-service-later)
for turning this into a real Windows Service later.

If no users are configured yet, the service logs a warning and keeps
running - create at least one user with `admin_cli.py create-user`.

---

## 9. The reply template

Unchanged from the original design - strict, deterministic, no AI:

```
Task Update

Employee: <name>
Date: <YYYY-MM-DD>

| Jira Key | Status | Requested Due Date | Comment |
| SYS-231  | Completed | - | Completed yesterday |
| SYS-245  | In Progress | 2026-07-15 | Waiting for hardware |
```

`Status` must be one of `validation.allowed_statuses` in
`config.yaml`. Rows with an unrecognized key, invalid status, or badly
formatted date are still stored, but flagged so they show up in the
report's **Validation Result** column.

---

## 10. Jira synchronization & manual apply workflow

1. **Compute (read-only):** after a reply is parsed, `JiraSuggestionService`
   re-fetches the live issue, maps the employee's status to a Jira
   status via `jira_sync.status_mapping`, checks whether a valid
   transition currently exists, checks terminal-status protection, and
   compares due dates. The result is stored in `suggested_updates` -
   nothing is written to Jira.
2. **Review:** `python admin_cli.py list-suggestions --username <name>`
   shows every pending suggestion, current vs. suggested status/due
   date, and any conflict flag.
3. **Apply (the only Jira-write action):**
   `python admin_cli.py apply-updates --username <name> --suggestion-ids 1,2,3`
   - Already-applied suggestions are a safe no-op.
   - The live issue is re-read immediately before applying; if it
     changed since the suggestion was computed, it's marked as a
     **conflict** and NOT applied - the suggestion must be recomputed
     (via a fresh `poll-replies-now` or scheduled poll) and reviewed
     again.
   - The transition is re-validated live before executing.
   - Terminal statuses (`Done`/`Closed`/`Resolved`/`Cancelled`) are
     protected unless `jira_sync.allow_terminal_status_override: true`.
   - Once every suggestion tied to a reminder is applied, that
     reminder's lifecycle status becomes `Closed`.
   - A new report version (`manual_update`) is generated and emailed if
     anything was actually changed.

---

## 11. Reminder lifecycle & versioned reports

Each reminder moves through: `Sent -> Replied -> Report Updated -> Closed`,
with `No Reply` as an alternate path when nothing arrives within
`reports.no_reply_after_hours` (default 72), and a loop-back to
`Replied` if a late reply arrives after a report was already generated.
See `src/reminders/lifecycle.py` for the full state graph.

Every report generation (`generate-report`, an automated run after new
replies, or after applying updates) creates a **new version** -
previous versions' files (`users/<user>/reports/report_v<N>.{html,xlsx,csv}`)
and database rows are never overwritten. Report columns: Employee, Jira
Key, Jira Summary, Current Jira Status, Employee Reported Status,
Current Due Date, Requested Due Date, Employee Comment, Reply Time,
Reminder ID, Validation Result, Synchronization Recommendation. The
report is emailed to `report_recipient_email` with the Excel/CSV files
attached.

---

## 12. Security notes

- Jira secrets: Windows DPAPI (`win32crypt`, already a `pywin32`
  dependency), scoped to the Windows user account running the service -
  only that account, on that machine, can decrypt them.
- Application login passwords: salted PBKDF2 (stdlib `hashlib`), never
  reversible, never logged.
- Neither is ever printed, logged, or written anywhere in plaintext by
  this codebase.
- `admin_cli.py` always prompts for secrets via hidden `getpass` input.

---

## 13. Converting to a Windows Service later

`src/service_runner.py`'s `BackgroundService` has no console or
service-framework dependency in `start()`/`stop()`. A future adapter is
a thin wrapper, e.g.:

```python
import win32serviceutil
from src.service_runner import BackgroundService

class JiraReminderService(win32serviceutil.ServiceFramework):
    _svc_name_ = "JiraReminderService"
    _svc_display_name_ = "Jira Reminder & Outlook Tracking"

    def SvcDoRun(self):
        self.service = BackgroundService()
        self.service.start()
        self.service.run_forever()

    def SvcStop(self):
        self.service.stop()
```

No changes to the scheduling/workflow code are needed for this.

---

## 14. Troubleshooting

**Outlook**
- "Could not connect to Outlook" - Outlook Desktop must be installed and
  opened at least once under the same Windows account running the
  service, for each user's mailbox.
- Wrong mailbox sends/reads - check `--outlook-account` was set
  correctly for that user (`admin_cli.py list-users`).

**Jira**
- `test-connection` failing with 401 - check the username/secret
  entered via `admin_cli.py create-user` / `update-jira-credentials`.
- A project never produces reminders - run
  `python admin_cli.py list-projects --username <name>` and confirm it
  has a JQL configured; a project without JQL is skipped with a logged
  warning by design.

**Database**
- "Database is locked" - another process has `database/app.db` open;
  close any other running instance (`busy_timeout_ms` in `config.yaml`
  controls how long a write waits before failing).

**Suggestions won't apply**
- Check `list-suggestions` for a `[CONFLICT]` flag - the Jira issue
  changed since the suggestion was computed. Re-run `poll-replies-now`
  (which recomputes suggestions for any newly-processed reply) or wait
  for the next scheduled poll, then review and apply again.

---

## 15. Running the tests

```powershell
pip install -r requirements.txt
pytest --cov=src --cov-report=term-missing
```

20 test files cover: DPAPI/password hashing, the central database
(including cross-user isolation), the reply parser and validators, the
Jira client, the read-only suggestion service, the reply matcher, the
timezone-aware schedule matcher, the per-user and multi-user
schedulers, both workflow job bodies, the apply service (idempotency,
conflict detection, terminal protection, transition re-validation), the
versioned report generator, the background service entrypoint, and the
admin CLI.

---

## 16. Manual steps required on Windows (checklist)

These cannot be done from this development environment and must be
completed on the actual Windows machine that will run the service:

- [ ] Install Python 3.12+, create the venv, `pip install -r requirements.txt`
- [ ] Install and sign in to Microsoft Outlook Desktop for **each**
      project manager's mailbox that will be used; open Outlook at
      least once per account under the Windows account that will run
      the service
- [ ] Approve any one-time "A program is trying to access your Outlook
      data" security prompt that appears on first send/read
- [ ] Confirm network access to each Jira Server/Data Center instance
      from the machine (proxy/firewall rules, VPN if applicable)
- [ ] Run `python admin_cli.py create-user ...` for each project
      manager, entering real Jira credentials at the hidden prompt
- [ ] Run `python admin_cli.py test-connection --username <name>` for
      each user to confirm Jira credentials work
- [ ] Run `python admin_cli.py add-project ...` for every Jira project
      each user should monitor, **with its own JQL** - test the JQL
      directly in Jira's issue search first
- [ ] Run `python admin_cli.py set-reminder-schedule` and
      `set-poll-interval` for each user
- [ ] Do a manual dry run: `run-reminders-now`, `poll-replies-now`,
      `generate-report` for one user before trusting the schedule
- [ ] Set up `python main.py` to run persistently (Task Scheduler entry
      at logon, or a process supervisor / NSSM) since it does not
      daemonize itself
- [ ] (Optional, later) Wrap `BackgroundService` in a
      `win32serviceutil.ServiceFramework` adapter if a true Windows
      Service is required (see [section 13](#13-converting-to-a-windows-service-later))

---

## 17. Future extensions (not implemented)

Explicitly out of scope for this version, per the approved design:

- Web dashboard / REST API
- Microsoft Teams / Slack notifications
- Confluence integration
- AI-based reply parsing
- PostgreSQL support / multi-server deployment
