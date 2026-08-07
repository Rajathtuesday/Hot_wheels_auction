# auditlog/logging_handler.py
"""
A standard-library logging.Handler that persists log records to the
database (auditlog.models.LogEntry), wired into settings.LOGGING as a
second handler alongside the console one. This is the one file that makes
every existing logger.info()/warning() call across the project durable --
no view or service anywhere needs to know this app exists.
"""
import logging


class DatabaseLogHandler(logging.Handler):
    """Writes each emitted LogRecord as one auditlog.models.LogEntry row.

    Two deliberate defensive choices:
    - The LogEntry import happens inside emit(), not at module level.
      settings.LOGGING is built while Django is still assembling its app
      registry; importing a model at import time here would risk
      "Apps aren't loaded yet" during startup. By the time a request
      actually triggers a log call, the registry is long since ready.
    - Any failure while writing the row (e.g. a call that happens before
      migrations have run, or a genuine DB hiccup) is swallowed, never
      raised. A logging handler that can crash the request it's trying to
      log about would defeat its own purpose -- this is a safety net, it
      must never become a new way for the app to break.
    """

    def emit(self, record):
        try:
            from .models import LogEntry
            LogEntry.objects.create(
                level=record.levelname,
                logger_name=record.name,
                message=self.format(record),
            )
        except Exception:
            pass
