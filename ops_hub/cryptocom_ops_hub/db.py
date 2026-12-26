from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
import json
import sqlite3


SCHEMA_VERSION = 9
SCHEMA_CHECKSUM = "schema-v9"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    checksum TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS config_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    startup_hash TEXT NOT NULL UNIQUE,
    mode TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS market_bars (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exchange TEXT NOT NULL,
    pair TEXT NOT NULL,
    bar_timestamp TEXT NOT NULL,
    open_price TEXT NOT NULL,
    high_price TEXT NOT NULL,
    low_price TEXT NOT NULL,
    close_price TEXT NOT NULL,
    volume TEXT NOT NULL,
    gap_marked INTEGER NOT NULL DEFAULT 0,
    stale_marked INTEGER NOT NULL DEFAULT 0,
    source_hash TEXT NOT NULL,
    UNIQUE(exchange, pair, bar_timestamp)
);

CREATE TABLE IF NOT EXISTS ticks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exchange TEXT NOT NULL,
    pair TEXT NOT NULL,
    tick_timestamp TEXT NOT NULL,
    price TEXT NOT NULL,
    volume TEXT NOT NULL,
    gap_marked INTEGER NOT NULL DEFAULT 0,
    stale_marked INTEGER NOT NULL DEFAULT 0,
    source_hash TEXT NOT NULL,
    UNIQUE(exchange, pair, tick_timestamp, source_hash)
);

CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exchange TEXT NOT NULL,
    pair TEXT NOT NULL,
    strategy TEXT NOT NULL,
    side TEXT NOT NULL,
    inputs_hash TEXT NOT NULL,
    evaluation_timestamp TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    UNIQUE(exchange, pair, strategy, inputs_hash)
);

CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    client_order_id TEXT NOT NULL UNIQUE,
    exchange_order_id TEXT,
    exchange TEXT NOT NULL,
    pair TEXT NOT NULL,
    side TEXT NOT NULL,
    order_type TEXT NOT NULL,
    qty TEXT NOT NULL,
    limit_price TEXT,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL,
    fill_price TEXT NOT NULL,
    fill_qty TEXT NOT NULL,
    fee TEXT NOT NULL,
    fee_asset TEXT NOT NULL,
    reference_price TEXT NOT NULL,
    slippage_bps TEXT NOT NULL,
    execution_timestamp TEXT NOT NULL,
    FOREIGN KEY(order_id) REFERENCES orders(id)
);

CREATE TABLE IF NOT EXISTS executions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL,
    exchange_execution_id TEXT,
    fill_price TEXT NOT NULL,
    fill_qty TEXT NOT NULL,
    fee TEXT NOT NULL,
    fee_asset TEXT NOT NULL,
    slippage_vs_reference TEXT NOT NULL,
    execution_timestamp TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    FOREIGN KEY(order_id) REFERENCES orders(id)
);

CREATE TABLE IF NOT EXISTS positions (
    exchange TEXT NOT NULL,
    pair TEXT NOT NULL,
    asset TEXT NOT NULL,
    qty TEXT NOT NULL,
    cost_basis TEXT NOT NULL,
    realized_pnl TEXT NOT NULL,
    unrealized_pnl TEXT NOT NULL,
    last_reconciled_at TEXT NOT NULL,
    PRIMARY KEY(exchange, pair, asset)
);

CREATE TABLE IF NOT EXISTS balances (
    exchange TEXT NOT NULL,
    asset TEXT NOT NULL,
    available TEXT NOT NULL,
    held TEXT NOT NULL,
    last_reconciled_at TEXT NOT NULL,
    PRIMARY KEY(exchange, asset)
);

