import logging
import sys

import structlog
from aeo_contracts.redaction import Redactor

from aeo_platform.config import runtime_redactor


class RedactingFormatter(logging.Formatter):
    """Last-mile guard for stdlib and existing Uvicorn logging handlers."""

    def __init__(self, delegate: logging.Formatter, redactor: Redactor) -> None:
        super().__init__()
        self.delegate = delegate
        self.redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        try:
            return self.redactor.text(self.delegate.format(record))
        except Exception:
            return "[log entry withheld: redaction failed]"


def redact_structured_event(redactor: Redactor):
    def process(_logger, _method_name, event_dict):
        try:
            return redactor.document(event_dict)
        except Exception:
            return {"event": "log_entry_withheld", "reason": "redaction_failed"}

    return process


def configure_logging(level: str = "INFO") -> None:
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    redactor = runtime_redactor()
    logging.basicConfig(format="%(message)s", stream=sys.stdout, level=numeric_level)
    # Uvicorn and libraries may install non-propagating handlers before startup.
    loggers = [logging.getLogger(), *logging.Logger.manager.loggerDict.values()]
    handlers = {handler for logger in loggers if isinstance(logger, logging.Logger)
                for handler in logger.handlers}
    if logging.lastResort is not None:
        handlers.add(logging.lastResort)
    for handler in handlers:
        original = handler.formatter or logging.Formatter()
        if isinstance(original, RedactingFormatter):
            original = original.delegate
        handler.setFormatter(RedactingFormatter(original, redactor))
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            redact_structured_event(redactor),
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(numeric_level),
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=True,
    )
