from __future__ import annotations

import logging
from collections.abc import Iterable
from logging.handlers import RotatingFileHandler
from pathlib import Path


class RedactingFormatter(logging.Formatter):
    def __init__(self, fmt: str, datefmt: str, sensitive_values: Iterable[str]) -> None:
        super().__init__(fmt, datefmt=datefmt)
        self.sensitive_values = tuple(
            value for value in sensitive_values if value
        )

    def format(self, record: logging.LogRecord) -> str:
        message = super().format(record)
        for value in self.sensitive_values:
            message = message.replace(value, "[REDACTED]")
        return message


def setup_logging(
    log_file: Path,
    verbose: bool = False,
    sensitive_values: Iterable[str] = (),
) -> None:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    level = logging.DEBUG if verbose else logging.INFO
    formatter = RedactingFormatter(
        "%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        sensitive_values=sensitive_values,
    )

    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=1_000_000,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(level)
    root.addHandler(file_handler)
    root.addHandler(console_handler)
