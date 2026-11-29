"""Logging — Console + file + Slack alerts for intraday bot.

All timestamps are in IST regardless of the host timezone. The Pi runs on UTC
and the Mac on CET, which made the daily logs read 06:14 for a 09:44 IST event
and could pick the wrong date for the daily log file around midnight.
"""

import logging
import os
import time
import requests
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))


def _ist_converter(secs: float | None) -> time.struct_time:
    return datetime.fromtimestamp(secs if secs is not None else time.time(), IST).timetuple()


def get_logger(name: str = "daytrader") -> logging.Logger:
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)

    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S"
    )
    fmt.converter = _ist_converter

    # Console
    ch = logging.StreamHandler()
    ch.setFormatter(fmt)
    logger.addHandler(ch)

    # Daily file (IST date)
    os.makedirs("logs", exist_ok=True)
    fh = logging.FileHandler(f"logs/{datetime.now(IST).strftime('%Y%m%d')}.log")
    fh.setFormatter(fmt)
    logger.addHandler(fh)

    # Trade alerts file
    tfmt = logging.Formatter("%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    tfmt.converter = _ist_converter
    th = logging.FileHandler("logs/trades.log")
    th.setFormatter(tfmt)
    th.setLevel(logging.WARNING)
    logger.addHandler(th)

    return logger


def alert(logger: logging.Logger, message: str, level: str = "info"):
    getattr(logger, level)(message)
    if level in ("warning", "error", "critical"):
        url = os.getenv("SLACK_WEBHOOK_URL")
        if url and not url.startswith("your"):
            try:
                requests.post(url, json={"text": f"[{level.upper()}] {message}"}, timeout=5)
            except Exception:
                pass