CREATE TABLE IF NOT EXISTS reconciliation (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exchange TEXT NOT NULL,
    status TEXT NOT NULL,
    drift_detected INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    checked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS risk_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    severity TEXT NOT NULL,
    reason TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    action TEXT NOT NULL,
    actor TEXT NOT NULL,
    reason TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS runtime_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

INSERT OR IGNORE INTO runtime_state(key, value)
    VALUES('paper_armed', '0');

INSERT OR IGNORE INTO runtime_state(key, value)
    VALUES('reconciliation_ready', '0');

CREATE INDEX IF NOT EXISTS idx_orders_status
    ON orders(status);
CREATE INDEX IF NOT EXISTS idx_orders_created
    ON orders(created_at);
CREATE INDEX IF NOT EXISTS idx_fills_order
    ON fills(order_id);
CREATE INDEX IF NOT EXISTS idx_risk_events_created
    ON risk_events(created_at);
CREATE INDEX IF NOT EXISTS idx_audit_created
    ON audit_log(created_at);

CREATE UNIQUE INDEX IF NOT EXISTS idx_executions_exchange_id
    ON executions(exchange_execution_id)
    WHERE exchange_execution_id <> '';

CREATE TABLE IF NOT EXISTS research_sources (
    source_key TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    category TEXT NOT NULL,
    asset_class TEXT NOT NULL,
    market_session TEXT NOT NULL,
    freshness_seconds INTEGER NOT NULL,
    last_fetched_at TEXT,
    last_status TEXT NOT NULL DEFAULT 'pending',
    source_hash TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS research_cache (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_key TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    freshness_seconds INTEGER NOT NULL,
    FOREIGN KEY(source_key) REFERENCES research_sources(source_key)
);

CREATE TABLE IF NOT EXISTS adaptive_weights (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy TEXT NOT NULL,
    weights_json TEXT NOT NULL,
    previous_weights_json TEXT NOT NULL,
    drawdown TEXT NOT NULL,
    rollback INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS decision_explainability (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pair TEXT NOT NULL,
    action TEXT NOT NULL,
    inputs_hash TEXT NOT NULL,
    exchange_json TEXT NOT NULL,
    external_json TEXT NOT NULL,
    vetoes_json TEXT NOT NULL,
    confidence REAL NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_research_cache_source
    ON research_cache(source_key, fetched_at);
CREATE INDEX IF NOT EXISTS idx_decisions_pair
    ON decision_explainability(pair, created_at);

CREATE TABLE IF NOT EXISTS autobalancer_state (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    score REAL NOT NULL,
    manual_lock INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

INSERT OR IGNORE INTO autobalancer_state(id, score, manual_lock, updated_at)
    VALUES(1, 0.0, 0, CURRENT_TIMESTAMP);

CREATE TABLE IF NOT EXISTS autobalancer_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    before_score REAL NOT NULL,
    after_score REAL NOT NULL,
    trigger_reason TEXT NOT NULL,
    before_caps_json TEXT NOT NULL,
    after_caps_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS stream_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stream TEXT NOT NULL,
    severity TEXT NOT NULL,
    source TEXT NOT NULL,
    symbol TEXT NOT NULL,
    status TEXT NOT NULL,
    rate_state TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    confidence REAL NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_stream_events
    ON stream_events(stream, created_at);
CREATE INDEX IF NOT EXISTS idx_stream_source
    ON stream_events(stream, source, severity);

CREATE TABLE IF NOT EXISTS mode_transitions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    before_mode TEXT NOT NULL,
    after_mode TEXT NOT NULL,
    actor TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS profit_vault_state (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    locked_balance TEXT NOT NULL,
    pending_amount TEXT NOT NULL,
    approved_reinvested TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

INSERT OR IGNORE INTO profit_vault_state
    (id, locked_balance, pending_amount, approved_reinvested, updated_at)
    VALUES(1, '0', '0', '0', CURRENT_TIMESTAMP);

CREATE TABLE IF NOT EXISTS profit_vault_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    milestone TEXT NOT NULL UNIQUE,
    realized_profit TEXT NOT NULL,
    skim_amount TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    decided_at TEXT,
    decision_actor TEXT,
    decision_reason TEXT
);

CREATE TABLE IF NOT EXISTS deposit_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exchange TEXT NOT NULL,
    asset TEXT NOT NULL,
    network TEXT NOT NULL,
    amount TEXT NOT NULL,
    status TEXT NOT NULL,
    txid TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    UNIQUE(exchange, asset, network, txid, timestamp)
);

CREATE INDEX IF NOT EXISTS idx_profit_vault_status
    ON profit_vault_events(status, milestone);
CREATE INDEX IF NOT EXISTS idx_deposit_history
    ON deposit_history(exchange, asset, timestamp);

CREATE TRIGGER IF NOT EXISTS config_snapshots_immutable_update
BEFORE UPDATE ON config_snapshots
BEGIN
    SELECT RAISE(ABORT, 'config_snapshots are immutable');
END;

CREATE TRIGGER IF NOT EXISTS config_snapshots_immutable_delete
BEFORE DELETE ON config_snapshots
BEGIN
    SELECT RAISE(ABORT, 'config_snapshots are immutable');
END;

CREATE TRIGGER IF NOT EXISTS audit_log_append_only_update
BEFORE UPDATE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only');
END;

CREATE TRIGGER IF NOT EXISTS audit_log_append_only_delete
BEFORE DELETE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only');
END;

CREATE TRIGGER IF NOT EXISTS risk_events_append_only_update
BEFORE UPDATE ON risk_events
BEGIN
    SELECT RAISE(ABORT, 'risk_events is append-only');
END;

CREATE TRIGGER IF NOT EXISTS risk_events_append_only_delete
BEFORE DELETE ON risk_events
BEGIN
    SELECT RAISE(ABORT, 'risk_events is append-only');
END;
"""


class Database:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as connection:
            connection.executescript(SCHEMA_SQL)
            connection.execute("DROP TABLE IF EXISTS kill_switch")
            connection.execute(
                "INSERT OR IGNORE INTO schema_migrations"
                "(version, checksum) VALUES (?, ?)",
                (SCHEMA_VERSION, SCHEMA_CHECKSUM),
            )

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(
            str(self.path),
            timeout=30,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA busy_timeout = 30000")
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def record_config_snapshot(
        self,
        startup_hash: str,
        mode: str,
        payload: dict[str, object],
    ) -> None:
        with self.transaction() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO config_snapshots"
                "(startup_hash, mode, payload_json) VALUES (?, ?, ?)",
                (
                    startup_hash,
                    mode,
                    json.dumps(payload, sort_keys=True),
                ),
            )

    def audit(
        self,
        action: str,
        actor: str,
        reason: str,
        payload: dict[str, object] | None = None,
    ) -> None:
        with self.transaction() as connection:
            connection.execute(
                "INSERT INTO audit_log"
                "(action, actor, reason, payload_json) VALUES (?, ?, ?, ?)",
                (
                    action,
                    actor,
                    reason,
                    json.dumps(payload or {}, sort_keys=True),
                ),
            )

    def risk_event(
        self,
        event_type: str,
        severity: str,
        reason: str,
        payload: dict[str, object] | None = None,
    ) -> None:
        with self.transaction() as connection:
            connection.execute(
                "INSERT INTO risk_events"
                "(event_type, severity, reason, payload_json) VALUES"
                "(?, ?, ?, ?)",
                (
                    event_type,
                    severity,
                    reason,
                    json.dumps(payload or {}, sort_keys=True),
                ),
            )

    def paper_armed(self) -> bool:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT value FROM runtime_state WHERE key = 'paper_armed'"
            ).fetchone()
        return row is not None and row["value"] == "1"

    def reconciliation_ready(self) -> bool:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT value FROM runtime_state "
                "WHERE key = 'reconciliation_ready'"
            ).fetchone()
        return row is not None and row["value"] == "1"

    def execution_mode(self) -> str:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT value FROM runtime_state "
                "WHERE key = 'execution_mode'"
            ).fetchone()
        if row is None:
            return "observe"
        return str(row["value"])

    def ensure_execution_mode(self, default: str) -> str:
        with self.transaction() as connection:
            connection.execute(
                "INSERT INTO runtime_state(key, value, updated_at)"
                " VALUES('execution_mode', ?, CURRENT_TIMESTAMP)"
                " ON CONFLICT(key) DO NOTHING",
                (default,),
            )
        return self.execution_mode()

    def set_execution_mode(
        self,
        mode: str,
        actor: str,
        reason: str,
    ) -> None:
        if mode not in {"observe", "paper", "live_armed"}:
            raise ValueError("invalid execution mode")
        before = self.execution_mode()
        with self.transaction() as connection:
            connection.execute(
                "INSERT INTO runtime_state(key, value, updated_at)"
                " VALUES('execution_mode', ?, CURRENT_TIMESTAMP)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value,"
                " updated_at = CURRENT_TIMESTAMP",
                (mode,),
            )
            connection.execute(
                "INSERT INTO mode_transitions"
                "(before_mode, after_mode, actor, reason) "
                "VALUES (?, ?, ?, ?)",
                (before, mode, actor, reason),
            )
            connection.execute(
                "INSERT INTO audit_log"
                "(action, actor, reason, payload_json) VALUES (?, ?, ?, ?)",
                (
                    "execution_mode_transition",
                    actor,
                    reason,
                    json.dumps({
                        "before": before,
                        "after": mode,
                    }, sort_keys=True),
                ),
            )

    def set_reconciliation_ready(self, ready: bool) -> None:
        with self.transaction() as connection:
            connection.execute(
                "INSERT INTO runtime_state(key, value, updated_at)"
                " VALUES('reconciliation_ready', ?, CURRENT_TIMESTAMP)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value,"
                " updated_at = CURRENT_TIMESTAMP",
                ("1" if ready else "0",),
            )

    def set_paper_armed(self, armed: bool, actor: str) -> None:
        with self.transaction() as connection:
            connection.execute(
                "INSERT INTO runtime_state(key, value, updated_at)"
                " VALUES('paper_armed', ?, CURRENT_TIMESTAMP)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value,"
                " updated_at = CURRENT_TIMESTAMP",
                ("1" if armed else "0",),
            )
            connection.execute(
                "INSERT INTO audit_log"
                "(action, actor, reason, payload_json) VALUES (?, ?, ?, ?)",
                (
                    "paper_arm" if armed else "paper_disarm",
                    actor,
                    "operator action",
                    "{}",
                ),
            )
