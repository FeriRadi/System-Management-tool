"""Background service entrypoint.

Run with:

    python main.py

This starts one independent scheduler thread per active user (see
src/scheduler/multi_user_scheduler.py) and blocks until interrupted
(Ctrl+C). It is a plain background process today; converting it into a
genuine Windows Service later only requires a thin
win32serviceutil.ServiceFramework adapter that calls
BackgroundService.start()/stop() - see src/service_runner.py's docstring
for the adapter sketch. No rewrite of this module or the scheduling
logic is needed for that.

Before running this for the first time, create at least one user with
admin_cli.py (see README.md):

    python admin_cli.py create-user --username farzad ...
"""
from __future__ import annotations

import logging
import sys

from src.service_runner import BackgroundService

logger = logging.getLogger(__name__)


def main() -> int:
    service = BackgroundService()

    if not service.database.list_active_user_ids():
        logger.warning(
            "No active users are configured yet. The service will keep running, but no "
            "reminders will be sent and no replies will be polled until at least one user "
            "is created with 'python admin_cli.py create-user ...'."
        )

    service.start()
    service.run_forever()  # blocks until Ctrl+C; stop() is called internally
    return 0


if __name__ == "__main__":
    sys.exit(main())
