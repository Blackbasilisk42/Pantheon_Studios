from datetime import datetime, timezone
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5
import hashlib
import json
import sqlite3
import time
from threading import Event, Lock, Thread

from .adapters import AdapterError, BrokerAdapter, CryptoComAdapter, PaperAdapter
from .adaptive import AdaptiveEngine
from .autobalancer import Autobalancer
from .config import Settings
from .db import Database
from .risk import RiskEngine, RiskRejection
from .streams import StreamStore
from .vault import ProfitVault
from .workers import WorkerPoolManager
from .live_activity import LiveActivityBuffer


class IdempotencyConflict(RuntimeError):
    pass


class OMS:
    def __init__(
        self,
        settings: Settings,
        database: Database,
        adapter: BrokerAdapter,
        risk_engine: RiskEngine,
        adaptive_engine: AdaptiveEngine | None = None,
        autobalancer: Autobalancer | None = None,
        streams: StreamStore | None = None,
        vault: ProfitVault | None = None,
        worker_pool: WorkerPoolManager | None = None,
        live_activity: LiveActivityBuffer | None = None,
    ) -> None:
        self.settings = settings
        self.database = database
        self.adapter = adapter
        self.risk = risk_engine
        self.adaptive = adaptive_engine
        self.autobalancer = autobalancer
        self.streams = streams
        self.vault = vault
        self.worker_pool = worker_pool
        self.live_activity = live_activity

        self._strategy_stop = Event()
        self._strategy_thread: Thread | None = None
        self._strategy_lock = Lock()
        self._reconciliation_lock = Lock()
        self._strategy_status: dict[str, object] = {
            "running": False,
            "pair": "",
            "qty": "0",
            "interval_seconds": 60,
            "threshold_bps": 50,
            "last_evaluation": None,
            "last_action": "not_started",
            "error": None,
        }

    def _require_live_trade_permission(self) -> None:
        if self.settings.mode != "live_armed":
            return
        if (
            not isinstance(self.adapter, CryptoComAdapter)
            or not self.adapter.permission_status().get("trade_permission")
        ):
            reason = "live trade permission cannot be verified"
            self.database.risk_event("pre_trade_rejection", "warning", reason)
            raise RiskRejection(reason)

    def set_quote(self, pair: str, price: str) -> None:
        if not isinstance(self.adapter, PaperAdapter):
            raise AdapterError("quote injection is only available in paper mode")
        self.adapter.set_quote(pair, price)

    def ingest_tick(
        self,
        *,
        pair: str,
        price: str,
        volume: str,
        timestamp: str,
    ) -> None:
        if not isinstance(self.adapter, PaperAdapter):
            raise AdapterError("tick ingestion is only available in paper mode")
        source = json.dumps(
            {
                "exchange": "cryptocom",
                "pair": pair,
                "timestamp": timestamp,
                "price": price,
                "volume": volume,
            },
            sort_keys=True,
        )
        source_hash = hashlib.sha256(source.encode("utf-8")).hexdigest()
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO ticks"
                "(exchange, pair, tick_timestamp, price, volume,"
                " source_hash) VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(exchange, pair, tick_timestamp, source_hash)"
                " DO NOTHING",
                (
                    "cryptocom",
                    pair,
                    timestamp,
                    price,
                    volume,
                    source_hash,
                ),
            )
        self.adapter.set_quote(pair, price)

    def ingest_bar(
        self,
        *,
        pair: str,
        timestamp: str,
        open_price: str,
        high_price: str,
        low_price: str,
        close_price: str,
        volume: str,
    ) -> None:
        if not isinstance(self.adapter, PaperAdapter):
            raise AdapterError("bar ingestion is only available in paper mode")
        source = json.dumps(
            {
                "exchange": "cryptocom",
                "pair": pair,
                "timestamp": timestamp,
                "open": open_price,
                "high": high_price,
                "low": low_price,
                "close": close_price,
                "volume": volume,
            },
            sort_keys=True,
        )
        source_hash = hashlib.sha256(source.encode("utf-8")).hexdigest()
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO market_bars"
                "(exchange, pair, bar_timestamp, open_price, high_price,"
                " low_price, close_price, volume, source_hash)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(exchange, pair, bar_timestamp) DO NOTHING",
                (
                    "cryptocom",
                    pair,
                    timestamp,
                    open_price,
                    high_price,
                    low_price,
                    close_price,
                    volume,
                    source_hash,
                ),
            )
        self.adapter.set_quote(pair, close_price)

    def _client_order_id(self, idempotency_key: str) -> str:
        value = uuid5(
            NAMESPACE_URL,
            f"cryptocom:{self.settings.mode}:{idempotency_key}",
        ).hex
        return f"cryptocom-{value[:24]}"

    def submit_order(
        self,
        *,
        pair: str,
        side: str,
        order_type: str,
        qty: str,
        limit_price: str | None,
        idempotency_key: str,
        allow_autobalancer: bool = True,
        asset_class: str = "spot_crypto",
    ) -> dict[str, object]:
        with self._reconciliation_lock:
            return self._submit_order(
                pair=pair,
                side=side,
                order_type=order_type,
                qty=qty,
                limit_price=limit_price,
                idempotency_key=idempotency_key,
                allow_autobalancer=allow_autobalancer,
                asset_class=asset_class,
            )

    def _submit_order(
        self,
        *,
        pair: str,
        side: str,
        order_type: str,
        qty: str,
        limit_price: str | None,
        idempotency_key: str,
        allow_autobalancer: bool = True,
        asset_class: str = "spot_crypto",
    ) -> dict[str, object]:
        if self.settings.mode == "observe":
            raise RiskRejection(
                "OBSERVE mode blocks order submission"
            )
        order = {
            "exchange": "cryptocom",
            "pair": pair,
            "side": side.lower(),
            "order_type": order_type.lower(),
            "qty": qty,
            "limit_price": limit_price,
            "asset_class": asset_class,
        }
        client_order_id = self._client_order_id(idempotency_key)
        payload = json.dumps(order, sort_keys=True)
        existing = self._existing_order(client_order_id)
        if existing is not None:
            if existing["payload_json"] != payload:
                raise IdempotencyConflict(
                    "idempotency key was reused with a different order"
                )
            return existing

        quote: dict[str, object] | None = None
        if self.settings.mode == "live_armed":
            self.risk.validate_order(order)
        else:
            if self.autobalancer is not None and allow_autobalancer:
                caps = self.autobalancer.caps()
                trade_price = (
                    Decimal(str(limit_price))
                    if limit_price is not None
                    else Decimal(str(self.adapter.get_quote(pair)["price"]))
                )
                try:
                    notional = Decimal(qty) * trade_price
                except InvalidOperation as error:
                    raise RiskRejection(
                        "order qty must be numeric"
                    ) from error
                if not notional.is_finite():
                    raise RiskRejection("order notional must be finite")
                if notional > Decimal(str(caps["max_order_notional"])):
                    raise RiskRejection(
                        "autobalancer order notional cap exceeded"
                    )
                if order_type not in caps["allowed_order_types"]:
                    raise RiskRejection(
                        "autobalancer order type is not allowed"
                    )
            quote = self.adapter.get_quote(pair)
            balances = self._active_balances()
            positions = self.adapter.positions()
            self.risk.evaluate(order, quote, balances, positions)

        created_at = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO orders"
                "(client_order_id, exchange, pair, side, order_type, qty,"
                " limit_price, status, created_at, updated_at, payload_json)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)",
                (
                    client_order_id,
                    order["exchange"],
                    pair,
                    order["side"],
                    order["order_type"],
                    qty,
                    limit_price,
                    created_at,
                    created_at,
                    payload,
                ),
            )
            if self.settings.mode == "live_armed":
                connection.execute(
                    "INSERT INTO runtime_state(key, value, updated_at)"
                    " VALUES('reconciliation_ready', '0', CURRENT_TIMESTAMP)"
                    " ON CONFLICT(key) DO UPDATE SET value = '0',"
                    " updated_at = CURRENT_TIMESTAMP"
                )

        adapter_order = dict(order)
        adapter_order["client_order_id"] = client_order_id
        try:
            result = self.adapter.submit_order(adapter_order)
        except AdapterError as error:
            if isinstance(self.adapter, CryptoComAdapter):
                self.database.risk_event(
                    "submission_unconfirmed",
                    "error",
                    str(error),
                    {"client_order_id": client_order_id},
                )
            else:
                self._mark_order_rejected(client_order_id, str(error))
            raise

        status = str(result.get("status", "open"))
        exchange_order_id = result.get("exchange_order_id")
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE orders SET exchange_order_id = ?, status = ?, "
                "updated_at = ? WHERE client_order_id = ?",
                (
                    str(exchange_order_id) if exchange_order_id else None,
                    status,
                    datetime.now(timezone.utc).isoformat(),
                    client_order_id,
                ),
            )
            if status == "filled" and result.get("fill_qty") is not None:
                reference_price = result.get("reference_price")
                if reference_price is None:
                    if quote is None:
                        raise AdapterError("filled order omitted reference price")
                    reference_price = quote["price"]
                order_row = connection.execute(
                    "SELECT id FROM orders "
                    "WHERE client_order_id = ?",
                    (client_order_id,),
                ).fetchone()
                if order_row is None:
                    raise RuntimeError("submitted order row is missing")
                execution_timestamp = self._execution_timestamp(
                    result.get("execution_timestamp")
                )
                connection.execute(
                    "INSERT INTO fills"
                    "(order_id, fill_price, fill_qty, fee, fee_asset,"
                    " reference_price, slippage_bps, execution_timestamp)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        order_row["id"],
                        str(result["fill_price"]),
                        str(result["fill_qty"]),
                        str(result.get("fee", "0")),
                        str(result.get("fee_asset", "USD")),
                        str(reference_price),
                        str(result.get("slippage_bps", "0")),
                        execution_timestamp,
                    ),
                )
                connection.execute(
                    "INSERT INTO executions"
                    "(order_id, exchange_execution_id, fill_price, fill_qty,"
                    " fee, fee_asset, slippage_vs_reference,"
                    " execution_timestamp, payload_json)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        order_row["id"],
                        str(result.get("exchange_execution_id", "")),
                        str(result["fill_price"]),
                        str(result["fill_qty"]),
                        str(result.get("fee", "0")),
                        str(result.get("fee_asset", "USD")),
                        str(result.get("slippage_bps", "0")),
                        execution_timestamp,
                        json.dumps(result, sort_keys=True),
                    ),
                )
        self.database.audit(
            "order_submitted",
            "system",
            "broker adapter accepted order",
            {"client_order_id": client_order_id, "status": status},
        )
        return self._existing_order(client_order_id) or {
            "client_order_id": client_order_id,
            "status": status,
        }

    def _existing_order(
        self, client_order_id: str
    ) -> dict[str, object] | None:
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT client_order_id, exchange_order_id, exchange, pair,"
                " side, order_type, qty, limit_price, status, created_at,"
                " updated_at, payload_json FROM orders "
                "WHERE client_order_id = ?",
                (client_order_id,),
            ).fetchone()
        return dict(row) if row else None

    def _mark_order_rejected(
        self, client_order_id: str, reason: str
    ) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE orders SET status = 'rejected', updated_at = ? "
                "WHERE client_order_id = ?",
                (datetime.now(timezone.utc).isoformat(), client_order_id),
            )
        self.database.risk_event(
            "adapter_rejection",
            "error",
            reason,
            {"client_order_id": client_order_id},
        )
        if self.streams is not None:
            self.streams.emit(
                "diagnostics",
                severity="error",
                source="adapter",
                status="order_rejected",
                payload={
                    "client_order_id": client_order_id,
                    "message": reason,
                    "suggested_self_fix": (
                        "check auth/circuit state and retry safely"
                    ),
                },
            )

    def _execution_timestamp(self, value: object) -> str:
        if isinstance(value, (int, float)):
            timestamp = float(value)
            if timestamp > 100000000000:
                timestamp /= 1000
            return datetime.fromtimestamp(
                timestamp, timezone.utc
            ).isoformat()
        if isinstance(value, str):
            return value
        return datetime.now(timezone.utc).isoformat()

    def cancel_all_open_orders(self) -> dict[str, object]:
        with self._reconciliation_lock:
            return self._cancel_all_open_orders()

    def _cancel_all_open_orders(self) -> dict[str, object]:
        if self.settings.mode == "observe":
            raise AdapterError(
                "OBSERVE mode blocks order cancellation"
            )
        if isinstance(self.adapter, CryptoComAdapter):
            self.database.set_reconciliation_ready(False)
        result = self.adapter.cancel_all_orders()
        now = datetime.now(timezone.utc).isoformat()
        if not isinstance(self.adapter, CryptoComAdapter):
            with self.database.transaction() as connection:
                connection.execute(
                    "UPDATE orders SET status = 'cancelled', updated_at = ? "
                    "WHERE status IN ('open', 'partially_filled')",
                    (now,),
                )
        self.database.audit(
            "cancel_all",
            "operator",
            "operator cancel-all request",
            result,
        )
        return result

    def flatten_positions(self) -> dict[str, object]:
        if self.settings.mode == "observe":
            raise RiskRejection(
                "OBSERVE mode blocks position flattening"
            )
        if self.settings.mode == "live_armed":
            if not self.database.reconciliation_ready():
                raise RiskRejection(
                    "live reconciliation readiness is not established"
                )
            self._require_live_trade_permission()
            raise RiskRejection(
                "live flatten requires confirmed cancellations and is not supported"
            )
        self.cancel_all_open_orders()
        positions = self.adapter.positions()
        balances = self.adapter.balances()
        targets: dict[str, Decimal] = {}
        for position in positions:
            pair = str(position.get("pair", ""))
            qty = Decimal(str(position.get("qty", "0")))
            if pair and qty > 0:
                targets[pair] = qty
        for pair in self.settings.cryptocom_pairs:
            base = pair.split("_", 1)[0]
            values = balances.get(base, {})
            available = Decimal(
                str(values.get("available", "0"))
            )
            held = Decimal(str(values.get("held", "0")))
            qty = available + held
            if qty > 0:
                targets[pair] = qty
        submitted = []
        for pair, qty in targets.items():
            idempotency_key = (
                f"flatten:{pair}:{int(time.time() * 1000)}"
            )
            result = self.submit_order(
                pair=pair,
                side="sell",
                order_type="market",
                qty=str(qty),
                limit_price=None,
                idempotency_key=idempotency_key,
                allow_autobalancer=False,
            )
            submitted.append(result)
        self.database.audit(
            "flatten",
            "operator",
            "operator emergency flatten",
            {"submitted": len(submitted)},
        )
        return {"status": "ok", "submitted": submitted}

    def readiness(self) -> dict[str, object]:
        credentials_loaded = bool(
            self.settings.cryptocom_api_key
            and self.settings.cryptocom_api_secret
        )
        endpoint_handshake = False
        handshake_error = None
        try:
            self.adapter.get_quote(self.settings.cryptocom_pairs[0])
            endpoint_handshake = True
        except AdapterError as error:
            handshake_error = str(error)
        permission_status = (
            self.adapter.permission_status()
            if hasattr(self.adapter, "permission_status")
            else {
                "read_only_key": False,
                "trade_permission": False,
                "permission_error": "adapter lacks permission check",
            }
        )
        fresh_research = False
        fresh_research_age = None
        if self.adaptive is not None:
            snapshot = self.adaptive.research.snapshot(limit=100)
            rows = snapshot["rows"]
            fresh_research = bool(rows) and all(
                bool(row["fresh"]) for row in rows
            )
            if rows:
                fresh_research_age = max(
                    float(row["age_seconds"]) for row in rows
                )
        reconciliation_clean = self.database.reconciliation_ready()
        live_activation_ready = credentials_loaded and not self.settings.mirror_read_only
        live_routing_armed = bool(
            self.settings.mode == "live_armed"
            and credentials_loaded
        )
        return {
            "mode": self.settings.mode,
            "credentials_loaded": credentials_loaded,
            "endpoint_verified": (
                self.settings.live_endpoint_verified
            ),
            "endpoint_handshake": endpoint_handshake,
            "endpoint_error": handshake_error,
            "api_connected": endpoint_handshake,
            "read_only_key": permission_status["read_only_key"],
            "read_access": permission_status.get("read_access"),
            "trade_permission": permission_status["trade_permission"],
            "permission_error":
                permission_status["permission_error"],
            "exchange_clock_verified": None,
            "clock_error": (
                "Crypto.com does not document a server-time endpoint"
                if isinstance(self.adapter, CryptoComAdapter)
                else None
            ),
            "fresh_research": fresh_research,
            "fresh_research_age_seconds": fresh_research_age,
            "hard_risk_caps_active": False,
            "max_notional_cap": None,
            "live_trading_safeguards_disabled": True,
            "activation_readiness_gate_enforced": False,
            "live_activation_ready": live_activation_ready,
            "reconciliation_clean": reconciliation_clean,
            "live_routing_armed": live_routing_armed,
            "live_routing_locked": not live_routing_armed,
        }

    def activate_live(
        self,
        *,
        actor: str,
        reason: str,
    ) -> dict[str, object]:
        if self.settings.mode != "observe":
            raise RiskRejection(
                "LIVE_ARMED activation requires OBSERVE mode"
            )
        live_settings = replace(self.settings, mode="live_armed")
        try:
            live_settings.validate()
        except ValueError as error:
            raise RiskRejection(str(error)) from error
        self.database.set_execution_mode(
            "live_armed",
            actor,
            reason,
        )
        self.settings = live_settings
        if hasattr(self.adapter, "set_execution_mode"):
            self.adapter.set_execution_mode("live_armed")
        return self.readiness()

    def drop_to_observe(
        self,
        *,
        actor: str,
        reason: str,
    ) -> dict[str, object]:
        self.database.set_execution_mode(
            "observe",
            actor,
            reason,
        )
        self.settings = replace(self.settings, mode="observe")
        if hasattr(self.adapter, "set_execution_mode"):
            self.adapter.set_execution_mode("observe")
        return self.readiness()

    def _active_balances(self) -> dict[str, dict[str, str]]:
        balances = self.adapter.balances()
        if self.vault is None:
            return balances
        return self.vault.active_balances(balances)

    def capabilities(self) -> dict[str, object]:
        return {
            "adapter": self.adapter.capabilities(),
            "asset_classes": {
                "spot_crypto": {
                    "supported": True,
                    "live_execution": (
                        self.settings.mode == "live_armed"
                    ),
                },
                "derivatives": {
                    "supported": False,
                    "live_execution": False,
                    "reason": "Crypto.com derivatives execution is unsupported",
                },
                "us_equity": {
                    "supported": False,
                    "live_execution": False,
                    "reason": "U.S. equity execution is unsupported",
                },
                "tokenized_stock": {
                    "supported": False,
                    "live_execution": False,
                    "reason": "Tokenized stock execution is unsupported",
                },
            },
        }

    def research_status(self) -> dict[str, object]:
        if self.adaptive is None:
            return {"status": "not_configured"}
        return self.adaptive.research.status()

    def research_snapshot(self) -> dict[str, object]:
        if self.adaptive is None:
            return {"status": "not_configured", "rows": []}
        return self.adaptive.research.snapshot()

    def adaptive_status(self) -> dict[str, object]:
        if self.adaptive is None:
            return {"status": "not_configured"}
        return self.adaptive.status()

    def run_walk_forward(self) -> dict[str, object]:
        if self.adaptive is None:
            raise RuntimeError("adaptive engine is not configured")
        return self.adaptive.run_walk_forward()

    def decision_explainability(self, limit: int = 100) -> dict[str, object]:
        with self.database.connection() as connection:
            rows = [
                dict(row)
                for row in connection.execute(
                    "SELECT d.id, d.pair, d.action, d.inputs_hash,"
                    " d.exchange_json, d.external_json, d.vetoes_json,"
                    " d.confidence, d.created_at, s.payload_json AS features_json"
                    " FROM decision_explainability d"
                    " LEFT JOIN signals s ON s.exchange = 'cryptocom'"
                    " AND s.pair = d.pair AND s.strategy = 'adaptive'"
                    " AND s.inputs_hash = d.inputs_hash"
                    " ORDER BY d.id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            ]
        return {"status": "ok", "rows": rows}

    def start_strategy_loop(
        self,
        *,
        pair: str,
        qty: str,
        interval_seconds: float = 60,
        threshold_bps: float = 50,
    ) -> dict[str, object]:
        if interval_seconds <= 0:
            raise ValueError("interval_seconds must be positive")
        if threshold_bps <= 0:
            raise ValueError("threshold_bps must be positive")
        with self._strategy_lock:
            if self._strategy_thread is not None and (
                self._strategy_thread.is_alive()
            ):
                return dict(self._strategy_status)
            self._strategy_stop.clear()
            self._strategy_status.update({
                "running": True,
                "pair": pair,
                "qty": qty,
                "interval_seconds": interval_seconds,
                "threshold_bps": threshold_bps,
                "last_evaluation": None,
                "last_action": "starting",
                "error": None,
            })
            self._strategy_thread = Thread(
                target=self._strategy_worker,
                kwargs={
                    "pair": pair,
                    "qty": qty,
                    "interval_seconds": interval_seconds,
                    "threshold_bps": threshold_bps,
                },
                name="cryptocom-strategy",
                daemon=True,
            )
            self._strategy_thread.start()
        return dict(self._strategy_status)

    def stop_strategy_loop(self) -> dict[str, object]:
        self._strategy_stop.set()
        thread = self._strategy_thread
        if thread is not None:
            thread.join(timeout=2)
        with self._strategy_lock:
            self._strategy_status["running"] = False
            self._strategy_status["last_action"] = "stopped"
        return dict(self._strategy_status)

    def strategy_status(self) -> dict[str, object]:
        with self._strategy_lock:
            status = dict(self._strategy_status)
        status["running"] = bool(
            self._strategy_thread is not None
            and self._strategy_thread.is_alive()
        )
        return status

    def _strategy_worker(
        self,
        *,
        pair: str,
        qty: str,
        interval_seconds: float,
        threshold_bps: float,
    ) -> None:
        while not self._strategy_stop.wait(0):
            try:
                quote = self.adapter.get_quote(pair)
                if self.adaptive is not None:
                    live = self.settings.mode == "live_armed"
                    decision = self.adaptive.score(
                        pair, quote, ignore_vetoes=live
                    )
                    side = str(decision["action"])
                    confidence = float(decision["confidence"])
                    vetoes = list(decision["vetoes"])
                    if (
                        (live and abs(confidence) < 0.15)
                        or (not live and (confidence < 0.15 or vetoes))
                    ):
                        side = "hold"
                else:
                    price = Decimal(str(quote["price"]))
                    high = Decimal(str(quote.get("high", quote["price"])))
                    low = Decimal(str(quote.get("low", quote["price"])))
                    midpoint = (high + low) / Decimal("2")
                    threshold = Decimal(str(threshold_bps)) / Decimal("10000")
                    if price <= midpoint * (Decimal("1") - threshold):
                        side = "buy"
                    elif price >= midpoint * (Decimal("1") + threshold):
                        side = "sell"
                    else:
                        side = "hold"
                with self._strategy_lock:
                    self._strategy_status["last_evaluation"] = (
                        datetime.now(timezone.utc).isoformat()
                    )
                if side == "hold":
                    with self._strategy_lock:
                        self._strategy_status["last_action"] = "hold"
                else:
                    idempotency_key = (
                        f"strategy:{pair}:{int(time.time() * 1000)}"
                    )
                    submit = lambda: self.submit_order(
                        pair=pair,
                        side=side,
                        order_type="market",
                        qty=qty,
                        limit_price=None,
                        idempotency_key=idempotency_key,
                    )
                    if self.worker_pool is not None:
                        result = self.worker_pool.submit_oms(
                            submit
                        ).result(timeout=20)
                    else:
                        result = submit()
                    with self._strategy_lock:
                        self._strategy_status["last_action"] = (
                            f"{side}:{result['client_order_id']}"
                        )
            except (AdapterError, RiskRejection, IdempotencyConflict) as error:
                with self._strategy_lock:
                    self._strategy_status["error"] = str(error)
                    self._strategy_status["last_action"] = "blocked"
                self.database.risk_event(
                    "strategy_loop",
                    "warning",
                    str(error),
                    {"pair": pair},
                )
            except (InvalidOperation, ValueError, sqlite3.Error) as error:
                with self._strategy_lock:
                    self._strategy_status["error"] = str(error)
                    self._strategy_status["last_action"] = "error"
                self.database.risk_event(
                    "strategy_loop",
                    "error",
                    str(error),
                    {"pair": pair},
                )
            if self._strategy_stop.wait(interval_seconds):
                break
        with self._strategy_lock:
            self._strategy_status["running"] = False

    def reconcile(self) -> dict[str, object]:
        with self._reconciliation_lock:
            self.database.set_reconciliation_ready(False)
            return self._reconcile()

    def _reconcile(self) -> dict[str, object]:
        def record_failure(error: AdapterError, details: dict[str, object]) -> None:
            self.database.risk_event(
                "reconciliation_failure", "error", str(error), details
            )
            if self.live_activity is not None:
                self.live_activity.emit(
                    worker="oms", stage="reconcile_failed",
                    task="reconciliation", result=str(error),
                    status="failed", severity="error",
                )

        if self.live_activity is not None:
            self.live_activity.emit(
                worker="oms",
                stage="reconcile_started",
                task="reconciliation",
                looking_for="balances, positions, open orders, clock",
                status="running",
            )
        try:
            balances = self.adapter.balances()
            if self.live_activity is not None:
                self.live_activity.emit(
                    worker="oms",
                    stage="balances_found",
                    task="reconciliation",
                    looking_for="account balances",
                    result=f"assets={len(balances)}",
                    status="running",
                )
            positions = self.adapter.positions()
            if self.live_activity is not None:
                self.live_activity.emit(
                    worker="oms",
                    stage="positions_found",
                    task="reconciliation",
                    looking_for="active positions",
                    result=f"positions={len(positions)}",
                    status="running",
                )
            open_orders = self.adapter.open_orders()
            if self.live_activity is not None:
                self.live_activity.emit(
                    worker="oms",
                    stage="open_orders_found",
                    task="reconciliation",
                    looking_for="open orders",
                    result=f"orders={len(open_orders)}",
                    status="running",
                )
            server_timestamp = self.adapter.clock_timestamp()
        except AdapterError as error:
            record_failure(error, {})
            raise
        now = datetime.now(timezone.utc).isoformat()
        drift = []
        if abs(time.time() - server_timestamp) > 5:
            drift.append(
                {
                    "type": "clock_skew",
                    "local": time.time(),
                    "remote": server_timestamp,
                }
            )

        with self.database.connection() as connection:
            local_open = [
                dict(row)
                for row in connection.execute(
                    "SELECT id, client_order_id, exchange_order_id, pair,"
                    " side, status "
                    "FROM orders "
                    "WHERE status IN ('pending', 'open', 'partially_filled')"
                ).fetchall()
            ]

        queried_statuses: dict[str, str] = {}
        for row in local_open:
            exchange_order_id = row.get("exchange_order_id")
            recovered_id = exchange_order_id is None
            try:
                if exchange_order_id is None:
                    if not isinstance(self.adapter, CryptoComAdapter):
                        drift.append({
                            "type": "unknown_exchange_order_id",
                            "id": str(row["client_order_id"]),
                        })
                        continue
                    remote = self.adapter.query_order_by_client(
                        str(row["client_order_id"])
                    )
                    exchange_order_id = str(remote["exchange_order_id"])
                else:
                    remote = self.adapter.query_order(str(exchange_order_id))
                if isinstance(self.adapter, CryptoComAdapter) and (
                    remote.get("instrument_name") != row["pair"]
                    or str(remote.get("side", "")).lower() != row["side"]
                ):
                    raise AdapterError("exchange order details do not match local order")
                if recovered_id:
                    with self.database.transaction() as connection:
                        connection.execute(
                            "UPDATE orders SET exchange_order_id = ?, updated_at = ? "
                            "WHERE id = ?",
                            (exchange_order_id, now, row["id"]),
                        )
                    row["exchange_order_id"] = exchange_order_id
            except AdapterError as error:
                record_failure(error, {
                    "client_order_id": str(row["client_order_id"]),
                })
                raise
            status = str(remote.get("status", "")).lower()
            queried_statuses[str(exchange_order_id)] = status
            has_fills = status in {
                "filled",
                "complete",
                "partial",
                "partially_filled",
            } or Decimal(str(remote.get("filled_qty", "0"))) > 0
            if has_fills:
                try:
                    trades = self.adapter.order_trades(
                        str(exchange_order_id)
                    )
                except AdapterError as error:
                    record_failure(error, {"exchange_order_id": str(exchange_order_id)})
                    raise
                if isinstance(self.adapter, CryptoComAdapter):
                    recovered_qty = sum(
                        (Decimal(str(trade["quantity"])) for trade in trades),
                        Decimal("0"),
                    )
                    expected_qty = Decimal(str(remote["filled_qty"]))
                    if recovered_qty != expected_qty or (
                        status == "filled" and expected_qty <= 0
                    ):
                        error = AdapterError(
                            "recovered trades do not match executed quantity"
                        )
                        record_failure(error, {
                            "exchange_order_id": str(exchange_order_id),
                        })
                        raise error
                applied_count = self._apply_trades(
                    int(row["id"]),
                    str(row["pair"]),
                    str(row["side"]),
                    trades,
                )
                if applied_count and status in {"filled", "complete"}:
                    drift.append(
                        {
                            "type": "filled_unconfirmed",
                            "id": str(exchange_order_id),
                        }
                    )
                elif applied_count:
                    drift.append(
                        {
                            "type": "partial_fill_unconfirmed",
                            "id": str(exchange_order_id),
                        }
                    )

        with self.database.transaction() as connection:
            for asset, values in balances.items():
                connection.execute(
                    "INSERT INTO balances"
                    "(exchange, asset, available, held,"
                    " last_reconciled_at) VALUES"
                    " ('cryptocom', ?, ?, ?, ?)"
                    " ON CONFLICT(exchange, asset) DO UPDATE SET"
                    " available = excluded.available,"
                    " held = excluded.held,"
                    " last_reconciled_at = excluded.last_reconciled_at",
                    (
                        asset,
                        str(values.get("available", "0")),
                        str(values.get("held", "0")),
                        now,
                    ),
                )
            for position in positions:
                asset = str(position.get("asset", ""))
                pair = str(position.get("pair", ""))
                if not asset:
                    continue
                connection.execute(
                    "INSERT INTO positions"
                    "(exchange, pair, asset, qty, cost_basis,"
                    " realized_pnl, unrealized_pnl,"
                    " last_reconciled_at) VALUES"
                    " ('cryptocom', ?, ?, ?, '0', '0', '0', ?)"
                    " ON CONFLICT(exchange, pair, asset) DO UPDATE SET"
                    " qty = excluded.qty,"
                    " last_reconciled_at = excluded.last_reconciled_at",
                    (
                        pair,
                        asset,
                        str(position.get("qty", "0")),
                        now,
                    ),
                )
            remote_ids = {
                str(order.get("exchange_order_id"))
                for order in open_orders
                if order.get("exchange_order_id") is not None
            }
            local_ids = {
                str(row["exchange_order_id"])
                for row in local_open
                if row["exchange_order_id"] is not None
            }
            for missing in remote_ids - local_ids:
                drift.append({"type": "orphan_remote_order", "id": missing})
                remote_order = next(
                    order
                    for order in open_orders
                    if str(order.get("exchange_order_id")) == missing
                )
                client_order_id = str(
                    remote_order.get("client_oid")
                    or remote_order.get("client_order_id")
                    or f"orphan:{missing}"
                )
                pair = str(
                    remote_order.get("instrument_name")
                    or remote_order.get("pair")
                    or ""
                )
                side = str(remote_order.get("side", "")).lower()
                order_type = str(remote_order.get(
                    "order_type", remote_order.get("type", "")
                )).lower()
                quantity = remote_order.get("quantity", remote_order.get("qty"))
                limit_price = remote_order.get(
                    "limit_price", remote_order.get("price")
                )
                try:
                    quantity_decimal = Decimal(str(quantity))
                    limit_decimal = (
                        Decimal(str(limit_price))
                        if limit_price is not None
                        else None
                    )
                except InvalidOperation as error:
                    raise AdapterError("invalid orphan order quantities") from error
                if (
                    not pair or side not in {"buy", "sell"} or not order_type
                    or not quantity_decimal.is_finite() or quantity_decimal <= 0
                    or (order_type == "limit" and limit_decimal is None)
                    or (limit_decimal is not None and (
                        not limit_decimal.is_finite() or limit_decimal <= 0
                    ))
                ):
                    raise AdapterError("incomplete orphan order details")
                connection.execute(
                    "INSERT OR IGNORE INTO orders"
                    "(client_order_id, exchange_order_id, exchange, pair,"
                    " side, order_type, qty, limit_price, status,"
                    " created_at, updated_at, payload_json) VALUES"
                    " (?, ?, 'cryptocom', ?, ?, ?, ?, ?, 'open', ?, ?, ?)",
                    (
                        client_order_id,
                        missing,
                        pair,
                        side,
                        order_type,
                        str(quantity_decimal),
                        str(limit_decimal) if limit_decimal is not None else None,
                        now,
                        now,
                        json.dumps(remote_order, sort_keys=True),
                    ),
                )
            for missing in local_ids - remote_ids:
                if queried_statuses.get(missing) not in {
                    "filled",
                    "complete",
                    "cancelled",
                    "expired",
                    "rejected",
                }:
                    drift.append(
                        {"type": "missing_remote_order", "id": missing}
                    )
            for exchange_order_id, status in queried_statuses.items():
                if status in {"filled", "complete"}:
                    connection.execute(
                        "UPDATE orders SET status = 'filled', updated_at = ? "
                        "WHERE exchange_order_id = ?",
                        (now, exchange_order_id),
                    )
                elif status in {"partial", "partially_filled"}:
                    connection.execute(
                        "UPDATE orders SET status = 'partially_filled', "
                        "updated_at = ? WHERE exchange_order_id = ?",
                        (now, exchange_order_id),
                    )
                elif status in {"cancelled", "expired", "rejected"}:
                    connection.execute(
                        "UPDATE orders SET status = ?, updated_at = ? "
                        "WHERE exchange_order_id = ?",
                        (status, now, exchange_order_id),
                    )
                elif status == "open":
                    connection.execute(
                        "UPDATE orders SET status = 'open', updated_at = ? "
                        "WHERE exchange_order_id = ?",
                        (now, exchange_order_id),
                    )
            connection.execute(
                "INSERT INTO reconciliation"
                "(exchange, status, drift_detected, payload_json)"
                " VALUES ('cryptocom', ?, ?, ?)",
                (
                    "drift" if drift else "ok",
                    1 if drift else 0,
                    json.dumps({"drift": drift}, sort_keys=True),
                ),
            )
        self.database.audit(
            "reconciliation",
            "system",
            "drift check completed",
            {"drift": drift},
        )
        if drift:
            if self.streams is not None:
                self.streams.emit(
                    "diagnostics",
                    severity="error",
                    source="reconciliation",
                    status="drift_hold",
                    payload={"drift": drift},
                )
            if self.autobalancer is not None:
                self.autobalancer.evaluate(
                    drift_detected=True,
                )
        if self.live_activity is not None:
            self.live_activity.emit(
                worker="oms",
                stage="reconcile_complete",
                task="reconciliation",
                looking_for="balances, positions, open orders, clock",
                result=f"drift={len(drift)}",
                status="complete",
                severity="error" if drift else "info",
            )
        self.database.set_reconciliation_ready(not bool(drift))
        return {
            "status": "drift" if drift else "ok",
            "drift_detected": bool(drift),
            "drift": drift,
            "checked_at": now,
        }

    def autobalance_status(self) -> dict[str, object]:
        if self.autobalancer is None:
            return {"status": "not_configured"}
        return self.autobalancer.status()

    def _apply_trades(
        self,
        order_id: int,
        pair: str,
        side: str,
        trades: list[dict[str, object]],
    ) -> int:
        applied = 0
        for trade in trades:
            try:
                exchange_execution_id = str(trade["trade_id"])
                fill_price = Decimal(str(trade["price"]))
                fill_qty = Decimal(str(trade["quantity"]))
                fee = Decimal(str(trade["fee"]))
                fee_asset = trade["fee_currency"]
                timestamp = trade["create_time"]
            except (KeyError, InvalidOperation, ValueError) as error:
                raise AdapterError("trade is missing required fill fields") from error
            if (
                not exchange_execution_id
                or not fill_price.is_finite() or fill_price <= 0
                or not fill_qty.is_finite() or fill_qty <= 0
                or not fee.is_finite()
                or not isinstance(fee_asset, str) or not fee_asset
            ):
                raise AdapterError("trade has invalid fill fields")
            execution_timestamp = self._execution_timestamp(
                timestamp
            )
            with self.database.transaction() as connection:
                existing = connection.execute(
                    "SELECT order_id, fill_price, fill_qty, fee, fee_asset "
                    "FROM executions "
                    "WHERE exchange_execution_id = ?",
                    (exchange_execution_id,),
                ).fetchone()
                if existing is not None:
                    if (
                        existing["order_id"] != order_id
                        or Decimal(str(existing["fill_price"])) != fill_price
                        or Decimal(str(existing["fill_qty"])) != fill_qty
                        or Decimal(str(existing["fee"])) != fee
                        or existing["fee_asset"] != fee_asset
                    ):
                        raise AdapterError("trade ID conflicts with existing execution")
                    continue
                connection.execute(
                    "INSERT INTO fills"
                    "(order_id, fill_price, fill_qty, fee, fee_asset,"
                    " reference_price, slippage_bps, execution_timestamp)"
                    " VALUES (?, ?, ?, ?, ?, ?, '0', ?)",
                    (
                        order_id,
                        str(fill_price),
                        str(fill_qty),
                        str(fee),
                        fee_asset,
                        str(fill_price),
                        execution_timestamp,
                    ),
                )
                connection.execute(
                    "INSERT INTO executions"
                    "(order_id, exchange_execution_id, fill_price, fill_qty,"
                    " fee, fee_asset, slippage_vs_reference,"
                    " execution_timestamp, payload_json)"
                    " VALUES (?, ?, ?, ?, ?, ?, '0', ?, ?)",
                    (
                        order_id,
                        exchange_execution_id,
                        str(fill_price),
                        str(fill_qty),
                        str(fee),
                        fee_asset,
                        execution_timestamp,
                        json.dumps(trade, sort_keys=True),
                    ),
                )
                self._apply_fill_position(
                    connection, pair, side, fill_qty, fill_price
                )
            applied += 1
        return applied

    def _apply_fill_position(
        self,
        connection: sqlite3.Connection,
        pair: str,
        side: str,
        fill_qty: Decimal,
        fill_price: Decimal,
    ) -> None:
        base = pair.split("_", 1)[0]
        now = datetime.now(timezone.utc).isoformat()
        row = connection.execute(
            "SELECT qty, cost_basis, realized_pnl FROM positions "
            "WHERE exchange = 'cryptocom' AND pair = ? AND asset = ?",
            (pair, base),
        ).fetchone()
        old_qty = Decimal(str(row["qty"])) if row else Decimal("0")
        old_cost = Decimal(str(row["cost_basis"])) if row else Decimal("0")
        old_realized = (
            Decimal(str(row["realized_pnl"]))
            if row
            else Decimal("0")
        )
        if side == "buy":
            new_qty = old_qty + fill_qty
            new_cost = (
                (old_qty * old_cost + fill_qty * fill_price)
                / new_qty
                if new_qty
                else Decimal("0")
            )
            realized = old_realized
        else:
            new_qty = old_qty - fill_qty
            if new_qty < 0:
                raise RuntimeError(
                    "reconciliation fill exceeds local position"
                )
            realized = old_realized + (
                fill_price - old_cost
            ) * fill_qty
            new_cost = old_cost if new_qty else Decimal("0")
        connection.execute(
            "INSERT INTO positions"
            "(exchange, pair, asset, qty, cost_basis, realized_pnl,"
            " unrealized_pnl, last_reconciled_at) VALUES"
            " ('cryptocom', ?, ?, ?, ?, ?, '0', ?)"
            " ON CONFLICT(exchange, pair, asset) DO UPDATE SET"
            " qty = excluded.qty,"
            " cost_basis = excluded.cost_basis,"
            " realized_pnl = excluded.realized_pnl,"
            " last_reconciled_at = excluded.last_reconciled_at",
            (
                pair,
                base,
                str(new_qty),
                str(new_cost),
                str(realized),
                now,
            ),
        )

    def state(self) -> dict[str, object]:
        with self.database.connection() as connection:
            balances = [
                dict(row)
                for row in connection.execute(
                    "SELECT asset, available, held, last_reconciled_at "
                    "FROM balances WHERE exchange = 'cryptocom'"
                ).fetchall()
            ]
            positions = [
                dict(row)
                for row in connection.execute(
                    "SELECT pair, asset, qty, cost_basis, realized_pnl,"
                    " unrealized_pnl, last_reconciled_at FROM positions "
                    "WHERE exchange = 'cryptocom'"
                ).fetchall()
            ]
            open_orders = [
                dict(row)
                for row in connection.execute(
                    "SELECT client_order_id, exchange_order_id, pair, side,"
                    " order_type, qty, limit_price, status, created_at,"
                    " updated_at FROM orders "
                    "WHERE status IN ('open', 'partially_filled')"
                    " ORDER BY created_at DESC"
                ).fetchall()
            ]
        return {
            "mode": self.database.execution_mode(),
            "paper_armed": self.database.paper_armed(),
            "reconciliation_ready":
                self.database.reconciliation_ready(),
            "balances": balances,
            "positions": positions,
            "open_orders": open_orders,
        }

    def funds_overview(
        self,
        *,
        currency: str = "BTC",
        network: str = "BTC",
    ) -> dict[str, object]:
        balances = self.adapter.balances()
        positions = self.adapter.positions()
        open_orders = self.adapter.open_orders()
        vault_status = (
            self.vault.status()
            if self.vault is not None
            else {
                "locked_balance": "0",
                "pending_amount": "0",
            }
        )
        locked_vault = Decimal(
            str(vault_status.get("locked_balance", "0"))
        )
        usd_balance = balances.get("USD", {})
        idle_cash = max(
            Decimal("0"),
            Decimal(str(usd_balance.get("available", "0")))
            - locked_vault,
        )
        total_equity = Decimal("0")
        for asset, values in balances.items():
            available = Decimal(str(values.get("available", "0")))
            held = Decimal(str(values.get("held", "0")))
            if asset == "USD":
                total_equity += available + held
                continue
            try:
                quote = self.adapter.get_quote(f"{asset}_USD")
                price = Decimal(str(quote["price"]))
            except (AdapterError, KeyError, InvalidOperation):
                price = Decimal("0")
            total_equity += (available + held) * price

        allocated_positions = Decimal("0")
        for position in positions:
            pair = str(position.get("pair", ""))
            qty = Decimal(str(position.get("qty", "0")))
            try:
                quote = self.adapter.get_quote(pair)
                price = Decimal(str(quote["price"]))
            except (AdapterError, KeyError, InvalidOperation):
                price = Decimal("0")
            allocated_positions += qty * price

        locked_open_orders = Decimal("0")
        for order in open_orders:
            qty = Decimal(str(
                order.get("quantity")
                or order.get("qty")
                or "0"
            ))
            price = Decimal(str(
                order.get("price")
                or order.get("limit_price")
                or "0"
            ))
            if price <= 0:
                pair = str(
                    order.get("instrument_name")
                    or order.get("pair")
                    or ""
                )
                try:
                    price = Decimal(
                        str(self.adapter.get_quote(pair)["price"])
                    )
                except (AdapterError, KeyError, InvalidOperation):
                    price = Decimal("0")
            locked_open_orders += qty * price

        deposit_address: dict[str, object] = {
            "available": False,
            "reason": "deposit address unavailable",
        }
        networks: list[dict[str, object]] = []
        history: list[dict[str, object]] = []
        fiat_info: dict[str, object] = {
            "available": False,
            "reason": "fiat deposit info unavailable",
        }
        fiat_history: list[dict[str, object]] = []
        if hasattr(self.adapter, "get_deposit_address"):
            try:
                deposit_address = self.adapter.get_deposit_address(
                    currency,
                    network,
                )
            except AdapterError as error:
                deposit_address = {
                    "available": False,
                    "reason": str(error),
                }
        if hasattr(self.adapter, "get_currency_networks"):
            try:
                networks = self.adapter.get_currency_networks(currency)
            except AdapterError:
                networks = []
        if hasattr(self.adapter, "get_deposit_history"):
            try:
                history = self.adapter.get_deposit_history(
                    currency=currency,
                    limit=100,
                )
                self._sync_deposit_history(history)
            except AdapterError:
                history = []
        if hasattr(self.adapter, "get_fiat_deposit_info"):
            fiat_info = self.adapter.get_fiat_deposit_info()
        if hasattr(self.adapter, "get_fiat_deposit_history"):
            fiat_history = self.adapter.get_fiat_deposit_history(
                limit=100
            )

        return {
            "status": "ok",
            "withdrawal_disabled": True,
            "withdrawal_routes": [],
            "allocation": {
                "total_account_equity": str(total_equity),
                "available_idle_cash": str(idle_cash),
                "locked_in_open_orders": str(locked_open_orders),
                "allocated_in_positions": str(allocated_positions),
                "locked_profit_vault": str(locked_vault),
            },
            "deposit_helper": {
                "currency": currency,
                "network": network,
                "address": deposit_address,
                "networks": networks,
            },
            "deposit_history": history,
            "fiat_deposit": {
                "info": fiat_info,
                "history": fiat_history,
            },
        }

    def _sync_deposit_history(
        self,
        history: list[dict[str, object]],
    ) -> None:
        with self.database.transaction() as connection:
            for item in history:
                connection.execute(
                    "INSERT OR IGNORE INTO deposit_history"
                    "(exchange, asset, network, amount, status, txid,"
                    " timestamp, source_hash, payload_json) "
                    "VALUES ('cryptocom', ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        str(item.get("asset", "")),
                        str(item.get("network", "")),
                        str(item.get("amount", "0")),
                        str(item.get("status", "unknown")),
                        str(item.get("txid", "")),
                        str(item.get("timestamp", "")),
                        str(item.get("source_hash", "")),
                        json.dumps(item, sort_keys=True),
                    ),
                )
