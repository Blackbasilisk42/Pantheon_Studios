from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from threading import Event, Lock, Thread
from typing import Any
import json
import sqlite3

from .db import Database
from .streams import StreamStore


class ProfitVault:
    def __init__(
        self,
        database: Database,
        streams: StreamStore,
        *,
        thresholds: tuple[str, ...],
        skim_percentages: tuple[str, ...],
        enabled: bool = True,
        interval_seconds: float = 60,
    ) -> None:
        if len(thresholds) != len(skim_percentages):
            raise ValueError(
                "profit vault thresholds and skim percentages "
                "must have the same length"
            )
        self.database = database
        self.streams = streams
        self.thresholds = tuple(
            Decimal(value) for value in thresholds
        )
        self.skim_percentages = tuple(
            Decimal(value) for value in skim_percentages
        )
        self.enabled = enabled
        self.interval_seconds = interval_seconds
        self._lock = Lock()
        self._stop = Event()
        self._thread: Thread | None = None
        self._load_state()

    def _load_state(self) -> None:
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT locked_balance, pending_amount,"
                " approved_reinvested FROM profit_vault_state "
                "WHERE id = 1"
            ).fetchone()
        if row is None:
            self._locked = Decimal("0")
            self._pending = Decimal("0")
            self._approved = Decimal("0")
        else:
            self._locked = Decimal(str(row["locked_balance"]))
            self._pending = Decimal(str(row["pending_amount"]))
            self._approved = Decimal(str(row["approved_reinvested"]))

    def start(self) -> None:
        if not self.enabled:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = Thread(
            target=self._periodic,
            name="cryptocom-profit-vault",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)

    def _periodic(self) -> None:
        while not self._stop.wait(0):
            try:
                self.evaluate()
            except (sqlite3.Error, ValueError, InvalidOperation) as error:
                self.streams.emit(
                    "diagnostics",
                    severity="error",
                    source="profit_vault",
                    status="evaluation_error",
                    payload={"message": str(error)},
                )
            if self._stop.wait(self.interval_seconds):
                break

    def evaluate(
        self,
        realized_profit: Decimal | float | str | None = None,
    ) -> dict[str, object]:
        if realized_profit is None:
            realized_profit = self._read_realized_profit()
        try:
            current_profit = Decimal(str(realized_profit))
        except InvalidOperation as error:
            raise ValueError("realized profit must be numeric") from error
        if not current_profit.is_finite() or current_profit < 0:
            raise ValueError("realized profit must be finite and positive")

        previous_threshold = Decimal("0")
        skims: list[dict[str, object]] = []
        for index, threshold in enumerate(self.thresholds):
            if current_profit < threshold:
                previous_threshold = threshold
                continue
            with self.database.connection() as connection:
                existing = connection.execute(
                    "SELECT id FROM profit_vault_events "
                    "WHERE milestone = ?",
                    (str(threshold),),
                ).fetchone()
            if existing is not None:
                previous_threshold = threshold
                continue
            gain_band = threshold - previous_threshold
            skim_amount = gain_band * self.skim_percentages[index]
            if skim_amount <= 0:
                previous_threshold = threshold
                continue
            self._create_pending_milestone(
                threshold,
                current_profit,
                skim_amount,
            )
            skims.append({
                "milestone": str(threshold),
                "skim_amount": str(skim_amount),
                "status": "pending",
            })
            previous_threshold = threshold
        if skims:
            self.streams.emit(
                "application",
                source="profit_vault",
                status="milestone_skim",
                payload={"skims": skims},
            )
        return self.status()

    def _read_realized_profit(self) -> Decimal:
        with self.database.connection() as connection:
            rows = [
                dict(row)
                for row in connection.execute(
                    "SELECT f.fill_price, f.fill_qty, f.reference_price,"
                    " o.side FROM fills f JOIN orders o"
                    " ON o.id = f.order_id"
                    " WHERE o.side = 'sell'"
                ).fetchall()
            ]
        profit = Decimal("0")
        for row in rows:
            fill = Decimal(str(row["fill_price"]))
            reference = Decimal(str(row["reference_price"]))
            qty = Decimal(str(row["fill_qty"]))
            profit += (fill - reference) * qty
        return max(Decimal("0"), profit)

    def _create_pending_milestone(
        self,
        milestone: Decimal,
        realized_profit: Decimal,
        skim_amount: Decimal,
    ) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO profit_vault_events"
                "(milestone, realized_profit, skim_amount, status,"
                " created_at) VALUES (?, ?, ?, 'pending', ?)",
                (
                    str(milestone),
                    str(realized_profit),
                    str(skim_amount),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            connection.execute(
                "INSERT INTO profit_vault_state"
                "(id, locked_balance, pending_amount,"
                " approved_reinvested, updated_at)"
                " VALUES (1, ?, ?, ?, CURRENT_TIMESTAMP)"
                " ON CONFLICT(id) DO UPDATE SET"
                " locked_balance = locked_balance + excluded.pending_amount,"
                " pending_amount = pending_amount + excluded.pending_amount,"
                " updated_at = CURRENT_TIMESTAMP",
                (
                    str(skim_amount),
                    str(skim_amount),
                    "0",
                ),
            )
        self._locked += skim_amount
        self._pending += skim_amount

    def approve(
        self,
        milestone: str,
        *,
        actor: str,
        reason: str,
    ) -> dict[str, object]:
        return self._decide(
            milestone,
            approved=True,
            actor=actor,
            reason=reason,
        )

    def reject(
        self,
        milestone: str,
        *,
        actor: str,
        reason: str,
    ) -> dict[str, object]:
        return self._decide(
            milestone,
            approved=False,
            actor=actor,
            reason=reason,
        )

    def _decide(
        self,
        milestone: str,
        *,
        approved: bool,
        actor: str,
        reason: str,
    ) -> dict[str, object]:
        with self._lock:
            with self.database.connection() as connection:
                row = connection.execute(
                    "SELECT skim_amount, status FROM profit_vault_events "
                    "WHERE milestone = ?",
                    (milestone,),
                ).fetchone()
            if row is None:
                raise ValueError("profit vault milestone not found")
            if row["status"] != "pending":
                raise ValueError("profit vault milestone already decided")
            amount = Decimal(str(row["skim_amount"]))
            decided_at = datetime.now(timezone.utc).isoformat()
            status = "approved" if approved else "rejected"
            with self.database.transaction() as connection:
                connection.execute(
                    "UPDATE profit_vault_events SET status = ?,"
                    " decided_at = ?, decision_actor = ?,"
                    " decision_reason = ? WHERE milestone = ?",
                    (
                        status,
                        decided_at,
                        actor,
                        reason,
                        milestone,
                    ),
                )
                if approved:
                    connection.execute(
                        "UPDATE profit_vault_state SET"
                        " locked_balance = locked_balance - ?,"
                        " pending_amount = pending_amount - ?,"
                        " approved_reinvested = approved_reinvested + ?,"
                        " updated_at = ? WHERE id = 1",
                        (
                            str(amount),
                            str(amount),
                            str(amount),
                            decided_at,
                        ),
                    )
                else:
                    connection.execute(
                        "UPDATE profit_vault_state SET"
                        " pending_amount = pending_amount - ?,"
                        " updated_at = ? WHERE id = 1",
                        (str(amount), decided_at),
                    )
            if approved:
                self._locked -= amount
                self._approved += amount
            self._pending -= amount
            self.database.audit(
                "profit_vault_approve" if approved else "profit_vault_reject",
                actor,
                reason,
                {
                    "milestone": milestone,
                    "skim_amount": str(amount),
                    "status": status,
                },
            )
            self.streams.emit(
                "application",
                source="profit_vault",
                status=status,
                payload={
                    "milestone": milestone,
                    "skim_amount": str(amount),
                    "decision": status,
                },
            )
        return self.status()

    def active_balances(
        self,
        balances: dict[str, dict[str, str]],
    ) -> dict[str, dict[str, str]]:
        adjusted = {
            asset: dict(values)
            for asset, values in balances.items()
        }
        usd = adjusted.get("USD", {"available": "0", "held": "0"})
        available = max(
            Decimal("0"),
            Decimal(str(usd.get("available", "0"))) - self._locked,
        )
        usd["available"] = str(available)
        adjusted["USD"] = usd
        return adjusted

    def status(self) -> dict[str, object]:
        with self.database.connection() as connection:
            pending = [
                dict(row)
                for row in connection.execute(
                    "SELECT milestone, realized_profit, skim_amount,"
                    " status, created_at, decided_at,"
                    " decision_actor, decision_reason"
                    " FROM profit_vault_events"
                    " WHERE status = 'pending'"
                    " ORDER BY milestone"
                ).fetchall()
            ]
            events = [
                dict(row)
                for row in connection.execute(
                    "SELECT milestone, realized_profit, skim_amount,"
                    " status, created_at, decided_at,"
                    " decision_actor, decision_reason"
                    " FROM profit_vault_events"
                    " ORDER BY id DESC LIMIT 100"
                ).fetchall()
            ]
        return {
            "enabled": self.enabled,
            "locked_balance": str(self._locked),
            "pending_amount": str(self._pending),
            "approved_reinvested": str(self._approved),
            "thresholds": [str(value) for value in self.thresholds],
            "skim_percentages": [
                str(value) for value in self.skim_percentages
            ],
            "pending_milestones": pending,
            "events": events,
        }
