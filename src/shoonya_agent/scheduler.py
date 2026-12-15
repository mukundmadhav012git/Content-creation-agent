"""Timer loop that runs every agent cycle. Used by `shoonya-agent scheduler` (docker-compose, one VM)
and by the API itself when RUN_SCHEDULER=true (free hosting with a single web process).
On AWS, EventBridge Scheduler runs the cycles as separate ECS tasks instead."""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

log = logging.getLogger("scheduler")

EVERY = {"research": 2 * 3600, "publish-due": 15 * 60, "analytics": 3600}
PLAN_HOUR = 8


def run_scheduler(pipeline, stop: threading.Event | None = None, tick: int = 60) -> None:
    stop = stop or threading.Event()
    tz = ZoneInfo(pipeline.brand.posting.get("timezone", "Asia/Kolkata"))
    jobs = {"research": pipeline.research_cycle, "publish-due": pipeline.publish_due,
            "analytics": pipeline.analytics_cycle}
    last: dict[str, float] = {}
    planned_on = None
    while not stop.is_set():
        now = time.time()
        for name, interval in EVERY.items():
            if now - last.get(name, 0) >= interval:
                last[name] = now
                try:
                    log.info("%s -> %s", name, jobs[name]())
                except Exception:  # noqa: BLE001  keep the loop alive
                    log.exception("%s failed", name)
        local = datetime.now(tz)
        if local.hour >= PLAN_HOUR and planned_on != local.date():
            planned_on = local.date()
            try:
                log.info("plan -> %s", pipeline.plan_and_start())
            except Exception:  # noqa: BLE001
                log.exception("plan failed")
        stop.wait(tick)
