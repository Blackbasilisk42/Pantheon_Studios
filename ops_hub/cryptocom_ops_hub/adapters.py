from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from threading import Lock
from typing import Protocol
import hashlib
import hmac
import json
import math
import time

import requests

from .live_activity import LiveActivityBuffer


class AdapterError(RuntimeError):
    pass


ASSET_CAPABILITIES = {
    "spot_crypto": {
        "public_market_data": True,
        "withdrawal_supported": False,
        "withdrawal_routes": [],
        "withdrawal_supported": False,
        "withdrawal_routes": [],
        "live_execution": False,
        "derivatives": False,
        "us_equities": False,
        "tokenized_stocks": False,
    },
    "derivatives": {
        "public_market_data": True,
        "live_execution": False,
        "derivatives": True,
        "us_equities": False,
        "tokenized_stocks": False,
    },
    "us_equity": {
        "public_market_data": False,
        "live_execution": False,
        "derivatives": False,
        "us_equities": True,
        "tokenized_stocks": False,
    },
    "tokenized_stock": {
        "public_market_data": False,
        "live_execution": False,
        "derivatives": False,
        "us_equities": False,
        "tokenized_stocks": True,
    },
}


class BrokerAdapter(Protocol):
    def capabilities(self) -> dict[str, object]: ...

    def get_quote(self, pair: str) -> dict[str, object]: ...

    def get_orderbook(self, pair: str) -> dict[str, object]: ...

    def submit_order(self, order: dict[str, object]) -> dict[str, object]: ...

    def cancel_order(self, exchange_order_id: str) -> dict[str, object]: ...

    def query_order(self, exchange_order_id: str) -> dict[str, object]: ...

    def order_trades(self, exchange_order_id: str) -> list[dict[str, object]]: ...

    def cancel_all_orders(self) -> dict[str, object]: ...

    def open_orders(self) -> list[dict[str, object]]: ...

    def balances(self) -> dict[str, dict[str, str]]: ...

    def positions(self) -> list[dict[str, object]]: ...

    def clock_timestamp(self) -> float: ...

    def get_deposit_address(
        self, currency: str, network: str
    ) -> dict[str, object]: ...

    def get_currency_networks(
        self, currency: str
    ) -> list[dict[str, object]]: ...

    def get_deposit_history(
        self, currency: str | None = None, limit: int = 100
    ) -> list[dict[str, object]]: ...

    def get_fiat_deposit_info(self) -> dict[str, object]: ...

    def get_fiat_deposit_history(
        self, limit: int = 100
    ) -> list[dict[str, object]]: ...


