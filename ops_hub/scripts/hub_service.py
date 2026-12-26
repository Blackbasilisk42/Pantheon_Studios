from datetime import datetime, timezone
from pathlib import Path
import subprocess
import sys
import time
import os


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cryptocom_ops_hub import Settings
from cryptocom_ops_hub.db import Database
from cryptocom_ops_hub.streams import StreamStore


def _emit(streams: StreamStore, status: str, payload: dict[str, object]) -> None:
    streams.emit(
        "diagnostics",
        severity="info",
        source="hub_service",
        status=status,
        payload=payload,
    )


def main() -> int:
    settings = Settings.from_env(ROOT)
    database = Database(settings.db_path)
    database.initialize()
    streams = StreamStore(database)
    log_dir = ROOT / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "hub-service.log"
    backoff = float(
        os.getenv(
            "CRYPTOCOM_SERVICE_BACKOFF_SECONDS",
            "2",
        )
    )
    backoff = max(1.0, backoff)
    with log_path.open("a", encoding="utf-8") as log:
        while True:
            started = time.monotonic()
            started_at = datetime.now(timezone.utc).isoformat()
            process = subprocess.Popen(
                [sys.executable, str(ROOT / "server.py")],
                cwd=str(ROOT),
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            _emit(
                streams,
                "service_started",
                {
                    "pid": process.pid,
                    "started_at": started_at,
                    "port": settings.port,
                },
            )
            exit_code = process.wait()
            uptime = time.monotonic() - started
            _emit(
                streams,
                "service_exit",
                {
                    "pid": process.pid,
                    "exit_code": exit_code,
                    "uptime_seconds": uptime,
                    "backoff_seconds": backoff,
                },
            )
            time.sleep(backoff)
            backoff = min(backoff * 2, 60.0)


if __name__ == "__main__":
    raise SystemExit(main())
