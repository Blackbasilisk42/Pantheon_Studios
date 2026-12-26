from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from .config import Settings
from .db import Database


class RiskRejection(RuntimeError):
    pass


class RiskEngine:
    def __init__(self, settings: Settings, database: Database) -> None:
        self.settings = settings
        self.database = database

    def evaluate(
        self,
        order: dict[str, object],
        quote: dict[str, object],
        balances: dict[str, dict[str, str]],
        positions: list[dict[str, object]],
    ) -> None:
        try:
            self._evaluate(
                order,
                quote,
                balances,
                positions,
            )
        except RiskRejection as error:
            self.database.risk_event(
                "pre_trade_rejection",
                "warning",
                str(error),
                {"order": order, "reason": str(error)},
            )
            raise

    def validate_order(self, order: dict[str, object]) -> None:
        try:
            self._validate_order(order)
        except RiskRejection as error:
            self.database.risk_event(
                "pre_trade_rejection",
                "warning",
                str(error),
                {"order": order, "reason": str(error)},
            )
            raise

    def _validate_order(self, order: dict[str, object]) -> None:
        side = str(order.get("side", "")).lower()
        order_type = str(order.get("order_type", "")).lower()
        pair = str(order.get("pair", ""))
        if side not in {"buy", "sell"}:
            raise RiskRejection("order side must be buy or sell")
        if order_type not in {"market", "limit"}:
            raise RiskRejection("order type must be market or limit")
        if "_" not in pair:
            raise RiskRejection("order pair must contain a base_quote pair")
        if self._decimal(order.get("qty"), "order qty") <= 0:
            raise RiskRejection("order qty must be positive")
        limit_price = order.get("limit_price")
        if order_type == "limit":
            if limit_price is None:
                raise RiskRejection("limit order requires a limit price")
            if self._decimal(limit_price, "limit price") <= 0:
                raise RiskRejection("limit price must be positive")
        elif limit_price is not None:
            raise RiskRejection("market order cannot include a limit price")

    def _evaluate(
        self,
        order: dict[str, object],
        quote: dict[str, object],
        balances: dict[str, dict[str, str]],
        positions: list[dict[str, object]],
    ) -> None:
        if self.settings.mode == "paper" and not self.database.paper_armed():
            raise RiskRejection("paper run is not armed")

        self._validate_order(order)
        side = str(order.get("side", "")).lower()
        order_type = str(order.get("order_type", "")).lower()
        pair = str(order.get("pair", ""))
        qty = self._decimal(order.get("qty"), "order qty")
        limit_price = order.get("limit_price")
        reference = self._decimal(quote.get("price"), "market quote")
        if order_type == "limit":
            trade_price = self._decimal(
                limit_price, "limit price"
            )
        else:
            trade_price = reference
        notional = qty * trade_price
        if notional > Decimal(self.settings.max_notional_per_order):
            raise RiskRejection("order notional exceeds limit")
        if notional <= 0:
            raise RiskRejection("order notional must be positive")
        deviation = abs(trade_price - reference) / reference
        if deviation > Decimal(self.settings.price_band_bps) / Decimal("10000"):
            raise RiskRejection("price is outside deviation band")

        available_usd = self._balance(balances, "USD")
        if side == "buy":
            if available_usd - notional < Decimal(
                self.settings.minimum_balance_buffer
            ):
                raise RiskRejection(
                    "minimum balance buffer would be breached"
                )
        else:
            base_asset = pair.split("_", 1)[0]
            available_base = self._balance(balances, base_asset)
            if available_base < qty:
                raise RiskRejection(
                    "available base inventory is insufficient"
                )

        open_count = self._open_order_count()
        if open_count >= self.settings.max_open_orders:
            raise RiskRejection("maximum open orders reached")
        if self._minute_order_count() >= (
            self.settings.max_order_rate_per_minute
        ):
            raise RiskRejection("per-minute order rate limit reached")

        projected_positions = {
            str(position.get("asset", "")): self._decimal(
                position.get("qty", "0"), "position qty"
            )
            for position in positions
        }
        base_asset = pair.split("_", 1)[0]
        if side == "buy":
            projected_positions[base_asset] = (
                projected_positions.get(base_asset, Decimal("0")) + qty
            )
        else:
            projected_positions[base_asset] = (
                projected_positions.get(base_asset, Decimal("0")) - qty
            )
        projected_usd = available_usd
        if side == "buy":
            projected_usd -= notional
        else:
            projected_usd += notional
        portfolio_value = projected_usd + sum(
            quantity * reference
            for quantity in projected_positions.values()
        )
        if portfolio_value > 0:
            position_value = sum(
                quantity * reference
                for quantity in projected_positions.values()
            )
            concentration = position_value / portfolio_value
            if concentration > Decimal(
                self.settings.max_position_concentration
            ):
                raise RiskRejection(
                    "position concentration exceeds limit"
                )

        timestamp = quote.get("timestamp")
        if isinstance(timestamp, (int, float)):
            age = datetime.now(timezone.utc).timestamp() - float(timestamp)
            if age > self.settings.stale_data_seconds:
                raise RiskRejection("market quote is stale")
        else:
            raise RiskRejection("market quote timestamp is missing")

        self._session_guards()

    def _decimal(self, value: object, label: str) -> Decimal:
        try:
            result = Decimal(str(value))
        except (InvalidOperation, ValueError) as error:
            raise RiskRejection(f"{label} must be numeric") from error
        if not result.is_finite():
            raise RiskRejection(f"{label} must be finite")
        return result

    def _balance(
        self,
        balances: dict[str, dict[str, str]],
        asset: str,
    ) -> Decimal:
        values = balances.get(asset, {})
        return self._decimal(
            values.get("available", "0"),
            f"{asset} available balance",
        )

    def _open_order_count(self) -> int:
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS count FROM orders "
                "WHERE status IN ('pending', 'open', 'partially_filled')"
            ).fetchone()
        return int(row["count"]) if row else 0

    def _minute_order_count(self) -> int:
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS count FROM orders "
                "WHERE created_at >= datetime('now', '-1 minute')"
            ).fetchone()
        return int(row["count"]) if row else 0

    def _session_guards(self) -> None:
        with self.database.connection() as connection:
            drawdown = connection.execute(
                "SELECT payload_json FROM risk_events "
                "WHERE event_type = 'drawdown_trip' "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
            loss_count = connection.execute(
                "SELECT COUNT(*) AS count FROM risk_events "
                "WHERE event_type = 'consecutive_loss'"
            ).fetchone()
        if drawdown is not None:
            raise RiskRejection("daily drawdown cap is tripped")
        if (
            loss_count is not None
            and int(loss_count["count"])
            >= self.settings.consecutive_loss_lockout
        ):
            raise RiskRejection("consecutive-loss lockout is active")
