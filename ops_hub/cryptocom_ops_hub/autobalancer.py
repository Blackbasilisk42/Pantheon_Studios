from datetime import datetime, timezone
from decimal import Decimal
from threading import Event, Lock, Thread
from typing import Any
import json
import sqlite3
import time

from .db import Database
from .research import ResearchWorker
from .streams import StreamStore
from .workers import WorkerPoolManager
from .live_activity import LiveActivityBuffer


class Autobalancer:
    def __init__(
        self,
        database: Database,
        research: ResearchWorker,
        streams: StreamStore,
        *,
        hard_max_notional: Decimal,
        hard_max_position: Decimal,
        hard_max_open_orders: int,
        ramp_step: float = 0.08,
        step_down: float = 0.20,
        sustained_windows: int = 3,
        interval_seconds: float = 60,
        worker_pool: WorkerPoolManager | None = None,
        live_activity: LiveActivityBuffer | None = None,
    ) -> None:
        self.database = database
        self.research = research
        self.streams = streams
        self.hard_max_notional = hard_max_notional
        self.hard_max_position = hard_max_position
        self.hard_max_open_orders = hard_max_open_orders
        self.ramp_step = ramp_step
        self.step_down = step_down
        self.sustained_windows = sustained_windows
        self.interval_seconds = interval_seconds
        self.worker_pool = worker_pool
        self.live_activity = live_activity
        self._lock = Lock()
        self._stop = Event()
        self._thread: Thread | None = None
        self._future = None
        self._score = 0.0
        self._positive_windows = 0
        self._manual_lock = False
        self._load_state()

    def _load_state(self) -> None:
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT score, manual_lock FROM autobalancer_state "
                "WHERE id = 1"
            ).fetchone()
        if row is not None:
            self._score = max(0.0, min(1.0, float(row["score"])))
            self._manual_lock = bool(row["manual_lock"])

    def start(self) -> None:
        if self.worker_pool is not None:
            if self._future is not None and not self._future.done():
                return
            self._stop.clear()
            self._future = self.worker_pool.submit_autobalance(
                self._periodic
            )
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = Thread(
            target=self._periodic,
            name="cryptocom-autobalancer",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._future is not None:
            self._future.result(timeout=2)
        if self._thread is not None:
            self._thread.join(timeout=2)

    def _periodic(self) -> None:
        while not self._stop.wait(0):
            try:
                self.evaluate()
            except (sqlite3.Error, ValueError) as error:
                self.streams.emit(
                    "diagnostics",
                    severity="error",
                    source="autobalancer",
                    status="evaluation_error",
                    payload={"message": str(error)},
                )
            if self._stop.wait(self.interval_seconds):
                break

    def evaluate(
        self,
        *,
        rolling_pnl: float | None = None,
        win_rate: float | None = None,
        expectancy: float | None = None,
        profit_giveback: float | None = None,
        rolling_drawdown: float | None = None,
        consecutive_losses: int | None = None,
        clean_reconciliation: bool | None = None,
        fresh_external_data: bool | None = None,
        drift_detected: bool | None = None,
    ) -> dict[str, object]:
        if self.live_activity is not None:
            self.live_activity.emit(
                worker="autobalancer",
                stage="evaluate_started",
                task="aggressiveness_evaluation",
                looking_for="PnL, win rate, expectancy, drawdown, fresh data",
                status="running",
            )
        metrics = self._read_metrics()
        rolling_pnl = (
            metrics["rolling_pnl"] if rolling_pnl is None else rolling_pnl
        )
        win_rate = metrics["win_rate"] if win_rate is None else win_rate
        expectancy = (
            metrics["expectancy"] if expectancy is None else expectancy
        )
        profit_giveback = (
            metrics["profit_giveback"]
            if profit_giveback is None
            else profit_giveback
        )
        rolling_drawdown = (
            metrics["rolling_drawdown"]
            if rolling_drawdown is None
            else rolling_drawdown
        )
        consecutive_losses = (
            metrics["consecutive_losses"]
            if consecutive_losses is None
            else consecutive_losses
        )
        clean_reconciliation = (
            metrics["clean_reconciliation"]
            if clean_reconciliation is None
            else clean_reconciliation
        )
        fresh_external_data = (
            metrics["fresh_external_data"]
            if fresh_external_data is None
            else fresh_external_data
        )
        drift_detected = (
            metrics["drift_detected"]
            if drift_detected is None
            else drift_detected
        )

        before = self._score
        reason = "hold"
        target = before
        if drift_detected:
            target = 0.0
            reason = "drift_hold"
            self._positive_windows = 0
        elif self._manual_lock:
            target = 0.0
            reason = "manual_conservative_lock"
        elif (
            profit_giveback >= 0.01
            or rolling_drawdown >= 0.02
            or consecutive_losses >= 2
        ):
            target = max(0.0, before - self.step_down)
            reason = "profit_giveback_drawdown_or_losses"
            self._positive_windows = 0
        elif not clean_reconciliation or not fresh_external_data:
            target = max(0.0, before - 0.05)
            reason = "stale_data_or_reconciliation_dampening"
            self._positive_windows = 0
        elif (
            rolling_pnl > 0
            and win_rate >= 0.55
            and expectancy >= 0.001
        ):
            self._positive_windows += 1
            if self._positive_windows >= self.sustained_windows:
                target = min(1.0, before + self.ramp_step)
                reason = "sustained_positive_performance"
                self._positive_windows = 0
            else:
                reason = "sustained_gate_window"
        else:
            self._positive_windows = 0
            reason = "performance_gate_not_met"

        target = max(0.0, min(1.0, target))
        if target != before:
            self._persist_change(before, target, reason)
        else:
            self._persist_state()
        self.streams.emit(
            "application",
            source="autobalancer",
            status=reason,
            payload={
                "before": before,
                "after": target,
                "reason": reason,
                "caps": self.caps(target),
            },
        )
        if self.live_activity is not None:
            self.live_activity.emit(
                worker="autobalancer",
                stage="evaluate_complete",
                task="aggressiveness_evaluation",
                looking_for="PnL, win rate, expectancy, drawdown, fresh data",
                result=f"score={target}; reason={reason}",
                status="complete",
                payload={"before": before, "after": target},
            )
        return self.status()

    def _read_metrics(self) -> dict[str, object]:
        with self.database.connection() as connection:
            rows = [
                dict(row)
                for row in connection.execute(
                    "SELECT f.fill_price, f.fill_qty, f.reference_price,"
                    " o.side FROM fills f JOIN orders o"
                    " ON o.id = f.order_id"
                    " ORDER BY f.id DESC LIMIT 20"
                ).fetchall()
            ]
            recon = connection.execute(
                "SELECT drift_detected FROM reconciliation"
                " ORDER BY id DESC LIMIT 1"
            ).fetchone()
        pnl_values = []
        for row in rows:
            reference = Decimal(str(row["reference_price"]))
            fill = Decimal(str(row["fill_price"]))
            qty = Decimal(str(row["fill_qty"]))
            pnl = (
                (fill - reference) * qty
                if row["side"] == "sell"
                else (reference - fill) * qty
            )
            pnl_values.append(float(pnl))
        rolling_pnl = sum(pnl_values)
        wins = sum(value > 0 for value in pnl_values)
        win_rate = wins / len(pnl_values) if pnl_values else 0.0
        expectancy = rolling_pnl / len(pnl_values) if pnl_values else 0.0
        peak = 0.0
        running = 0.0
        drawdown = 0.0
        giveback = 0.0
        consecutive_losses = 0
        for value in pnl_values:
            running += value
            peak = max(peak, running)
            drawdown = max(drawdown, peak - running)
            if value <= 0:
                consecutive_losses += 1
            else:
                consecutive_losses = 0
        if peak > 0:
            giveback = max(0.0, (peak - running) / peak)
        research = self.research.snapshot(limit=100)
        fresh_external = bool(research["rows"]) and all(
            bool(row["fresh"]) for row in research["rows"]
        )
        return {
            "rolling_pnl": rolling_pnl,
            "win_rate": win_rate,
            "expectancy": expectancy,
            "profit_giveback": giveback,
            "rolling_drawdown": drawdown,
            "consecutive_losses": consecutive_losses,
            "clean_reconciliation": (
                recon is None or not bool(recon["drift_detected"])
            ),
            "fresh_external_data": fresh_external,
            "drift_detected": bool(recon and recon["drift_detected"]),
        }

    def _persist_change(
        self, before: float, after: float, reason: str
    ) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO autobalancer_changes"
                "(before_score, after_score, trigger_reason,"
                " before_caps_json, after_caps_json, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    before,
                    after,
                    reason,
                    json.dumps(self.caps(before), sort_keys=True),
                    json.dumps(self.caps(after), sort_keys=True),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            connection.execute(
                "INSERT INTO autobalancer_state"
                "(id, score, manual_lock, updated_at)"
                " VALUES (1, ?, ?, CURRENT_TIMESTAMP)"
                " ON CONFLICT(id) DO UPDATE SET"
                " score = excluded.score,"
                " manual_lock = excluded.manual_lock,"
                " updated_at = CURRENT_TIMESTAMP",
                (after, 1 if self._manual_lock else 0),
            )
        self._score = after

    def _persist_state(self) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO autobalancer_state"
                "(id, score, manual_lock, updated_at)"
                " VALUES (1, ?, ?, CURRENT_TIMESTAMP)"
                " ON CONFLICT(id) DO UPDATE SET"
                " score = excluded.score,"
                " manual_lock = excluded.manual_lock,"
                " updated_at = CURRENT_TIMESTAMP",
                (self._score, 1 if self._manual_lock else 0),
            )

    def caps(self, score: float | None = None) -> dict[str, object]:
        value = self._score if score is None else score
        value = max(0.0, min(1.0, value))
        factor = 0.25 + 0.75 * value
        return {
            "score": value,
            "max_order_notional": str(
                self.hard_max_notional * Decimal(str(factor))
            ),
            "max_position_notional": str(
                self.hard_max_position * Decimal(str(factor))
            ),
            "max_concurrent_exposure": max(
                1,
                int(self.hard_max_open_orders * factor),
            ),
            "allowed_order_types": (
                ["market", "limit"]
                if value >= 0.5
                else ["market"]
            ),
        }

    def lock_conservative(self, *, manual: bool = True) -> dict[str, object]:
        with self._lock:
            before = self._score
            self._manual_lock = manual
            target = 0.0
            self._positive_windows = 0
            self._persist_change(before, target, "manual_lock_conservative")
        return self.status()

    def reset_to_floor(self) -> dict[str, object]:
        with self._lock:
            before = self._score
            self._manual_lock = False
            self._positive_windows = 0
            self._persist_change(before, 0.0, "manual_reset_to_floor")
        return self.status()

    def status(self) -> dict[str, object]:
        with self._lock:
            score = self._score
            manual_lock = self._manual_lock
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT before_score, after_score, trigger_reason,"
                " before_caps_json, after_caps_json, created_at"
                " FROM autobalancer_changes ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return {
            "score": score,
            "manual_lock": manual_lock,
            "caps": self.caps(score),
            "last_change": dict(row) if row else None,
            "positive_windows": self._positive_windows,
        }
