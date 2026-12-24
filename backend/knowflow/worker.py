"""Run a separate worker with python -m knowflow.worker."""

import logging
import time

import psycopg
from fastapi import HTTPException

from .db import db
from .knowledge import cleanup_one, process_one

_log = logging.getLogger(__name__)


def run_once() -> bool:
    with db() as conn:
        # A claim and every heartbeat must be visible while CPU inference runs.
        conn.autocommit = True
        cleaned = cleanup_one(conn)
        return process_one(conn) or cleaned


def main():
    logging.basicConfig(level=logging.INFO)
    _log.info("Knowledge worker started")
    while True:
        try:
            if not run_once():
                time.sleep(1)
        except (psycopg.Error, HTTPException, OSError) as exc:
            _log.warning("Worker paused (%s)", type(exc).__name__)
            time.sleep(3)


if __name__ == "__main__":
    main()
