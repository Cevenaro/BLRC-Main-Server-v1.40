from __future__ import annotations

import logging
import sys
from datetime import datetime
from pathlib import Path

_COLORS = {
    logging.DEBUG: "\x1b[90m",
    logging.INFO: "\x1b[0m",
    logging.WARNING: "\x1b[33m",
    logging.ERROR: "\x1b[31m",
}
GOOD = 25
logging.addLevelName(GOOD, "GOOD")


class _ConsoleFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        color = "\x1b[32m" if record.levelno == GOOD else _COLORS.get(record.levelno, "")
        return f"{color}{super().format(record)}\x1b[0m"


def setup(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    fmt = "[%(asctime)s.%(msecs)03d] [%(levelname).3s] [%(name)s] %(message)s"
    datefmt = "%H:%M:%S"

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(_ConsoleFormatter(fmt, datefmt))
    file = logging.FileHandler(log_dir / f"server-{datetime.now():%Y%m%d-%H%M%S}.log", encoding="utf-8")
    file.setFormatter(logging.Formatter(fmt, datefmt))

    root = logging.getLogger()
    root.handlers[:] = [console, file]
    root.setLevel(logging.DEBUG)
    for noisy in ("asyncio", "aiomysql", "websockets"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def get(name: str) -> logging.Logger:
    return logging.getLogger(name)


def good(logger: logging.Logger, text: str) -> None:
    logger.log(GOOD, text)
