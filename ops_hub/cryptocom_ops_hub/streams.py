from datetime import datetime, timezone
from typing import Any
import json

from .db import Database


STREAM_NAMES = {
    "researching",
    "findings",
    "application",
    "diagnostics",
}


class StreamStore:
    def __init__(self, database: Database) -> None:
        self.database = database

    def emit(
        self,
        stream: str,
        *,
        severity: str = "info",
        source: str = "",
        symbol: str = "",
        status: str = "",
        rate_state: str = "",
        source_hash: str = "",
        confidence: float = 0.0,
        payload: dict[str, object] | None = None,
    ) -> None:
        if stream not in STREAM_NAMES:
            raise ValueError(f"unknown stream: {stream}")
        with self.database.transaction() as connection:
            paused = connection.execute(
                "SELECT value FROM runtime_state "
                "WHERE key = ?",
                (f"stream_paused:{stream}",),
            ).fetchone()
            if paused is not None and paused["value"] == "1":
                return
            connection.execute(
                "INSERT INTO stream_events"
                "(stream, severity, source, symbol, status, rate_state,"
                " source_hash, confidence, payload_json, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    stream,
                    severity,
                    source,
                    symbol,
                    status,
                    rate_state,
                    source_hash,
                    confidence,
                    json.dumps(payload or {}, sort_keys=True),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

    def set_paused(self, stream: str, paused: bool) -> None:
        if stream not in STREAM_NAMES:
            raise ValueError(f"unknown stream: {stream}")
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO runtime_state(key, value, updated_at)"
                " VALUES(?, ?, CURRENT_TIMESTAMP)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value,"
                " updated_at = CURRENT_TIMESTAMP",
                (f"stream_paused:{stream}", "1" if paused else "0"),
            )

    def query(
        self,
        stream: str,
        *,
        limit: int = 100,
        source: str = "",
        severity: str = "",
    ) -> dict[str, object]:
        if stream not in STREAM_NAMES:
            raise ValueError(f"unknown stream: {stream}")
        clauses = ["stream = ?"]
        params: list[object] = [stream]
        if source:
            clauses.append("source = ?")
            params.append(source)
        if severity:
            clauses.append("severity = ?")
            params.append(severity)
        params.append(max(1, min(limit, 500)))
        with self.database.connection() as connection:
            rows = [
                dict(row)
                for row in connection.execute(
                    "SELECT id, stream, severity, source, symbol, status,"
                    " rate_state, source_hash, confidence, payload_json,"
                    " created_at FROM stream_events"
                    f" WHERE {' AND '.join(clauses)}"
                    " ORDER BY id DESC LIMIT ?",
                    tuple(params),
                ).fetchall()
            ]
            paused = connection.execute(
                "SELECT value FROM runtime_state "
                "WHERE key = ?",
                (f"stream_paused:{stream}",),
            ).fetchone()
        return {
            "stream": stream,
            "paused": paused is not None and paused["value"] == "1",
            "rows": rows,
        }

    def status(self) -> dict[str, object]:
        with self.database.connection() as connection:
            rows = [
                dict(row)
                for row in connection.execute(
                    "SELECT key, value FROM runtime_state "
                    "WHERE key LIKE 'stream_paused:%'"
                ).fetchall()
            ]
        paused = {
            key.split(":", 1)[1]: value == "1"
            for key, value in (
                (row["key"], row["value"]) for row in rows
            )
        }
        return {
            "streams": {
                name: {"paused": paused.get(name, False)}
                for name in sorted(STREAM_NAMES)
            }
        }