class PaperAdapter:
    def __init__(
        self,
        slippage_bps: str = "5",
        fee_bps: str = "10",
        latency_seconds: float = 0,
        quote_provider: BrokerAdapter | None = None,
    ) -> None:
        self.slippage_bps = Decimal(slippage_bps)
        self.fee_bps = Decimal(fee_bps)
        self.latency_seconds = latency_seconds
        self.quote_provider = quote_provider
        self._quotes: dict[str, Decimal] = {}
        self._orders: dict[str, dict[str, object]] = {}
        self._balances = {
            "USD": {"available": "10000", "held": "0"},
            "BTC": {"available": "0", "held": "0"},
        }

    def capabilities(self) -> dict[str, object]:
        return {
            "adapter": "paper",
            "spot_crypto": True,
            "derivatives": False,
            "us_equities": False,
            "tokenized_stocks": False,
            "live_execution": False,
        }

    def set_quote(self, pair: str, price: str) -> None:
        self._quotes[pair] = Decimal(price)

    def get_quote(self, pair: str) -> dict[str, object]:
        try:
            price = self._quotes[pair]
        except KeyError as error:
            if self.quote_provider is None:
                raise AdapterError(
                    f"no paper quote for {pair}"
                ) from error
            return self.quote_provider.get_quote(pair)
        return {
            "pair": pair,
            "price": str(price),
            "timestamp": time.time(),
        }

    def submit_order(self, order: dict[str, object]) -> dict[str, object]:
        if order.get("asset_class", "spot_crypto") != "spot_crypto":
            raise AdapterError(
                "paper adapter supports spot crypto only"
            )
        if self.latency_seconds:
            time.sleep(self.latency_seconds)
        pair = str(order["pair"])
        reference = self._quotes.get(pair)
        if reference is None:
            if self.quote_provider is None:
                raise AdapterError(f"no paper quote for {pair}")
            reference = Decimal(
                str(self.quote_provider.get_quote(pair)["price"])
            )
        side = str(order["side"]).lower()
        direction = Decimal("1") if side == "buy" else Decimal("-1")
        slippage = self.slippage_bps / Decimal("10000")
        fill_price = reference * (Decimal("1") + direction * slippage)
        fill_price = fill_price.quantize(
            Decimal("0.00000001"), rounding=ROUND_HALF_UP
        )
        qty = Decimal(str(order["qty"]))
        fee = qty * fill_price * self.fee_bps / Decimal("10000")
        exchange_order_id = f"paper-{order['client_order_id']}"
        result = {
            "client_order_id": order["client_order_id"],
            "exchange_order_id": exchange_order_id,
            "status": "filled",
            "fill_price": str(fill_price),
            "fill_qty": str(qty),
            "fee": str(fee),
            "fee_asset": "USD",
            "reference_price": str(reference),
            "slippage_bps": str(self.slippage_bps),
            "execution_timestamp": time.time(),
        }
        self._orders[exchange_order_id] = result
        self._apply_fill(pair, side, qty, fill_price, fee)
        return result

    def get_orderbook(self, pair: str) -> dict[str, object]:
        quote = self.get_quote(pair)
        price = Decimal(str(quote["price"]))
        return {
            "pair": pair,
            "bid": str(price),
            "ask": str(price),
            "timestamp": quote["timestamp"],
        }

    def _apply_fill(
        self,
        pair: str,
        side: str,
        qty: Decimal,
        fill_price: Decimal,
        fee: Decimal,
    ) -> None:
        base, quote = pair.split("_", 1)
        notional = qty * fill_price
        if side == "buy":
            self._balances["USD"]["available"] = str(
                Decimal(self._balances["USD"]["available"]) - notional - fee
            )
            self._balances.setdefault(
                base, {"available": "0", "held": "0"}
            )
            self._balances[base]["available"] = str(
                Decimal(self._balances[base]["available"]) + qty
            )
        else:
            self._balances.setdefault(
                base, {"available": "0", "held": "0"}
            )
            self._balances[base]["available"] = str(
                Decimal(self._balances[base]["available"]) - qty
            )
            self._balances["USD"]["available"] = str(
                Decimal(self._balances["USD"]["available"])
                + notional
                - fee
            )

    def cancel_order(self, exchange_order_id: str) -> dict[str, object]:
        order = self._orders.get(exchange_order_id)
        if order is None:
            raise AdapterError("paper order not found")
        order["status"] = "cancelled"
        return dict(order)

    def cancel_all_orders(self) -> dict[str, object]:
        cancelled = 0
        for order in self._orders.values():
            if order["status"] in {"open", "partially_filled"}:
                order["status"] = "cancelled"
                cancelled += 1
        return {"status": "ok", "cancelled": cancelled}

    def query_order(self, exchange_order_id: str) -> dict[str, object]:
        try:
            return dict(self._orders[exchange_order_id])
        except KeyError as error:
            raise AdapterError("paper order not found") from error

    def order_trades(
        self, exchange_order_id: str
    ) -> list[dict[str, object]]:
        order = self.query_order(exchange_order_id)
        if order.get("status") != "filled":
            return []
        return [{
            "trade_id": f"trade-{exchange_order_id}",
            "order_id": exchange_order_id,
            "price": order["fill_price"],
            "quantity": order["fill_qty"],
            "fee": order["fee"],
            "fee_currency": order["fee_asset"],
            "create_time": order["execution_timestamp"],
        }]

    def open_orders(self) -> list[dict[str, object]]:
        return [
            dict(order)
            for order in self._orders.values()
            if order["status"] in {"open", "partially_filled"}
        ]

    def balances(self) -> dict[str, dict[str, str]]:
        return {
            asset: dict(values)
            for asset, values in self._balances.items()
        }

    def positions(self) -> list[dict[str, object]]:
        positions = []
        for asset, values in self._balances.items():
            if asset == "USD":
                continue
            qty = Decimal(values["available"]) + Decimal(values["held"])
            if qty:
                positions.append({"asset": asset, "qty": str(qty)})
        return positions

    def clock_timestamp(self) -> float:
        return time.time()

    def get_deposit_address(
        self, currency: str, network: str
    ) -> dict[str, object]:
        raise AdapterError(
            "paper adapter has no deposit address"
        )

    def get_currency_networks(
        self, currency: str
    ) -> list[dict[str, object]]:
        raise AdapterError(
            "paper adapter has no deposit networks"
        )

    def get_deposit_history(
        self, currency: str | None = None, limit: int = 100
    ) -> list[dict[str, object]]:
        return []

    def get_fiat_deposit_info(self) -> dict[str, object]:
        return {
            "available": False,
            "reason": "paper adapter has no fiat deposit endpoint",
        }

    def get_fiat_deposit_history(
        self, limit: int = 100
    ) -> list[dict[str, object]]:
        return []


