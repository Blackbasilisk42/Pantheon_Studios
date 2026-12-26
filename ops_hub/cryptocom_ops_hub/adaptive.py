from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, TypedDict
import hashlib
import json
import sqlite3

from .db import Database
from .research import ResearchWorker
from .streams import StreamStore
from .workers import WorkerPoolManager
from .live_activity import LiveActivityBuffer


DEFAULT_WEIGHTS = {
    "exchange_momentum": 0.45,
    "external_sentiment": 0.30,
    "external_spread": 0.15,
    "session_confidence": 0.10,
}


class ResearchSourceInputs(TypedDict):
    source_key: str
    category: str
    market_session: str
    latest_fetched_at: str
    fresh_samples: int
    stale_samples: int
    sentiment_input: float
    spread_input: float
    session_input: float


class AdaptiveEngine:
    def __init__(
        self,
        database: Database,
        research: ResearchWorker,
        max_weight_delta: float = 0.15,
        drawdown_rollback_cap: float = 0.05,
        weight_floor: float = 0.05,
        weight_ceiling: float = 0.60,
        streams: StreamStore | None = None,
        worker_pool: WorkerPoolManager | None = None,
        live_activity: LiveActivityBuffer | None = None,
    ) -> None:
        self.database = database
        self.research = research
        self.max_weight_delta = max_weight_delta
        self.drawdown_rollback_cap = drawdown_rollback_cap
        self.weight_floor = weight_floor
        self.weight_ceiling = weight_ceiling
        self._weights = dict(DEFAULT_WEIGHTS)
        self.streams = streams
        self.worker_pool = worker_pool
        self.live_activity = live_activity
        self._load_weights()

    def _load_weights(self) -> None:
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT weights_json FROM adaptive_weights"
                " ORDER BY id DESC LIMIT 1"
            ).fetchone()
        if row is not None:
            try:
                loaded = json.loads(row["weights_json"])
                if isinstance(loaded, dict):
                    self._weights.update({
                        key: max(
                            self.weight_floor,
                            min(
                                self.weight_ceiling,
                                float(loaded.get(key, value)),
                            ),
                        )
                        for key, value in DEFAULT_WEIGHTS.items()
                    })
            except (json.JSONDecodeError, ValueError, TypeError):
                self._weights = dict(DEFAULT_WEIGHTS)

    def score(
        self,
        pair: str,
        quote: dict[str, object],
        *,
        ignore_vetoes: bool = False,
    ) -> dict[str, object]:
        if self.worker_pool is not None:
            return self.worker_pool.submit_feature(
                self._score,
                pair,
                quote,
                ignore_vetoes,
            ).result(timeout=10)
        return self._score(pair, quote, ignore_vetoes)

    def _score(
        self,
        pair: str,
        quote: dict[str, object],
        ignore_vetoes: bool,
    ) -> dict[str, object]:
        if self.live_activity is not None:
            self.live_activity.emit(
                worker="feature",
                stage="score_started",
                task="adaptive_scoring",
                source="exchange+research",
                looking_for="momentum, sentiment, spread, session",
                status="running",
            )
        exchange = self._exchange_features(quote)
        external = self._external_features()
        weights = self._weights
        confidence = (
            weights["exchange_momentum"] * exchange["momentum"]
            + weights["external_sentiment"] * external["sentiment"]
            + weights["external_spread"] * external["spread"]
            + weights["session_confidence"] * external["session"]
        )
        confidence = max(-1.0, min(1.0, confidence))
        vetoes = list(external["vetoes"])
        if exchange["stale"]:
            vetoes.append("exchange_quote_stale")
        action = "hold"
        threshold = 0.15
        if not vetoes or ignore_vetoes:
            if confidence <= -threshold:
                action = "sell"
            elif confidence >= threshold:
                action = "buy"
        features = {
            "exchange": exchange,
            "external": external,
            "weights": dict(weights),
            "confidence": confidence,
            "decision_threshold": threshold,
            "action": action,
            "vetoes": vetoes,
            "vetoes_ignored": ignore_vetoes and bool(vetoes),
        }
        inputs = json.dumps(
            {"pair": pair, "quote": quote, "features": features},
            sort_keys=True,
        )
        inputs_hash = hashlib.sha256(inputs.encode("utf-8")).hexdigest()
        self._record_signal(pair, action, inputs_hash, features)
        if self.live_activity is not None:
            self.live_activity.emit(
                worker="feature",
                stage="score_complete",
                task="adaptive_scoring",
                source="exchange+research",
                looking_for="momentum, sentiment, spread, session",
                result=f"action={action}; confidence={confidence}",
                status="complete",
                payload={"vetoes": vetoes, "vetoes_ignored": features["vetoes_ignored"]},
            )
        if self.streams is not None:
            self.streams.emit(
                "application",
                source="adaptive",
                symbol=pair,
                status=action,
                source_hash=inputs_hash,
                confidence=confidence,
                payload={
                    "vetoes": vetoes,
                    "vetoes_ignored": features["vetoes_ignored"],
                    "exchange": exchange,
                    "external": external,
                },
            )
        return {
            "action": action,
            "confidence": confidence,
            "features": features,
            "inputs_hash": inputs_hash,
            "vetoes": vetoes,
            "vetoes_ignored": features["vetoes_ignored"],
        }

    def _exchange_features(
        self, quote: dict[str, object]
    ) -> dict[str, object]:
        try:
            price = Decimal(str(quote["price"]))
            high = Decimal(str(quote.get("high", quote["price"])))
            low = Decimal(str(quote.get("low", quote["price"])))
            timestamp = float(quote["timestamp"])
        except (KeyError, ValueError, InvalidOperation, TypeError):
            return {"momentum": 0.0, "stale": True}
        span = high - low
        if span <= 0:
            momentum = 0.0
        else:
            momentum = float((price - low) / span * Decimal("2") - Decimal("1"))
        stale = (
            datetime.now(timezone.utc).timestamp() - timestamp
            > 30
        )
        return {
            "price": str(price),
            "high": str(high),
            "low": str(low),
            "momentum": momentum,
            "stale": stale,
        }

    def _external_features(self) -> dict[str, object]:
        snapshot = self.research.snapshot(limit=100)
        sentiment = 0.0
        spread = 0.0
        session = 0.0
        vetoes: list[str] = []
        fresh_count = 0
        source_inputs: dict[str, ResearchSourceInputs] = {}
        for row in snapshot["rows"]:
            source_key = str(row["source_key"])
            source = source_inputs.setdefault(source_key, {
                "source_key": source_key,
                "category": str(row["category"]),
                "market_session": str(row["market_session"]),
                "latest_fetched_at": str(row["fetched_at"]),
                "fresh_samples": 0,
                "stale_samples": 0,
                "sentiment_input": 0.0,
                "spread_input": 0.0,
                "session_input": 0.0,
            })
            if not row["fresh"]:
                vetoes.append(f"stale_external:{row['source_key']}")
                source["stale_samples"] += 1
                continue
            fresh_count += 1
            source["fresh_samples"] += 1
            payload = json.loads(str(row["payload_json"]))
            category = str(row["category"])
            value = self._numeric_payload(payload)
            if category in {"cross_exchange", "crypto_funding"}:
                spread += value
                source["spread_input"] += value
            elif category in {"news", "social", "sentiment"}:
                sentiment += value
                source["sentiment_input"] += value
            elif category in {"equity_price", "equity_fundamental"}:
                sentiment += value * 0.5
                source["sentiment_input"] += value * 0.5
            session_value = 1.0 if row["market_session"] == "24_7" else 0.5
            session += session_value
            source["session_input"] += session_value
        if fresh_count == 0:
            vetoes.append("external_research_missing")
        return {
            "sentiment": max(-1.0, min(1.0, sentiment / max(1, fresh_count))),
            "spread": max(-1.0, min(1.0, spread / max(1, fresh_count))),
            "session": max(0.0, min(1.0, session / max(1, fresh_count))),
            "fresh_sources": fresh_count,
            "vetoes": vetoes,
            "source_inputs": list(source_inputs.values()),
        }

    def _numeric_payload(self, payload: object) -> float:
        keys = {
            "score",
            "sentiment",
            "change_percent",
            "fundamental_score",
            "spread_bps",
            "funding_rate",
            "confidence",
        }
        found: list[float] = []
        stack = [payload]
        while stack:
            value = stack.pop()
            if isinstance(value, dict):
                for key, item in value.items():
                    if key.lower() in keys:
                        try:
                            found.append(float(item))
                        except (TypeError, ValueError):
                            pass
                    stack.append(item)
            elif isinstance(value, list):
                stack.extend(value)
        if not found:
            return 0.0
        mean = sum(found) / len(found)
        if abs(mean) > 1:
            mean = max(-1.0, min(1.0, mean / 100))
        return mean

    def _record_signal(
        self,
        pair: str,
        action: str,
        inputs_hash: str,
        features: dict[str, object],
    ) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO signals"
                "(exchange, pair, strategy, side, inputs_hash,"
                " evaluation_timestamp, payload_json)"
                " VALUES ('cryptocom', ?, 'adaptive', ?, ?, ?, ?)",
                (
                    pair,
                    action,
                    inputs_hash,
                    datetime.now(timezone.utc).isoformat(),
                    json.dumps(features, sort_keys=True),
                ),
            )
            connection.execute(
                "INSERT INTO decision_explainability"
                "(pair, action, inputs_hash, exchange_json, external_json,"
                " vetoes_json, confidence, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    pair,
                    action,
                    inputs_hash,
                    json.dumps(features["exchange"], sort_keys=True),
                    json.dumps(features["external"], sort_keys=True),
                    json.dumps(features["vetoes"], sort_keys=True),
                    float(features["confidence"]),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

    def run_walk_forward(self) -> dict[str, object]:
        with self.database.connection() as connection:
            rows = [
                dict(row)
                for row in connection.execute(
                    "SELECT f.fill_price, f.fill_qty, f.execution_timestamp,"
                    " o.side FROM fills f JOIN orders o"
                    " ON o.id = f.order_id"
                    " ORDER BY f.id DESC LIMIT 100"
                ).fetchall()
            ]
        if not rows:
            return {
                "status": "no_fills",
                "weights": dict(self._weights),
                "rollback": False,
            }
        pnl = Decimal("0")
        peak = Decimal("0")
        drawdown = Decimal("0")
        for row in rows:
            notional = Decimal(str(row["fill_price"])) * Decimal(
                str(row["fill_qty"])
            )
            pnl += notional if row["side"] == "sell" else -notional
            peak = max(peak, pnl)
            drawdown = max(drawdown, peak - pnl)
        rollback = drawdown > Decimal(
            str(self.drawdown_rollback_cap)
        ) * max(Decimal("1"), peak)
        before = dict(self._weights)
        after = dict(before)
        if rollback:
            after = dict(DEFAULT_WEIGHTS)
        else:
            direction = 1.0 if pnl >= 0 else -1.0
            for key in after:
                after[key] =                 max(
                    self.weight_floor,
                    min(
                        self.weight_ceiling,
                        after[key] + direction * self.max_weight_delta / 100,
                    ),
                )
            total = sum(after.values())
            after = {
                key: value / total
                for key, value in after.items()
            }
        self._weights = after
        if self.streams is not None:
            self.streams.emit(
                "application",
                source="walk_forward",
                status="rollback" if rollback else "weights_updated",
                payload={
                    "before": before,
                    "after": after,
                    "rollback": rollback,
                    "drawdown": str(drawdown),
                },
            )
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO adaptive_weights"
                "(strategy, weights_json, previous_weights_json,"
                " drawdown, rollback, created_at)"
                " VALUES ('adaptive', ?, ?, ?, ?, ?)",
                (
                    json.dumps(after, sort_keys=True),
                    json.dumps(before, sort_keys=True),
                    str(drawdown),
                    1 if rollback else 0,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
        return {
            "status": "ok",
            "before": before,
            "after": after,
            "drawdown": str(drawdown),
            "rollback": rollback,
        }

    def status(self) -> dict[str, object]:
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT weights_json, previous_weights_json, drawdown,"
                " rollback, created_at FROM adaptive_weights"
                " ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return {
            "weights": dict(self._weights),
            "last_walk_forward": dict(row) if row else None,
            "max_weight_delta": self.max_weight_delta,
            "drawdown_rollback_cap": self.drawdown_rollback_cap,
            "weight_floor": self.weight_floor,
            "weight_ceiling": self.weight_ceiling,
        }
