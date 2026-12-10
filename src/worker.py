"""Workflow worker: runs the steps cases queue (verification, forms, pre-audit, payment queue, customer tools) from the
event outbox. Safe to run several: events are claimed with skip-locked leases and each step commits once.

  uv run python -m worker
"""

from logs import setup_logging
from services.auth import RateLimiter
from services.events import run_worker
from services.runtime import Services
from settings import Settings


def main():
    s = Settings()
    setup_logging(s.log_level)
    run_worker(Services.from_settings(s, limiter=RateLimiter(10**9)))


if __name__ == "__main__":
    main()