class CryptoComAdapter:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        api_secret: str,
        endpoint_verified: bool,
        execution_mode: str = "observe",
        timeout_seconds: float = 6,
        live_activity: LiveActivityBuffer | None = None,
    ) -> None:
        if execution_mode not in {"observe", "live_armed"}:
            raise AdapterError("invalid Crypto.com execution mode")
        if execution_mode == "live_armed" and (
            not api_key or not api_secret
        ):
            raise AdapterError("Crypto.com credentials are required")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.api_secret = api_secret
        self.timeout_seconds = timeout_seconds
        self._session = requests.Session()
        self._request_lock = Lock()
        self._last_request_at = 0.0
        self._last_trade_request_at = 0.0
        self._rate_limit_interval = 0.1
        self.execution_mode = execution_mode
        self.live_activity = live_activity

    def capabilities(self) -> dict[str, object]:
        return {
            "adapter": "cryptocom",
            "spot_crypto": True,
            "derivatives": False,
            "us_equities": False,
            "tokenized_stocks": False,
            "live_execution": True,
            "execution_mode": self.execution_mode,
            "public_market_data": True,
            "withdrawal_supported": False,
            "withdrawal_routes": [],
        }

    def set_execution_mode(self, mode: str) -> None:
        if mode not in {"observe", "live_armed"}:
            raise AdapterError("invalid Crypto.com execution mode")
        if mode == "live_armed" and (
            not self.api_key or not self.api_secret
        ):
            raise AdapterError(
                "live_armed requires API key and secret"
            )
        self.execution_mode = mode

    def _assert_mutation_allowed(self) -> None:
        if self.execution_mode != "live_armed":
            raise AdapterError(
                "OBSERVE mode blocks order mutation"
            )

    def _request(
        self,
        api_method: str,
        params: dict[str, object] | None = None,
        private: bool = True,
        max_attempts: int = 3,
    ) -> dict[str, object]:
        safe_read = api_method.startswith("public/") or (
            api_method.startswith("private/")
            and api_method not in {
                "private/create-order",
                "private/cancel-order",
                "private/cancel-all-orders",
            }
        )
        attempts = max_attempts if safe_read else 1
        last_error: AdapterError | None = None
        for attempt in range(attempts):
            request_id = int(time.time() * 1000)
            nonce = int(time.time() * 1000)
            request_params = params or {}
            body: dict[str, object] = {
                "id": request_id,
                "method": api_method,
                "params": request_params,
                "nonce": nonce,
            }
            headers = {"Content-Type": "application/json"}
            if private:
                param_parts = []
                for key in sorted(request_params):
                    value = request_params[key]
                    if not isinstance(value, (str, int)) or isinstance(
                        value, bool
                    ):
                        raise AdapterError(
                            "unsupported private API parameter type"
                        )
                    param_parts.append(f"{key}{value}")
                signature_payload = (
                    f"{api_method}{request_id}{self.api_key}"
                    f"{''.join(param_parts)}{nonce}"
                )
                signature = hmac.new(
                    self.api_secret.encode("utf-8"),
                    signature_payload.encode("utf-8"),
                    hashlib.sha256,
                ).hexdigest()
                body["api_key"] = self.api_key
                body["sig"] = signature
            with self._request_lock:
                now = time.monotonic()
                wait = self._rate_limit_interval - (now - self._last_request_at)
                if api_method == "private/get-trades":
                    wait = max(wait, 1.05 - (now - self._last_trade_request_at))
                if wait > 0:
                    time.sleep(wait)
                self._last_request_at = time.monotonic()
                if api_method == "private/get-trades":
                    self._last_trade_request_at = self._last_request_at
            started = time.monotonic()
            try:
                if api_method in {"public/get-tickers", "public/get-book"}:
                    api_root = self.base_url
                    if not api_root.endswith("/exchange/v1"):
                        api_root += "/exchange/v1"
                    response = self._session.request(
                        "GET",
                        f"{api_root}/{api_method}",
                        params=request_params,
                        timeout=self.timeout_seconds,
                    )
                elif private:
                    api_root = self.base_url
                    if not api_root.endswith("/exchange/v1"):
                        api_root += "/exchange/v1"
                    response = self._session.request(
                        "POST",
                        f"{api_root}/{api_method}",
                        json=body,
                        headers=headers,
                        timeout=self.timeout_seconds,
                        allow_redirects=False,
                    )
                    if 300 <= response.status_code < 400:
                        raise AdapterError(
                            "Crypto.com private API returned a redirect"
                        )
                else:
                    response = self._session.request(
                        "POST",
                        f"{self.base_url}/exchange/v1",
                        json=body,
                        headers=headers,
                        timeout=self.timeout_seconds,
                    )
                response.raise_for_status()
                parsed = response.json()
            except (requests.RequestException, ValueError) as error:
                if (
                    isinstance(error, requests.HTTPError)
                    and error.response is not None
                ):
                    last_error = AdapterError(
                        f"Crypto.com HTTP error: {error.response.status_code}"
                    )
                else:
                    last_error = AdapterError(
                        "Crypto.com transport failure"
                    )
                if self.live_activity is not None:
                    self.live_activity.emit(
                        worker="exchange",
                        stage="retry" if attempt + 1 < attempts else "request_failed",
                        task=api_method,
                        source=api_method,
                        result=(
                            f"{type(error).__name__}; attempt {attempt + 1}/{attempts}; "
                            f"{time.monotonic() - started:.2f}s"
                        ),
                        status="retrying" if attempt + 1 < attempts else "failed",
                        severity="warning" if attempt + 1 < attempts else "error",
                    )
                if attempt + 1 < attempts:
                    time.sleep(0.05 * (attempt + 1))
                    continue
                raise last_error from error
            if not isinstance(parsed, dict):
                raise AdapterError(
                    "Crypto.com returned a non-object response"
                )
            code = parsed.get("code")
            if code != 0:
                if self.live_activity is not None:
                    self.live_activity.emit(
                        worker="exchange", stage="api_rejected", task=api_method,
                        source=api_method, result=f"exchange error code: {code}",
                        status="failed", severity="warning",
                    )
                if str(code) in {"401", "40101", "40102"}:
                    raise AdapterError(
                        f"Crypto.com authentication error: {code}"
                    )
                raise AdapterError(
                    f"Crypto.com API error: {code}"
                )
            if self.live_activity is not None:
                self.live_activity.emit(
                    worker="exchange", stage="request_complete", task=api_method,
                    source=api_method,
                    result=f"success in {time.monotonic() - started:.2f}s",
                    status="complete",
                )
            return parsed
        if last_error is not None:
            raise last_error
        raise AdapterError("Crypto.com request failed")

    def get_quote(self, pair: str) -> dict[str, object]:
        response = self._request(
            "public/get-tickers",
            {"instrument_name": pair},
            private=False,
        )
        result = response.get("result")
        if not isinstance(result, dict):
            raise AdapterError("Crypto.com omitted ticker result")
        data = result.get("data")
        if not isinstance(data, list) or not data:
            raise AdapterError("Crypto.com omitted ticker data")
        ticker = data[0]
        if not isinstance(ticker, dict):
            raise AdapterError("Crypto.com returned invalid ticker")
        if ticker.get("i") != pair:
            raise AdapterError("Crypto.com returned a different ticker")
        price = ticker.get("a")
        try:
            if price is None:
                ask = ticker.get("k")
                bid = ticker.get("b")
                if ask is None or bid is None:
                    raise AdapterError("Crypto.com omitted ticker price")
                price = (Decimal(str(ask)) + Decimal(str(bid))) / Decimal("2")
            price = Decimal(str(price))
        except (InvalidOperation, ValueError) as error:
            raise AdapterError("Crypto.com returned invalid ticker price") from error
        if not price.is_finite() or price <= 0:
            raise AdapterError("Crypto.com returned invalid ticker price")
        timestamp = ticker.get("t")
        try:
            timestamp_seconds = float(timestamp) / 1000
        except (TypeError, ValueError) as error:
            raise AdapterError("Crypto.com omitted ticker timestamp") from error
        if not math.isfinite(timestamp_seconds) or timestamp_seconds <= 0:
            raise AdapterError("Crypto.com returned invalid ticker timestamp")
        return {
            "pair": pair,
            "price": str(price),
            "high": str(ticker.get("h", price)),
            "low": str(ticker.get("l", price)),
            "timestamp": timestamp_seconds,
        }

    def get_orderbook(self, pair: str) -> dict[str, object]:
        response = self._request(
            "public/get-book",
            {"instrument_name": pair, "depth": 10},
            private=False,
        )
        data = self._result_data(response)
        if isinstance(data, list) and len(data) == 1:
            data = data[0]
        if not isinstance(data, dict):
            raise AdapterError("Crypto.com omitted orderbook data")
        bids = data.get("bids")
        asks = data.get("asks")
        if not isinstance(bids, list) or not isinstance(asks, list):
            raise AdapterError("Crypto.com omitted orderbook levels")
        if not bids or not asks:
            raise AdapterError("Crypto.com orderbook is empty")
        bid = bids[0]
        ask = asks[0]
        if not isinstance(bid, list) or not isinstance(ask, list):
            raise AdapterError("Crypto.com returned invalid levels")
        timestamp = data.get("t")
        try:
            timestamp_seconds = float(timestamp) / 1000
        except (TypeError, ValueError) as error:
            raise AdapterError("Crypto.com omitted orderbook timestamp") from error
        if not math.isfinite(timestamp_seconds) or timestamp_seconds <= 0:
            raise AdapterError("Crypto.com returned invalid orderbook timestamp")
        return {
            "pair": pair,
            "bid": str(bid[0]),
            "ask": str(ask[0]),
            "timestamp": timestamp_seconds,
        }

    def submit_order(self, order: dict[str, object]) -> dict[str, object]:
        self._assert_mutation_allowed()
        if order.get("asset_class", "spot_crypto") != "spot_crypto":
            raise AdapterError(
                "Crypto.com adapter supports spot crypto only"
            )
        params: dict[str, object] = {
            "instrument_name": order["pair"],
            "side": str(order["side"]).upper(),
            "type": str(order["order_type"]).upper(),
            "quantity": str(order["qty"]),
            "client_oid": order["client_order_id"],
        }
        if order.get("limit_price") is not None:
            params["price"] = str(order["limit_price"])
        response = self._request("private/create-order", params)
        data = response.get("result")
        if not isinstance(data, dict):
            raise AdapterError("Crypto.com omitted order data")
        exchange_order_id = data.get("order_id")
        if exchange_order_id is None or not str(exchange_order_id):
            raise AdapterError("Crypto.com omitted order ID")
        if data.get("client_oid") != order["client_order_id"]:
            raise AdapterError("Crypto.com returned a different client order ID")
        return {
            "client_order_id": order["client_order_id"],
            "exchange_order_id": str(exchange_order_id),
            "status": "pending",
        }

    def cancel_order(self, exchange_order_id: str) -> dict[str, object]:
        self._assert_mutation_allowed()
        response = self._request(
            "private/cancel-order",
            {"order_id": exchange_order_id},
        )
        data = response.get("result")
        if not isinstance(data, dict) or str(data.get("order_id", "")) != exchange_order_id:
            raise AdapterError("Crypto.com returned invalid cancel acknowledgement")
        return {
            "exchange_order_id": exchange_order_id,
            "status": "pending",
        }

    def query_order(self, exchange_order_id: str) -> dict[str, object]:
        return self._query_order({"order_id": exchange_order_id})

    def query_order_by_client(self, client_order_id: str) -> dict[str, object]:
        return self._query_order({"client_oid": client_order_id})

    def _query_order(self, params: dict[str, str]) -> dict[str, object]:
        response = self._request("private/get-order-detail", params)
        data = response.get("result")
        if not isinstance(data, dict):
            raise AdapterError("Crypto.com omitted order data")
        exchange_order_id = data.get("order_id")
        if exchange_order_id is None or not str(exchange_order_id):
            raise AdapterError("Crypto.com omitted order ID")
        if "order_id" in params and str(exchange_order_id) != params["order_id"]:
            raise AdapterError("Crypto.com returned a different order")
        if "client_oid" in params and data.get("client_oid") != params["client_oid"]:
            raise AdapterError("Crypto.com returned a different client order ID")
        status = data.get("status")
        if status not in {
            "PENDING", "NEW", "ACTIVE", "FILLED", "CANCELED", "REJECTED",
            "EXPIRED",
        }:
            raise AdapterError("Crypto.com returned invalid order status")
        try:
            filled_qty = Decimal(str(data["cumulative_quantity"]))
        except (KeyError, InvalidOperation, ValueError) as error:
            raise AdapterError("Crypto.com omitted executed quantity") from error
        if not filled_qty.is_finite() or filled_qty < 0:
            raise AdapterError("Crypto.com returned invalid executed quantity")
        normalized = dict(data)
        normalized["exchange_order_id"] = str(exchange_order_id)
        normalized["status"] = (
            "partially_filled" if filled_qty > 0 else "open"
        ) if status in {"PENDING", "NEW", "ACTIVE"} else (
            "cancelled" if status == "CANCELED" else status.lower()
        )
        normalized["filled_qty"] = str(filled_qty)
        return normalized

    def order_trades(
        self, exchange_order_id: str
    ) -> list[dict[str, object]]:
        order = self.query_order(exchange_order_id)
        instrument = order.get("instrument_name")
        if not isinstance(instrument, str) or not instrument:
            raise AdapterError("Crypto.com omitted order instrument")
        try:
            start = int(str(order["create_time_ns"]))
        except KeyError:
            try:
                start = int(str(order["create_time"])) * 1_000_000
            except (KeyError, ValueError) as error:
                raise AdapterError("Crypto.com omitted order creation time") from error
        except ValueError as error:
            raise AdapterError("Crypto.com returned invalid order creation time") from error
        if start <= 0:
            raise AdapterError("Crypto.com returned invalid order creation time")

        params: dict[str, object] = {
            "instrument_name": instrument,
            "start_time": start,
            "limit": 100,
        }
        seen: dict[str, dict[str, object]] = {}
        trades: list[dict[str, object]] = []
        previous_end: int | None = None
        while True:
            data = self._result_data(self._request("private/get-trades", params))
            if not isinstance(data, list):
                raise AdapterError("Crypto.com omitted order trades")
            if len(data) > 100:
                raise AdapterError("Crypto.com returned too many trades")
            timestamps: list[int] = []
            new_count = 0
            for trade in data:
                if not isinstance(trade, dict):
                    raise AdapterError("Crypto.com returned invalid trade")
                trade_id = trade.get("trade_id")
                order_id = trade.get("order_id")
                try:
                    timestamp = int(str(trade["create_time_ns"]))
                except (KeyError, ValueError) as error:
                    raise AdapterError("Crypto.com omitted trade timestamp") from error
                if (
                    trade_id is None or not str(trade_id)
                    or order_id is None or not str(order_id)
                    or trade.get("instrument_name") != instrument
                    or timestamp < start
                    or (previous_end is not None and timestamp >= previous_end)
                ):
                    raise AdapterError("Crypto.com returned invalid trade identity")
                timestamps.append(timestamp)
                if str(trade_id) in seen:
                    if seen[str(trade_id)] != trade:
                        raise AdapterError("Crypto.com returned conflicting trade data")
                    continue
                seen[str(trade_id)] = trade
                new_count += 1
                if str(order_id) != exchange_order_id:
                    continue
                try:
                    price = Decimal(str(trade["traded_price"]))
                    quantity = Decimal(str(trade["traded_quantity"]))
                    fees = Decimal(str(trade["fees"]))
                    create_time = int(str(trade["create_time"]))
                    fee_asset = trade["fee_instrument_name"]
                except (KeyError, ValueError, InvalidOperation) as error:
                    raise AdapterError("Crypto.com omitted trade fields") from error
                if (
                    not price.is_finite() or price <= 0
                    or not quantity.is_finite() or quantity <= 0
                    or not fees.is_finite()
                    or create_time <= 0
                    or not isinstance(fee_asset, str) or not fee_asset
                ):
                    raise AdapterError("Crypto.com returned invalid trade fields")
                normalized = dict(trade)
                normalized.update({
                    "price": str(price),
                    "quantity": str(quantity),
                    "fee": str(-fees),
                    "fee_currency": fee_asset,
                    "create_time": create_time,
                })
                trades.append(normalized)
            if len(data) < 100:
                return trades
            next_end = min(timestamps) + 1
            if not new_count or (
                previous_end is not None and next_end >= previous_end
            ):
                raise AdapterError("Crypto.com trade pagination did not advance")
            params["end_time"] = next_end
            previous_end = next_end

    def cancel_all_orders(self) -> dict[str, object]:
        self._assert_mutation_allowed()
        self._request("private/cancel-all-orders", {})
        return {"status": "pending"}

    def open_orders(self) -> list[dict[str, object]]:
        if self.execution_mode == "observe" and (
            not self.api_key or not self.api_secret
        ):
            return []
        response = self._request("private/get-open-orders", {})
        data = self._result_data(response)
        if not isinstance(data, list):
            raise AdapterError("Crypto.com omitted open orders")
        orders = []
        seen_ids: set[str] = set()
        for order in data:
            if not isinstance(order, dict):
                raise AdapterError("Crypto.com returned invalid open order")
            order_id = order.get("order_id")
            if order_id is None or not str(order_id) or str(order_id) in seen_ids:
                raise AdapterError("Crypto.com returned invalid open order ID")
            seen_ids.add(str(order_id))
            normalized = dict(order)
            normalized["exchange_order_id"] = str(order_id)
            normalized["status"] = str(
                order.get("status", "open")
            ).lower()
            orders.append(normalized)
        return orders

    def balances(self) -> dict[str, dict[str, str]]:
        if self.execution_mode == "observe" and (
            not self.api_key or not self.api_secret
        ):
            return {}
        response = self._request("private/user-balance", {})
        data = self._result_data(response)
        if not isinstance(data, list):
            raise AdapterError("Crypto.com omitted balances")
        balances: dict[str, dict[str, str]] = {}
        for account in data:
            if not isinstance(account, dict) or not isinstance(
                account.get("position_balances"), list
            ):
                raise AdapterError("Crypto.com returned invalid balance data")
            for values in account["position_balances"]:
                if not isinstance(values, dict):
                    raise AdapterError("Crypto.com returned invalid balance")
                asset = values.get("instrument_name")
                if not isinstance(asset, str) or not asset or asset in balances:
                    raise AdapterError("Crypto.com returned invalid balance asset")
                try:
                    quantity = Decimal(str(values["quantity"]))
                    held = Decimal(str(values["reserved_qty"]))
                except (KeyError, InvalidOperation, ValueError) as error:
                    raise AdapterError(
                        "Crypto.com omitted balance quantities"
                    ) from error
                if (
                    not quantity.is_finite()
                    or not held.is_finite()
                    or held < 0
                    or quantity < held
                ):
                    raise AdapterError("Crypto.com returned invalid balance quantities")
                balances[asset] = {
                    "available": str(quantity - held),
                    "held": str(held),
                }
        return balances

    def positions(self) -> list[dict[str, object]]:
        if self.execution_mode == "observe" and (
            not self.api_key or not self.api_secret
        ):
            return []
        response = self._request("private/get-positions", {})
        data = self._result_data(response)
        if not isinstance(data, list):
            raise AdapterError("Crypto.com omitted positions")
        positions = []
        for position in data:
            if not isinstance(position, dict):
                raise AdapterError("Crypto.com returned invalid position")
            instrument = position.get("instrument_name")
            quantity = position.get("quantity")
            if not isinstance(instrument, str) or not instrument or quantity is None:
                raise AdapterError("Crypto.com omitted position fields")
            try:
                position_qty = Decimal(str(quantity))
            except InvalidOperation as error:
                raise AdapterError("Crypto.com returned invalid position quantity") from error
            if not position_qty.is_finite():
                raise AdapterError("Crypto.com returned invalid position quantity")
            base = instrument.split("_", 1)[0]
            positions.append(
                {
                    "asset": base,
                    "pair": instrument,
                    "qty": str(position_qty),
                }
            )
        return positions

    def clock_timestamp(self) -> float:
        raise AdapterError(
            "Crypto.com server clock cannot be verified: "
            "no documented server-time endpoint"
        )

    def permission_status(self) -> dict[str, object]:
        if not self.api_key or not self.api_secret:
            return {
                "read_only_key": None,
                "read_access": False,
                "trade_permission": None,
                "permission_error": "credentials not loaded",
            }
        try:
            self.balances()
            return {
                "read_only_key": None,
                "read_access": True,
                "trade_permission": None,
                "permission_error":
                    "trade permission cannot be verified automatically",
            }
        except AdapterError as error:
            return {
                "read_only_key": None,
                "read_access": False,
                "trade_permission": None,
                "permission_error": str(error),
            }

    def get_deposit_address(
        self, currency: str, network: str
    ) -> dict[str, object]:
        response = self._request(
            "private/get-deposit-address",
            {"currency": currency, "network": network},
        )
        data = self._result_data(response)
        if not isinstance(data, dict):
            raise AdapterError(
                "Crypto.com omitted deposit address"
            )
        address = data.get("address") or data.get("deposit_address")
        if address is None:
            raise AdapterError(
                "Crypto.com omitted deposit address"
            )
        return {
            "currency": currency,
            "network": network,
            "address": str(address),
            "memo": str(
                data.get("memo")
                or data.get("tag")
                or ""
            ),
            "available": True,
        }

    def get_currency_networks(
        self, currency: str
    ) -> list[dict[str, object]]:
        response = self._request(
            "private/get-currency-networks",
            {"currency": currency},
        )
        data = self._result_data(response)
        if not isinstance(data, list):
            raise AdapterError(
                "Crypto.com omitted currency networks"
            )
        networks = []
        for item in data:
            if not isinstance(item, dict):
                continue
            network = item.get("network") or item.get("name")
            if network is None:
                continue
            networks.append({
                "network": str(network),
                "confirmations": item.get("confirmations"),
                "deposit_enabled": bool(
                    item.get("deposit_enabled", True)
                ),
            })
        return networks

    def get_deposit_history(
        self, currency: str | None = None, limit: int = 100
    ) -> list[dict[str, object]]:
        params: dict[str, object] = {"limit": max(1, min(limit, 500))}
        if currency:
            params["currency"] = currency
        response = self._request(
            "private/get-deposit-history",
            params,
        )
        data = self._result_data(response)
        if not isinstance(data, list):
            raise AdapterError(
                "Crypto.com omitted deposit history"
            )
        history = []
        for item in data:
            if not isinstance(item, dict):
                continue
            timestamp = (
                item.get("timestamp")
                or item.get("create_time")
                or item.get("created_at")
            )
            txid = (
                item.get("txid")
                or item.get("transaction_id")
                or item.get("tx_hash")
            )
            normalized = {
                "asset": str(
                    item.get("currency")
                    or item.get("asset")
                    or currency
                    or ""
                ),
                "network": str(
                    item.get("network")
                    or item.get("chain")
                    or ""
                ),
                "amount": str(item.get("amount", "0")),
                "status": str(item.get("status", "unknown")).lower(),
                "timestamp": str(timestamp or ""),
                "txid": str(txid or ""),
            }
            normalized["source_hash"] = hashlib.sha256(
                json.dumps(
                    normalized,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            history.append(normalized)
        return history

    def get_fiat_deposit_info(self) -> dict[str, object]:
        try:
            response = self._request(
                "private/fiat/fiat-deposit-info",
                {},
            )
            data = self._result_data(response)
            return {
                "available": True,
                "data": data,
                "reason": "",
            }
        except AdapterError as error:
            return {
                "available": False,
                "data": {},
                "reason": f"fiat deposit unavailable: {error}",
            }

    def get_fiat_deposit_history(
        self, limit: int = 100
    ) -> list[dict[str, object]]:
        try:
            response = self._request(
                "private/fiat/fiat-deposit-history",
                {"limit": max(1, min(limit, 500))},
            )
            data = self._result_data(response)
            if not isinstance(data, list):
                return []
            return [item for item in data if isinstance(item, dict)]
        except AdapterError:
            return []

    def _result_data(self, response: dict[str, object]) -> object:
        result = response.get("result")
        if not isinstance(result, dict):
            raise AdapterError("Crypto.com omitted result")
        return result.get("data")
