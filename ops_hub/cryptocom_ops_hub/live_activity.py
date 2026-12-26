from collections import deque
from datetime import datetime, timezone
from threading import Lock
from typing import Any


class LiveActivityBuffer:
    def __init__(self, capacity: int = 500) -> None:
        self.capacity = max(1, capacity)
        self._events: deque[dict[str, object]] = deque(
            maxlen=self.capacity
        )
        self._lock = Lock()
        self._sequence = 0

    def emit(
        self,
        *,
        worker: str,
        stage: str,
        task: str,
        source: str = "",
        source_url: str = "",
        domain: str = "",
        looking_for: str = "",
        result: str = "",
        status: str = "running",
        severity: str = "info",
        payload: dict[str, object] | None = None,
    ) -> dict[str, object]:
        with self._lock:
            self._sequence += 1
            event = {
                "id": self._sequence,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "worker": worker,
                "stage": stage,
                "task": task,
                "source": source,
                "source_url": source_url,
                "domain": domain,
                "looking_for": looking_for,
                "result": result,
                "status": status,
                "severity": severity,
                "payload": payload or {},
            }
            self._events.append(event)
            return dict(event)

    def snapshot(
        self,
        limit: int = 100,
    ) -> dict[str, object]:
        with self._lock:
            events = list(self._events)[-max(1, min(limit, 500)):]
            events.reverse()
            latest: dict[tuple[object, object, object], dict[str, object]] = {}
            for event in reversed(self._events):
                key = (event["worker"], event["task"], event["source"])
                if key not in latest:
                    latest[key] = event
            active_tasks = [
                dict(event) for event in latest.values()
                if event["status"] == "running" and event["stage"] != "queue"
            ]
            active = active_tasks[0] if active_tasks else None
        return {
            "status": "ok",
            "active": active,
            "active_tasks": active_tasks,
            "events": events,
            "capacity": self.capacity,
        }
