from datetime import datetime, timezone
from pathlib import Path
from threading import Event, Thread
from typing import Callable
import csv
import json
import sqlite3

from .db import Database


class SnapshotService:
    def __init__(
        self,
        database: Database,
        output_dir: Path,
        interval_seconds: int = 3600,
    ) -> None:
        self.database = database
        self.output_dir = Path(output_dir)
        self.interval_seconds = interval_seconds
        self._stop = Event()
        self._thread: Thread | None = None

    def run_once(self) -> dict[str, str]:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(timezone.utc).strftime(
            "%Y%m%dT%H%M%SZ"
        )
        paths = {
            "sqlite": self.output_dir / f"cryptocom_ops_{timestamp}.db",
            "json": self.output_dir / f"state_{timestamp}.json",
            "audit_jsonl": self.output_dir / f"audit_{timestamp}.jsonl",
            "risk_jsonl": self.output_dir / f"risk_{timestamp}.jsonl",
            "orders_csv": self.output_dir / f"orders_{timestamp}.csv",
            "fills_csv": self.output_dir / f"fills_{timestamp}.csv",
            "positions_csv": self.output_dir
            / f"positions_{timestamp}.csv",
            "balances_csv": self.output_dir
            / f"balances_{timestamp}.csv",
        }
        self._sqlite_backup(paths["sqlite"])
        with self.database.connection() as connection:
            state = {
                "config_snapshots": self._rows(
                    connection, "config_snapshots"
                ),
                "orders": self._rows(connection, "orders"),
                "signals": self._rows(connection, "signals"),
                "positions": self._rows(connection, "positions"),
                "balances": self._rows(connection, "balances"),
                "reconciliation": self._rows(
                    connection, "reconciliation"
                ),
                "runtime_state": self._rows(
                    connection, "runtime_state"
                ),
                "mode_transitions": self._rows(
                    connection, "mode_transitions"
                ),
                "profit_vault_state": self._rows(
                    connection, "profit_vault_state"
                ),
                "profit_vault_events": self._rows(
                    connection, "profit_vault_events"
                ),
            }
            self._write_json(paths["json"], state)
            self._write_jsonl(
                paths["audit_jsonl"],
                self._rows(connection, "audit_log"),
            )
            self._write_jsonl(
                paths["risk_jsonl"],
                self._rows(connection, "risk_events"),
            )
            self._write_csv(
                paths["orders_csv"],
                self._rows(connection, "orders"),
            )
            self._write_csv(
                paths["fills_csv"],
                self._rows(connection, "fills"),
            )
            self._write_csv(
                paths["positions_csv"],
                self._rows(connection, "positions"),
            )
            self._write_csv(
                paths["balances_csv"],
                self._rows(connection, "balances"),
            )
        return {
            name: str(path)
            for name, path in paths.items()
        }

    def _sqlite_backup(self, destination: Path) -> None:
        destination = Path(destination)
        with self.database.connection() as source:
            target = sqlite3.connect(str(destination))
            try:
                source.backup(target)
                target.commit()
            finally:
                target.close()

    def _rows(
        self, connection: sqlite3.Connection, table: str
    ) -> list[dict[str, object]]:
        return [
            dict(row)
            for row in connection.execute(
                f"SELECT * FROM {table} ORDER BY rowid"
            ).fetchall()
        ]

    def _write_json(
        self, path: Path, payload: dict[str, object]
    ) -> None:
        path.write_text(
            json.dumps(payload, indent=2, sort_keys=True),
            encoding="utf-8",
        )

    def _write_jsonl(
        self, path: Path, rows: list[dict[str, object]]
    ) -> None:
        with path.open("w", encoding="utf-8", newline="\n") as handle:
            for row in rows:
                handle.write(json.dumps(row, sort_keys=True))
                handle.write("\n")

    def _write_csv(
        self, path: Path, rows: list[dict[str, object]]
    ) -> None:
        with path.open("w", encoding="utf-8", newline="") as handle:
            if not rows:
                return
            writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = Thread(
            target=self._periodic,
            name="cryptocom-snapshot",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)

    def _periodic(self) -> None:
        while not self._stop.wait(self.interval_seconds):
            self.run_once()
