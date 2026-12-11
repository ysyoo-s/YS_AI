"""Rotating application log for the console-less .exe: <data_dir>/logs/app.log.

- 1 MB x 3 backups, UTF-8 (Korean messages stay readable).
- Calling setup_app_logger() again never adds a second handler for the same file.
- A redacting filter masks API keys / tokens so they never reach the log file,
  even if an exception message happens to contain one.
"""

from __future__ import annotations

import logging
import os
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
DEFAULT_LOGGER_NAME = "ys_ai"
REDACTED = "***"

# key=value / "key": "value" pairs whose names look secret, plus well-known key shapes.
_SECRET_FIELD = re.compile(
    r"""(?ix)
    (["']?(?:geminiApiKey|groqApiKey|api[_-]?key|apikey|\bkey|token|secret|password|authorization)["']?
      \s*[:=]\s*["']?)
    ([^"'\s,&}]+)
    """
)
_SECRET_SHAPES = (
    re.compile(r"AIza[0-9A-Za-z_\-]{20,}"),  # Google API keys
    re.compile(r"gsk_[0-9A-Za-z]{20,}"),  # Groq keys
    re.compile(r"gh[pousr]_[0-9A-Za-z]{20,}"),  # GitHub tokens
    re.compile(r"(?i)bearer\s+[0-9A-Za-z._\-]{12,}"),
)


def redact_secrets(text: str) -> str:
    redacted = _SECRET_FIELD.sub(lambda m: m.group(1) + REDACTED, text)
    for pattern in _SECRET_SHAPES:
        redacted = pattern.sub(REDACTED, redacted)
    return redacted


class SecretRedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if record.exc_info:
            # Render the traceback now so it can be redacted too.
            formatter = logging.Formatter()
            message = f"{message}\n{formatter.formatException(record.exc_info)}"
            record.exc_info = None
            record.exc_text = None
        record.msg = redact_secrets(message)
        record.args = None
        return True


def log_file_path(data_dir: Path | str) -> Path:
    return Path(data_dir) / "logs" / "app.log"


def setup_app_logger(
    data_dir: Path | str,
    name: str = DEFAULT_LOGGER_NAME,
    max_bytes: int = 1_048_576,
    backup_count: int = 3,
) -> logging.Logger:
    """Attach (once) a rotating UTF-8 file handler at <data_dir>/logs/app.log."""
    path = log_file_path(data_dir)
    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)
    logger.propagate = False

    # FileHandler stores os.path.abspath(filename); compare the same way. Path.resolve() would
    # expand 8.3 short names / symlinks (e.g. RUNNER~1 on Windows CI) and never match.
    target = os.path.normcase(os.path.abspath(path))
    for handler in logger.handlers:
        if isinstance(handler, RotatingFileHandler) and os.path.normcase(handler.baseFilename) == target:
            return logger

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            path, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8", delay=True
        )
    except OSError:
        # Read-only install folder etc.: never break the app because logging failed.
        logger.addHandler(logging.NullHandler())
        return logger
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    handler.addFilter(SecretRedactingFilter())
    logger.addHandler(handler)
    return logger


def get_logger(name: str = DEFAULT_LOGGER_NAME) -> logging.Logger:
    """Logger without handlers until setup_app_logger() runs (then it writes to app.log)."""
    return logging.getLogger(name)
