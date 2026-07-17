"""Background-application entrypoint body.

This runs as a normal background process today (started from a console,
a scheduled task at logon, or any process supervisor). It is
deliberately written with no console- or service-framework-specific
code in ``start()``/``stop()``, so that converting it into a genuine
Windows Service later is a thin adapter, not a rewrite:

    # Future adapter sketch (not implemented in this module):
    class MyWindowsService(win32serviceutil.ServiceFramework):
        def SvcDoRun(self):
            self.service = BackgroundService()
            self.service.start()
            self.service.run_forever()

        def SvcStop(self):
            self.service.stop()

``main.py`` (Module 5) will call this module's :class:`BackgroundService`
directly for the plain-background-process case.
"""
from __future__ import annotations

import logging
import threading

from src.config_loader import Settings, load_settings
from src.scheduler.multi_user_scheduler import MultiUserScheduler
from src.storage.central_database import CentralDatabase
from src.utils.logging_setup import configure_logging

logger = logging.getLogger(__name__)


class BackgroundService:
    """Owns the central database connection setup and the
    :class:`~src.scheduler.multi_user_scheduler.MultiUserScheduler`.
    ``start()``/``stop()`` are idempotent and safe to call from any
    thread (e.g. a signal handler or a future Windows Service control
    callback).
    """

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or load_settings()
        configure_logging(self._settings)

        db_path = self._settings.resolve_path(self._settings.database.path)
        schema_path = self._settings.resolve_path(self._settings.database.schema_file)
        self._database = CentralDatabase(
            db_path=db_path, schema_path=schema_path, busy_timeout_ms=self._settings.database.busy_timeout_ms
        )
        self._database.initialize_schema()

        self._scheduler = MultiUserScheduler(self._settings, self._database)
        self._stop_event = threading.Event()
        self._service_execution_id: int | None = None

    @property
    def database(self) -> CentralDatabase:
        return self._database

    @property
    def scheduler(self) -> MultiUserScheduler:
        return self._scheduler

    def start(self) -> None:
        """Start every active user's scheduler thread. Returns
        immediately - the schedulers run in the background."""
        logger.info("Background service starting")
        self._service_execution_id = self._database.start_execution_log("service", user_id=None)
        self._stop_event.clear()
        self._scheduler.start_all()
        logger.info(
            "Background service started with %d active user scheduler(s) running",
            len(self._scheduler.running_user_ids),
        )

    def stop(self) -> None:
        """Stop every running scheduler thread. Safe to call even if
        ``start()`` was never called or ``stop()`` was already called."""
        logger.info("Background service stopping")
        self._scheduler.stop_all()
        if self._service_execution_id is not None:
            self._database.finish_execution_log(self._service_execution_id, "SUCCESS", "Service stopped")
            self._service_execution_id = None
        self._stop_event.set()
        logger.info("Background service stopped")

    def run_forever(self) -> None:
        """Block the calling thread until :meth:`stop` is called (e.g.
        from a Ctrl+C handler or a future Windows Service SvcStop
        callback running on another thread). Call :meth:`start` first.
        """
        try:
            while not self._stop_event.is_set():
                self._stop_event.wait(1)
        except KeyboardInterrupt:
            logger.info("Background service received KeyboardInterrupt")
        finally:
            self.stop()
