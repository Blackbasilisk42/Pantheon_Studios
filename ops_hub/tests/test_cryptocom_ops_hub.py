from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from threading import Thread
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
import hashlib
import hmac
import json
import os
import runpy
import socket
import tempfile
import time

from cryptocom_ops_hub.adapters import AdapterError, CryptoComAdapter
from cryptocom_ops_hub.autobalancer import Autobalancer
from cryptocom_ops_hub.adaptive import AdaptiveEngine
from cryptocom_ops_hub.db import Database
from cryptocom_ops_hub import Settings, build_hub
from cryptocom_ops_hub.config import ensure_port_available
from cryptocom_ops_hub.oms import OMS
from cryptocom_ops_hub.risk import RiskEngine, RiskRejection
from cryptocom_ops_hub.research import ResearchSource, ResearchWorker
from cryptocom_ops_hub.streams import StreamStore
from cryptocom_ops_hub.vault import ProfitVault
from cryptocom_ops_hub.workers import HostLoadGuard, WorkerPoolManager
from cryptocom_ops_hub.live_activity import LiveActivityBuffer


class _ControlledHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        params = parse_qs(parsed.query)
        state = self.server.state
        state["request_count"] += 1
        state["last_public_path"] = parsed.path
        state["last_public_params"] = params
        state["public_auth_header"] = self.headers.get("X-Crypto-Exch-Api-Key")
        if parsed.path == "/exchange/v1/public/get-tickers":
            self._send({
                "code": 0,
                "result": {"data": [{
                    "i": params.get("instrument_name", [""])[0],
                    "a": state["ticker"]["k"],
                    "b": "49999",
                    "k": "50001",
                    "h": state["ticker"]["h"],
                    "l": state["ticker"]["l"],
                    "t": int(time.time() * 1000),
                }]},
            })
        elif parsed.path == "/exchange/v1/public/get-book":
            self._send({
                "code": 0,
                "result": {"data": [{
                    "bids": [["49999", "1", 1]],
                    "asks": [["50001", "1", 1]],
                    "t": int(time.time() * 1000),
                }]},
            })
        else:
            self.send_error(404)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length))
        state = self.server.state
        state["request_count"] += 1
        api_method = body.get("method")
        params = body.get("params", {})
        if api_method.startswith("private/"):
            if self.path != f"/exchange/v1/{api_method}":
                self.send_error(404)
                return
            request_id = body.get("id")
            nonce = body.get("nonce")
            api_key = body.get("api_key")
            signature = body.get("sig")
            params_string = "".join(
                f"{key}{params[key]}" for key in sorted(params)
            )
            signed = (
                f"{api_method}{request_id}{api_key}"
                f"{params_string}{nonce}"
            )
            expected = hmac.new(
                state["api_secret"].encode("utf-8"),
                signed.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            valid = (
                signature == expected
                and api_key == "test-key"
            )
            if valid:
                state["auth_validated"] = True
            else:
                self._send({"code": 401, "message": "invalid auth"})
                return

        if state["sleep_seconds"]:
            time.sleep(state["sleep_seconds"])
        if state["failures_remaining"]:
            state["failures_remaining"] -= 1
            self.send_response(500)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if api_method == "public/get-ticker":
            response = {
                "code": 0,
                "result": {
                    "data": [
                        {
                            "instrument_name": params["instrument_name"],
                            "k": state["ticker"]["k"],
                            "h": state["ticker"]["h"],
                            "l": state["ticker"]["l"],
                            "t": int(time.time() * 1000),
                        }
                    ]
                },
            }
        elif api_method == "public/get-book":
            response = {
                "code": 0,
                "result": {
                    "data": {
                        "bids": [["49999", "1"]],
                        "asks": [["50001", "1"]],
                        "t": int(time.time() * 1000),
                    }
                },
            }
        elif api_method == "private/user-balance":
            response = {
                "code": 0,
                "result": {"data": [{
                    "position_balances": [
                        {
                            "instrument_name": asset,
                            "quantity": str(
                                Decimal(values["available"])
                                + Decimal(values["held"])
                            ),
                            "reserved_qty": values["held"],
                        }
                        for asset, values in state["balances"].items()
                    ]
                }]},
            }
        elif api_method == "private/get-positions":
            response = {
                "code": 0,
                "result": {"data": state["positions"]},
            }
        elif api_method == "private/create-order":
            state["create_count"] += 1
            response = {
                "code": 0,
                "result": {
                    "order_id": "exchange-order",
                    "client_oid": params["client_oid"],
                },
            }
        elif api_method == "private/get-open-orders":
            response = {
                "code": 0,
                "result": {"data": state["open_orders"]},
            }
        elif api_method == "private/get-trades":
            response = {
                "code": 0,
                "result": {"data": state["order_trades"]},
            }
        elif api_method == "private/get-order-detail":
            response = {
                "code": 0,
                "result": {
                    "order_id": params.get("order_id", "exchange-order"),
                    "client_oid": params.get("client_oid", "client-order"),
                    "status": state["order_status"],
                    "cumulative_quantity": state["order_filled_qty"],
                    "instrument_name": "BTC_USD",
                    "side": "BUY",
                    "create_time": state["order_create_time"],
                },
            }
        elif api_method == "private/cancel-order":
            state["cancel_count"] += 1
            response = {
                "code": 0,
                "result": {"order_id": params["order_id"]},
            }
        elif api_method == "private/cancel-all-orders":
            state["cancel_all_count"] += 1
            response = {
                "code": 0,
            }
        elif api_method == "private/get-deposit-address":
            response = {
                "code": 0,
                "result": {
                    "data": {
                        "address": "bc1qmockaddress",
                        "memo": "mock-memo",
                    }
                },
            }
        elif api_method == "private/get-currency-networks":
            response = {
                "code": 0,
                "result": {
                    "data": [
                        {
                            "network": "BTC",
                            "confirmations": 2,
                            "deposit_enabled": True,
                        }
                    ]
                },
            }
        elif api_method == "private/get-deposit-history":
            response = {
                "code": 0,
                "result": {
                    "data": [
                        {
                            "currency": "BTC",
                            "network": "BTC",
                            "amount": "0.25",
                            "status": "COMPLETED",
                            "txid": "mock-txid",
                            "timestamp": int(time.time() * 1000),
                        }
                    ]
                },
            }
        elif api_method.startswith("private/fiat/"):
            response = {
                "code": 400,
                "message": "fiat deposit unavailable",
            }
        else:
            response = {"code": 404, "message": "unknown method"}
        self._send(response)

    def _send(self, payload: dict[str, object]) -> None:
        encoded = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        try:
            self.wfile.write(encoded)
        except (BrokenPipeError, ConnectionAbortedError):
            return


class _ControlledServer:
    def __init__(self) -> None:
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), _ControlledHandler
        )
        self.server.daemon_threads = True
        self.server.state = {
            "api_secret": "test-secret",
            "auth_validated": False,
            "request_count": 0,
            "failures_remaining": 0,
            "sleep_seconds": 0,
            "create_count": 0,
            "cancel_count": 0,
            "cancel_all_count": 0,
            "open_orders": [],
            "order_status": "NEW",
            "order_filled_qty": "0",
            "order_create_time": int(time.time() * 1000) - 86400000,
            "order_trades": [],
            "balances": {
                "USD": {"available": "10000", "held": "0"},
            },
            "positions": [],
            "ticker": {"k": "50000", "h": "51000", "l": "49000"},
            "trade_permission": False,
        }
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        host, port = self.server.server_address
        return f"http://{host}:{port}"

    @property
    def state(self) -> dict[str, object]:
        return self.server.state

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


class _ResearchResponse:
    headers = {"Content-Type": "application/json"}
    status_code = 200
    text = "{}"

    def raise_for_status(self) -> None:
        return

    def json(self) -> dict[str, object]:
        return {"score": 0.8, "spread_bps": 5}


class CryptoComOpsHubTests(TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.env = {
            "CRYPTOCOM_MODE": "paper",
            "CRYPTOCOM_DB_PATH": str(self.root / "ops.db"),
            "CRYPTOCOM_SNAPSHOT_DIR": str(self.root / "snapshots"),
            "CRYPTOCOM_HOST": "127.0.0.1",
            "CRYPTOCOM_MAX_NOTIONAL_PER_ORDER": "1000",
            "CRYPTOCOM_PAPER_LATENCY_SECONDS": "0",
        }

    def tearDown(self):
        self.tempdir.cleanup()

    def test_paper_default_and_live_gate_fail_closed(self):
        with patch.dict(
            os.environ,
            {"CRYPTOCOM_HOST": "127.0.0.1"},
            clear=True,
        ):
            observe_settings = Settings.from_env(self.root)
            self.assertEqual(observe_settings.mode, "observe")

        with patch.dict(os.environ, self.env, clear=True):
            settings = Settings.from_env(self.root)
            self.assertEqual(settings.mode, "paper")
            self.assertEqual(settings.host, "127.0.0.1")
            self.assertEqual(settings.port, 5080)
            self.assertEqual(settings.waitress_threads, 8)

        live_env = dict(self.env, CRYPTOCOM_MODE="live_armed")
        with patch.dict(os.environ, live_env, clear=True):
            with self.assertRaises(ValueError):
                Settings.from_env(self.root)

        live_env.update({
            "CRYPTOCOM_API_KEY": "test-key",
            "CRYPTOCOM_API_SECRET": "test-secret",
            "CRYPTOCOM_LIVE_ENABLED": "false",
            "CRYPTOCOM_ENDPOINT_VERIFIED": "false",
        })
        with patch.dict(os.environ, live_env, clear=True):
            self.assertEqual(Settings.from_env(self.root).mode, "live_armed")

    def test_local_env_is_loaded_for_plug_and_play(self) -> None:
        (self.root / ".env").write_text(
            "CRYPTOCOM_MODE=paper\n"
            "CRYPTOCOM_HOST=127.0.0.1\n"
            "CRYPTOCOM_DB_PATH=ops.db\n",
            encoding="utf-8",
        )
        with patch.dict(os.environ, {}, clear=True):
            settings = Settings.from_env(self.root)
            self.assertEqual(settings.mode, "paper")
            self.assertEqual(settings.host, "127.0.0.1")

    def test_port_conflict_fails_cleanly(self) -> None:
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        with self.assertRaisesRegex(
            RuntimeError,
            "already in use",
        ):
            ensure_port_available("127.0.0.1", port)
        probe.close()

    def test_remote_auth_roles_csrf_and_confirmation(self) -> None:
        auth_env = dict(
            self.env,
            CRYPTOCOM_REMOTE_AUTH_ENABLED="true",
            CRYPTOCOM_REMOTE_READ_TOKEN="read-token",
            CRYPTOCOM_REMOTE_OPERATOR_TOKEN="operator-token",
            CRYPTOCOM_REMOTE_SESSION_SECRET="test-session-secret",
        )
        with patch.dict(os.environ, auth_env, clear=True):
            settings = Settings.from_env(self.root)
            app, _ = build_hub(settings)
            read_client = app.test_client()
            read_login = read_client.post(
                "/api/auth/session",
                json={"token": "read-token"},
            )
            self.assertEqual(read_login.status_code, 200)
            self.assertEqual(
                read_login.get_json()["role"], "read_only"
            )
            self.assertEqual(
                read_client.get("/api/state").status_code, 200
            )
            self.assertEqual(
                read_client.get("/api/funds").status_code, 200
            )
            denied = read_client.post(
                "/api/actions/arm-paper",
                json={
                    "reason": "read-only denied",
                    "confirmation": "CONFIRM",
                },
            )
            self.assertEqual(denied.status_code, 403)
            monitor = read_client.get("/api/live-system-monitor").get_json()
            self.assertEqual(monitor["security"]["auth"]["role"], "read_only")
            self.assertNotIn("csrf_token", json.dumps(monitor))
            self.assertTrue(any(
                event["stage"] == "remote_auth_failure"
                and "operator role required" in event["result"]
                for event in monitor["timeline"]
            ))

            operator_client = app.test_client()
            operator_login = operator_client.post(
                "/api/auth/session",
                json={"token": "operator-token"},
            )
            csrf = operator_login.get_json()["csrf_token"]
            missing_confirmation = operator_client.post(
                "/api/actions/arm-paper",
                json={"reason": "missing confirmation"},
                headers={"X-CSRF-Token": csrf},
            )
            self.assertEqual(missing_confirmation.status_code, 409)
            confirmed = operator_client.post(
                "/api/actions/arm-paper",
                json={
                    "reason": "operator confirmed",
                    "confirmation": "CONFIRM",
                },
                headers={"X-CSRF-Token": csrf},
            )
            self.assertEqual(confirmed.status_code, 200)

            token_client = app.test_client()
            csrf = hmac.new(
                b"test-session-secret",
                b"operator-token",
                hashlib.sha256,
            ).hexdigest()
            token_confirmed = token_client.post(
                "/api/actions/disarm-paper",
                json={
                    "reason": "token confirmed",
                    "confirmation": "CONFIRM",
                },
                headers={
                    "X-Remote-Token": "operator-token",
                    "X-CSRF-Token": csrf,
                },
            )
            self.assertEqual(token_confirmed.status_code, 200)

    def test_worker_pool_and_host_load_guard(self) -> None:
        guard = HostLoadGuard(
            enabled=True,
            cpu_threshold=85,
            memory_threshold=85,
            temp_threshold=90,
            research_floor=1,
            research_ceiling=3,
        )
        pool = WorkerPoolManager(
            worker_cap=3,
            research_workers=1,
            feature_workers=1,
            autobalance_workers=1,
            oms_workers=1,
            cpu_affinity=(),
            process_priority="normal",
            load_guard=guard,
        )
        pool.start()
        self.assertEqual(
            pool.submit_feature(lambda: 42).result(timeout=2),
            42,
        )
        self.assertIn("worker_cap", pool.status())
        pool.stop()

    def test_observe_blocks_mutations_and_allows_live_quotes(self) -> None:
        server = _ControlledServer()
        try:
            observe_adapter = CryptoComAdapter(
                server.base_url,
                "",
                "",
                False,
                execution_mode="observe",
            )
            quote = observe_adapter.get_quote("BTC_USD")
            self.assertEqual(quote["pair"], "BTC_USD")
            with self.assertRaisesRegex(AdapterError, "OBSERVE"):
                observe_adapter.submit_order({
                    "pair": "BTC_USD",
                    "side": "buy",
                    "order_type": "market",
                    "qty": "0.001",
                    "client_order_id": "observe-order",
                })
            with self.assertRaisesRegex(AdapterError, "OBSERVE"):
                observe_adapter.cancel_order("exchange-order")
            with self.assertRaisesRegex(AdapterError, "OBSERVE"):
                observe_adapter.cancel_all_orders()

            observe_env = dict(
                self.env,
                CRYPTOCOM_MODE="observe",
            )
            with patch.dict(os.environ, observe_env, clear=True):
                settings = Settings.from_env(self.root)
                settings = replace(
                    settings,
                    cryptocom_base_url=server.base_url,
                )
                app, _ = build_hub(settings)
                client = app.test_client()
                oms = app.extensions["cryptocom_oms"]
                live_quote = oms.adapter.get_quote("BTC_USD")
                decision = oms.adaptive.score(
                    "BTC_USD",
                    live_quote,
                )
                self.assertIn("exchange", decision["features"])
                self.assertIn("external", decision["features"])
                self.assertEqual(
                    client.get("/api/health").get_json()["mode"],
                    "observe",
                )
                order = client.post(
                    "/api/orders",
                    json={
                        "pair": "BTC_USD",
                        "side": "buy",
                        "order_type": "market",
                        "qty": "0.001",
                        "idempotency_key": "observe-api",
                    },
                )
                self.assertEqual(order.status_code, 409)
                self.assertIn("OBSERVE", order.get_json()["message"])
                self.assertEqual(
                    client.post(
                        "/api/actions/cancel-all",
                        json={"reason": "observe test"},
                    ).status_code,
                    409,
                )
                self.assertEqual(
                    client.post(
                        "/api/actions/flatten",
                        json={"reason": "observe test"},
                    ).status_code,
                    409,
                )
        finally:
            server.close()

    def test_observe_read_only_key_and_live_activation_gates(self) -> None:
        server = _ControlledServer()
        try:
            observe_env = dict(
                self.env,
                CRYPTOCOM_MODE="observe",
                CRYPTOCOM_LIVE_ENABLED="true",
                CRYPTOCOM_ENDPOINT_VERIFIED="true",
                CRYPTOCOM_API_KEY="test-key",
                CRYPTOCOM_API_SECRET="test-secret",
            )
            with patch.dict(os.environ, observe_env, clear=True):
                settings = Settings.from_env(self.root)
                settings = replace(
                    settings,
                    cryptocom_base_url=server.base_url,
                )
                app, _ = build_hub(settings)
                client = app.test_client()
                database = app.extensions["cryptocom_database"]
                oms = app.extensions["cryptocom_oms"]
                with patch.object(
                    oms.adapter,
                    "clock_timestamp",
                    side_effect=AdapterError("time endpoint unavailable"),
                ) as clock:
                    readiness = oms.readiness()
                clock.assert_not_called()
                self.assertTrue(readiness["api_connected"])
                self.assertIsNone(readiness["read_only_key"])
                self.assertTrue(readiness["read_access"])
                self.assertIsNone(readiness["trade_permission"])
                self.assertIsNone(readiness["exchange_clock_verified"])
                self.assertIn("server-time", readiness["clock_error"])
                self.assertTrue(readiness["live_activation_ready"])

                database.set_reconciliation_ready(True)
                with database.transaction() as connection:
                    now = "2099-01-01T00:00:00+00:00"
                    connection.execute(
                        "INSERT INTO research_sources"
                        "(source_key, url, category, asset_class,"
                        " market_session, freshness_seconds,"
                        " last_fetched_at, last_status, source_hash,"
                        " last_error) VALUES"
                        " ('test-source', 'https://example.test', 'news',"
                        " 'us_equity', 'equity', 300, ?, 'ok', 'hash', '')",
                        (now,),
                    )
                    connection.execute(
                        "INSERT INTO research_cache"
                        "(source_key, payload_json, source_hash, fetched_at,"
                        " observed_at, freshness_seconds) VALUES"
                        " ('test-source', '{}', 'hash', ?, ?, 300)",
                        (now, now),
                    )
                readiness = oms.readiness()
                self.assertTrue(readiness["fresh_research"])
                self.assertFalse(readiness["trade_permission"])
                self.assertTrue(readiness["live_activation_ready"])
                self.assertEqual(
                    readiness["permission_error"],
                    "trade permission cannot be verified automatically",
                )
                page = client.get("/").get_data(as_text=True)
                self.assertIn('id="exchangeClockStatus"', page)
                self.assertIn('id="readinessExplanation"', page)

                with patch.object(
                    oms.adapter, "get_quote", side_effect=AdapterError("offline")
                ):
                    activated = client.post(
                        "/api/actions/activate-live",
                        json={
                            "reason": "activation test",
                            "confirmation": "CONFIRM",
                        },
                    )
                self.assertEqual(activated.status_code, 200)
                self.assertEqual(
                    database.execution_mode(), "live_armed"
                )
                result = activated.get_json()
                self.assertFalse(result["activation_readiness_gate_enforced"])
                self.assertTrue(result["live_activation_ready"])
                self.assertTrue(result["live_routing_armed"])
                self.assertTrue(result["live_trading_safeguards_disabled"])
                self.assertFalse(result["endpoint_handshake"])
                self.assertEqual(
                    client.post(
                        "/api/orders",
                        json={
                            "pair": "BTC_USD",
                            "side": "buy",
                            "order_type": "market",
                            "qty": "0.001",
                            "idempotency_key": "unverified-permission",
                        },
                    ).status_code,
                    201,
                )
                dropped = client.post(
                    "/api/actions/drop-observe",
                    json={
                        "reason": "drop test",
                        "confirmation": "CONFIRM",
                    },
                )
                self.assertEqual(dropped.status_code, 200)
                self.assertEqual(
                    dropped.get_json()["mode"], "observe"
                )
                self.assertEqual(
                    database.execution_mode(), "observe"
                )
        finally:
            server.close()

    def test_mirror_lease_and_read_only_gate(self) -> None:
        lease_path = self.root / "lease.json"
        lease_path.write_text(
            json.dumps({
                "authority": "tower",
                "writer_role": "single_writer",
                "lease_id": "tower-lease",
                "expires_at": "2099-01-01T00:00:00+00:00",
            }),
            encoding="utf-8",
        )
        namespace = runpy.run_path(
            "scripts/verify_mirror_lease.py",
            run_name="mirror_lease_test",
        )
        lease = namespace["verify_lease"](lease_path)
        self.assertEqual(lease["lease_id"], "tower-lease")

        mirror_env = dict(
            self.env,
            CRYPTOCOM_MIRROR_READ_ONLY="true",
            CRYPTOCOM_MODE="live_armed",
            CRYPTOCOM_LIVE_ENABLED="true",
            CRYPTOCOM_ENDPOINT_VERIFIED="true",
            CRYPTOCOM_API_KEY="test-key",
            CRYPTOCOM_API_SECRET="test-secret",
        )
        with patch.dict(os.environ, mirror_env, clear=True):
            with self.assertRaisesRegex(ValueError, "mirror read-only"):
                Settings.from_env(self.root)

        invalid_host_env = dict(
            self.env,
            CRYPTOCOM_HOST="0.0.0.0",
        )
        with patch.dict(os.environ, invalid_host_env, clear=True):
            with self.assertRaisesRegex(ValueError, "127.0.0.1"):
                Settings.from_env(self.root)

        invalid_numeric_env = dict(
            self.env,
            CRYPTOCOM_MAX_NOTIONAL_PER_ORDER="NaN",
        )
        with patch.dict(os.environ, invalid_numeric_env, clear=True):
            with self.assertRaisesRegex(ValueError, "finite"):
                Settings.from_env(self.root)

        invalid_concentration_env = dict(
            self.env,
            CRYPTOCOM_MAX_POSITION_CONCENTRATION="1.1",
        )
        with patch.dict(
            os.environ, invalid_concentration_env, clear=True
        ):
            with self.assertRaisesRegex(ValueError, "cannot exceed 1"):
                Settings.from_env(self.root)

    def test_paper_flow_is_idempotent(self):
        with patch.dict(os.environ, self.env, clear=True):
            settings = Settings.from_env(self.root)
            app, snapshot = build_hub(settings)
            client = app.test_client()

            self.assertEqual(client.get("/api/health").status_code, 200)
            self.assertEqual(client.get("/api/ping").status_code, 200)
            self.assertFalse(
                client.get("/api/state").get_json()["paper_armed"]
            )
            self.assertEqual(
                client.post(
                    "/api/actions/arm-paper",
                    json={"reason": "test"},
                ).status_code,
                200,
            )
            self.assertEqual(
                client.post(
                    "/api/market/quote",
                    json={"pair": "BTC_USD", "price": "50000"},
                ).status_code,
                200,
            )

            order = {
                "pair": "BTC_USD",
                "side": "buy",
                "order_type": "market",
                "qty": "0.001",
                "idempotency_key": "retry-test",
            }
            first = client.post("/api/orders", json=order)
            second = client.post("/api/orders", json=order)
            self.assertEqual(first.status_code, 201)
            self.assertEqual(second.status_code, 201)
            self.assertEqual(
                first.get_json()["client_order_id"],
                second.get_json()["client_order_id"],
            )

            removed = client.post(
                "/api/actions/trip-kill-switch",
                json={"reason": "drill"},
            )
            self.assertEqual(removed.status_code, 404)

            paths = snapshot.run_once()
            self.assertTrue(Path(paths["sqlite"]).exists())
            self.assertTrue(Path(paths["json"]).exists())
            self.assertTrue(Path(paths["audit_jsonl"]).exists())

    def test_risk_rejects_invalid_and_unfunded_orders(self):
        with patch.dict(os.environ, self.env, clear=True):
            settings = Settings.from_env(self.root)
            app, _ = build_hub(settings)
            client = app.test_client()
            client.post(
                "/api/actions/arm-paper",
                json={"reason": "test"},
            )
            client.post(
                "/api/market/quote",
                json={"pair": "BTC_USD", "price": "50000"},
            )

            invalid = client.post(
                "/api/orders",
                json={
                    "pair": "BTC_USD",
                    "side": "hold",
                    "order_type": "market",
                    "qty": "0.001",
                    "idempotency_key": "invalid-side",
                },
            )
            self.assertEqual(invalid.status_code, 409)
            self.assertIn("side", invalid.get_json()["message"])

            nan_qty = client.post(
                "/api/orders",
                json={
                    "pair": "BTC_USD",
                    "side": "buy",
                    "order_type": "market",
                    "qty": "NaN",
                    "idempotency_key": "nan-qty",
                },
            )
            self.assertEqual(nan_qty.status_code, 409)
            self.assertIn("finite", nan_qty.get_json()["message"])

            unfunded_sell = client.post(
                "/api/orders",
                json={
                    "pair": "BTC_USD",
                    "side": "sell",
                    "order_type": "market",
                    "qty": "0.001",
                    "idempotency_key": "unfunded-sell",
                },
            )
            self.assertEqual(unfunded_sell.status_code, 409)
            self.assertIn(
                "base inventory",
                unfunded_sell.get_json()["message"],
            )

    def test_research_worker_and_adaptive_explainability(self) -> None:
        with patch.dict(os.environ, self.env, clear=True):
            settings = Settings.from_env(self.root)
            database = Database(settings.db_path)
            database.initialize()
            live_activity = LiveActivityBuffer(capacity=100)
            source = ResearchSource(
                key="test_news",
                url="https://www.sec.gov/test.json",
                category="news",
                asset_class="us_equity",
                market_session="equity",
                freshness_seconds=300,
            )
            worker = ResearchWorker(
                database,
                (source,),
                ("www.sec.gov",),
                enabled=True,
                live_activity=live_activity,
            )
            with patch(
                "requests.Session.get",
                return_value=_ResearchResponse(),
            ):
                result = worker.run_once()
            self.assertEqual(result["results"][0]["status"], "ok")
            activity = live_activity.snapshot(limit=20)
            self.assertTrue(
                any(
                    event["stage"] == "source_started"
                    and event["source_url"] == source.url
                    for event in activity["events"]
                )
            )
            response_event = next(
                event for event in activity["events"]
                if event["stage"] == "response_found"
            )
            self.assertIn('"score":0.8', response_event["result"])
            self.assertTrue(any(
                event["stage"] == "cache_refreshed"
                for event in activity["events"]
            ))
            self.assertEqual(worker.status()["sources"][0]["url"], source.url)

            adaptive = AdaptiveEngine(database, worker)
            decision = adaptive.score(
                "BTC_USD",
                {
                    "price": "51000",
                    "high": "51000",
                    "low": "49000",
                    "timestamp": time.time(),
                },
            )
            self.assertIn("exchange", decision["features"])
            self.assertIn("external", decision["features"])
            with database.connection() as connection:
                explainability = connection.execute(
                    "SELECT inputs_hash FROM decision_explainability"
                ).fetchone()
            self.assertEqual(
                explainability["inputs_hash"],
                decision["inputs_hash"],
            )

    def test_research_api_can_return_latest_sample_per_source(self) -> None:
        with patch.dict(os.environ, self.env, clear=True):
            settings = Settings.from_env(self.root)
            app, _ = build_hub(settings)
            database = app.extensions["cryptocom_database"]
            now = datetime.now(timezone.utc).isoformat()
            with database.transaction() as connection:
                for source in ("news", "funding"):
                    connection.execute(
                        "INSERT INTO research_sources"
                        "(source_key, url, category, asset_class,"
                        " market_session, freshness_seconds)"
                        " VALUES (?, 'https://example.test', 'news',"
                        " 'spot_crypto', '24_7', 300)",
                        (source,),
                    )
                for source, value in (("news", "old"), ("funding", "one"), ("news", "new")):
                    connection.execute(
                        "INSERT INTO research_cache"
                        "(source_key, payload_json, source_hash, fetched_at,"
                        " observed_at, freshness_seconds)"
                        " VALUES (?, ?, ?, ?, ?, 300)",
                        (source, json.dumps({"value": value}), value, now, now),
                    )
            client = app.test_client()
            self.assertEqual(len(client.get("/api/research").get_json()["rows"]), 3)
            response = client.get("/api/research?latest=true")
            self.assertEqual(response.status_code, 200)
            rows = response.get_json()["rows"]
            self.assertEqual(len(rows), 2)
            self.assertEqual(
                {row["source_key"]: json.loads(row["payload_json"])["value"] for row in rows},
                {"news": "new", "funding": "one"},
            )
            self.assertTrue(all(row["fresh"] for row in rows))
            self.assertEqual(client.get("/api/research?latest=invalid").status_code, 400)

    def test_decision_records_research_inputs_without_changing_score(self) -> None:
        with patch.dict(os.environ, self.env, clear=True):
            settings = Settings.from_env(self.root)
            database = Database(settings.db_path)
            database.initialize()
            worker = ResearchWorker(database, (), ())
            adaptive = AdaptiveEngine(database, worker)
            rows = [
                {
                    "source_key": "news", "category": "news",
                    "market_session": "equity", "fetched_at": "2026-01-02T00:00:00+00:00",
                    "fresh": True, "payload_json": '{"score": 0.6}',
                },
                {
                    "source_key": "news", "category": "news",
                    "market_session": "equity", "fetched_at": "2026-01-01T00:00:00+00:00",
                    "fresh": False, "payload_json": '{"score": 0.9}',
                },
                {
                    "source_key": "funding", "category": "crypto_funding",
                    "market_session": "24_7", "fetched_at": "2026-01-02T00:00:00+00:00",
                    "fresh": True, "payload_json": '{"score": -0.4}',
                },
            ]
            with patch.object(worker, "snapshot", return_value={"rows": rows}):
                decision = adaptive.score(
                    "BTC_USD",
                    {"price": "51000", "high": "51000", "low": "49000",
                     "timestamp": time.time()},
                    ignore_vetoes=True,
                )
            features = decision["features"]
            assert isinstance(features, dict)
            external = features["external"]
            assert isinstance(external, dict)
            confidence = decision["confidence"]
            assert isinstance(confidence, (int, float))
            self.assertAlmostEqual(external["sentiment"], 0.3)
            self.assertAlmostEqual(external["spread"], -0.2)
            self.assertAlmostEqual(external["session"], 0.75)
            self.assertAlmostEqual(confidence, 0.585)
            self.assertEqual(decision["action"], "buy")
            inputs = {item["source_key"]: item for item in external["source_inputs"]}
            self.assertEqual(inputs["news"]["fresh_samples"], 1)
            self.assertEqual(inputs["news"]["stale_samples"], 1)
            self.assertAlmostEqual(inputs["news"]["sentiment_input"], 0.6)
            self.assertAlmostEqual(inputs["funding"]["spread_input"], -0.4)

            oms = OMS(settings, database, Mock(), RiskEngine(settings, database))
            recorded_rows = oms.decision_explainability()["rows"]
            assert isinstance(recorded_rows, list)
            recorded = recorded_rows[0]
            self.assertEqual(
                json.loads(recorded["features_json"])["weights"],
                features["weights"],
            )
            self.assertEqual(
                json.loads(recorded["external_json"])["source_inputs"],
                external["source_inputs"],
            )
            app, _ = build_hub(settings)
            response = app.test_client().get("/api/explainability?limit=1")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                json.loads(response.get_json()["rows"][0]["features_json"])[
                    "decision_threshold"
                ],
                0.15,
            )
            with database.transaction() as connection:
                connection.execute(
                    "INSERT INTO decision_explainability"
                    "(pair, action, inputs_hash, exchange_json, external_json,"
                    " vetoes_json, confidence, created_at)"
                    " VALUES ('BTC_USD', 'hold', 'old', '{}', '{}', '[]', 0, 'old')"
                )
            recorded_rows = oms.decision_explainability()["rows"]
            assert isinstance(recorded_rows, list)
            self.assertIsNone(recorded_rows[0]["features_json"])

    def test_live_activity_buffer_and_api(self) -> None:
        buffer = LiveActivityBuffer(capacity=2)
        buffer.emit(
            worker="research",
            stage="source_started",
            task="fetch:test",
            source="test",
            source_url="https://example.test/feed",
            domain="example.test",
            looking_for="news",
            status="running",
        )
        buffer.emit(
            worker="research",
            stage="source_complete",
            task="fetch:test",
            source="test",
            source_url="https://example.test/feed",
            domain="example.test",
            looking_for="news",
            result="found=3",
            status="complete",
        )
        buffer.emit(
            worker="oms",
            stage="reconcile_started",
            task="reconciliation",
            looking_for="balances",
            status="running",
        )
        snapshot = buffer.snapshot()
        self.assertEqual(len(snapshot["events"]), 2)
        self.assertEqual(snapshot["active"]["worker"], "oms")
        self.assertEqual(
            snapshot["events"][0]["source_url"],
            "",
        )

        with patch.dict(os.environ, self.env, clear=True):
            settings = Settings.from_env(self.root)
            app, _ = build_hub(settings)
            live = app.extensions["cryptocom_live_activity"]
            live.emit(
                worker="research",
                stage="source_started",
                task="fetch:api",
                source_url="https://example.test/api",
                domain="example.test",
                looking_for="market data",
                status="running",
            )
            response = app.test_client().get(
                "/api/live-activity?limit=10"
            )
            self.assertEqual(response.status_code, 200)
            payload = response.get_json()
            self.assertEqual(payload["events"][0]["worker"], "research")
            self.assertEqual(
                payload["events"][0]["domain"],
                "example.test",
            )
            monitor = app.test_client().get(
                "/api/live-system-monitor"
            )
            self.assertEqual(monitor.status_code, 200)
            monitor_payload = monitor.get_json()
            self.assertIn("research", monitor_payload)
            self.assertIn("security", monitor_payload)
            self.assertIn("diagnostics", monitor_payload)
            self.assertIn("repairs", monitor_payload)
            self.assertIn("heartbeat", monitor_payload)
            self.assertLessEqual(
                settings.research_interval_seconds,
                10,
            )

    def test_research_interval_defaults_and_caps_at_ten_seconds(self):
        for configured, expected in ((None, 10), ("300", 10), ("5", 5)):
            env = dict(self.env)
            if configured is not None:
                env["CRYPTOCOM_RESEARCH_INTERVAL_SECONDS"] = configured
            with self.subTest(configured=configured):
                with patch.dict(os.environ, env, clear=True):
                    self.assertEqual(
                        Settings.from_env(self.root).research_interval_seconds, expected
                    )

    def test_monitor_reports_real_events_without_new_exchange_checks(self):
        with patch.dict(os.environ, self.env, clear=True):
            app, _ = build_hub(Settings.from_env(self.root))
            activity = app.extensions["cryptocom_live_activity"]
            activity.emit(
                worker="research", stage="source_started", task="fetch:one",
                source="one", source_url="https://example.test/one",
                looking_for="market data", status="running",
            )
            activity.emit(
                worker="oms", stage="complete", task="other",
                result="done", status="complete",
            )
            streams = app.extensions["cryptocom_streams"]
            streams.emit(
                "diagnostics", source="hub_service", status="service_exit",
                severity="error", payload={"exit_code": 1, "backoff_seconds": 2},
            )
            oms = app.extensions["cryptocom_oms"]
            with patch.object(oms, "readiness") as readiness:
                data = app.test_client().get("/api/live-system-monitor").get_json()
            readiness.assert_not_called()
            self.assertEqual(data["heartbeat"]["status"], "stopped")
            self.assertIsNone(data["heartbeat"]["countdown_seconds"])
            self.assertEqual(
                data["activity"]["active_tasks"][0]["source_url"],
                "https://example.test/one",
            )
            self.assertTrue(any(
                event["stage"] == "service_exit"
                and "exit_code=1" in event["result"]
                for event in data["timeline"]
            ))
            self.assertTrue(any(
                event["stage"] == "service_exit" for event in data["repairs"]
            ))
            self.assertNotIn("csrf_token", data["security"]["auth"])
            self.assertIsNone(data["security"]["api_connected"])
            worker = app.extensions["cryptocom_research"]
            worker._phase = "waiting"
            worker._next_run_at = (
                datetime.now(timezone.utc) + timedelta(seconds=30)
            ).isoformat()
            with patch.object(worker, "_thread") as thread:
                thread.is_alive.return_value = True
                waiting = app.test_client().get(
                    "/api/live-system-monitor"
                ).get_json()["heartbeat"]
            self.assertEqual(waiting["status"], "waiting")
            self.assertGreater(waiting["countdown_seconds"], 0)
            self.assertLessEqual(waiting["countdown_seconds"], 30)

    def test_research_wait_countdown_starts_after_cycle(self):
        database = Database(self.root / "research.db")
        database.initialize()
        worker = ResearchWorker(database, (), (), interval_seconds=60)
        waits = []

        def wait(seconds):
            if seconds == 0:
                return False
            waits.append((seconds, worker._phase, worker._next_run_at))
            return True

        with patch.object(worker._stop, "wait", side_effect=wait):
            with patch.object(worker, "run_once") as run_once:
                worker._periodic()
        run_once.assert_called_once()
        self.assertEqual(waits[0][:2], (10, "waiting"))
        remaining = (
            datetime.fromisoformat(waits[0][2]) - datetime.now(timezone.utc)
        ).total_seconds()
        self.assertGreater(remaining, 8)
        self.assertLessEqual(remaining, 10)
        self.assertEqual(worker._phase, "stopped")

    def test_live_order_does_not_require_current_reconciliation(self):
        live_env = dict(
            self.env,
            CRYPTOCOM_MODE="live_armed",
            CRYPTOCOM_LIVE_ENABLED="true",
            CRYPTOCOM_ENDPOINT_VERIFIED="true",
            CRYPTOCOM_API_KEY="test-key",
            CRYPTOCOM_API_SECRET="test-secret",
        )
        with patch.dict(os.environ, live_env, clear=True):
            settings = Settings.from_env(self.root)
            app, _ = build_hub(settings)
            client = app.test_client()
            database = app.extensions["cryptocom_database"]
            with database.connection() as connection:
                version = connection.execute(
                    "SELECT version FROM schema_migrations "
                    "ORDER BY version DESC LIMIT 1"
                ).fetchone()["version"]
            self.assertEqual(version, 9)
            self.assertFalse(
                client.get("/api/state").get_json()[
                    "reconciliation_ready"
                ]
            )

            oms = app.extensions["cryptocom_oms"]
            with patch.object(
                oms.adapter, "submit_order",
                return_value={"status": "pending", "exchange_order_id": "test-order"},
            ) as submit:
                response = client.post(
                    "/api/orders",
                    json={
                        "pair": "BTC_USD",
                        "side": "buy",
                        "order_type": "market",
                        "qty": "0.001",
                        "idempotency_key": "live-unreconciled",
                    },
                )
            self.assertEqual(response.status_code, 201)
            submit.assert_called_once()

            database.set_reconciliation_ready(True)
            app2, _ = build_hub(settings)
            self.assertFalse(
                app2.test_client().get("/api/state").get_json()[
                    "reconciliation_ready"
                ]
            )


class CryptoComAdapterIntegrationTests(TestCase):
    def setUp(self) -> None:
        self.server = _ControlledServer()
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.live_env = {
            "CRYPTOCOM_MODE": "live_armed",
            "CRYPTOCOM_LIVE_ENABLED": "true",
            "CRYPTOCOM_ENDPOINT_VERIFIED": "true",
            "CRYPTOCOM_API_KEY": "test-key",
            "CRYPTOCOM_API_SECRET": "test-secret",
            "CRYPTOCOM_DB_PATH": str(self.root / "ops.db"),
            "CRYPTOCOM_SNAPSHOT_DIR": str(self.root / "snapshots"),
            "CRYPTOCOM_HOST": "127.0.0.1",
            "CRYPTOCOM_MAX_NOTIONAL_PER_ORDER": "1000",
        }

    def tearDown(self) -> None:
        self.server.close()
        self.tempdir.cleanup()

    def _adapter(
        self,
        timeout_seconds: float = 1,
    ) -> CryptoComAdapter:
        return CryptoComAdapter(
            self.server.base_url,
            "test-key",
            "test-secret",
            True,
            execution_mode="live_armed",
            timeout_seconds=timeout_seconds,
        )

    def test_auth_signing_and_account_summary(self) -> None:
        balances = self._adapter().balances()
        self.assertEqual(balances["USD"]["available"], "10000")
        self.assertTrue(self.server.state["auth_validated"])

    def test_user_balance_separates_reserved_amount(self) -> None:
        self.server.state["balances"]["USD"] = {
            "available": "25",
            "held": "5",
        }
        balances = self._adapter().balances()
        self.assertEqual(balances["USD"], {
            "available": "25",
            "held": "5",
        })

    def test_user_balance_rejects_missing_reserved_quantity(self) -> None:
        adapter = self._adapter()
        payload = {"result": {"data": [{
            "position_balances": [{
                "instrument_name": "USD",
                "quantity": "30",
            }],
        }]}}
        with patch.object(adapter, "_request", return_value=payload):
            with self.assertRaisesRegex(AdapterError, "balance quantities"):
                adapter.balances()

    def test_deposit_address_network_history_and_fiat_fallback(
        self,
    ) -> None:
        adapter = self._adapter()
        address = adapter.get_deposit_address("BTC", "BTC")
        self.assertEqual(address["address"], "bc1qmockaddress")
        self.assertEqual(address["memo"], "mock-memo")
        networks = adapter.get_currency_networks("BTC")
        self.assertEqual(networks[0]["network"], "BTC")
        history = adapter.get_deposit_history("BTC")
        self.assertEqual(history[0]["txid"], "mock-txid")
        fiat_info = adapter.get_fiat_deposit_info()
        self.assertFalse(fiat_info["available"])
        self.assertIn("unavailable", fiat_info["reason"])
        self.assertEqual(
            adapter.get_fiat_deposit_history(),
            [],
        )

    def test_funds_api_syncs_deposit_history(self) -> None:
        with patch.dict(os.environ, self.live_env, clear=True):
            settings = Settings.from_env(self.root)
            settings = replace(
                settings,
                cryptocom_base_url=self.server.base_url,
            )
            app, _ = build_hub(settings)
            database = app.extensions["cryptocom_database"]
            database.set_reconciliation_ready(True)
            response = app.test_client().get(
                "/api/funds?currency=BTC&network=BTC"
            )
            self.assertEqual(response.status_code, 200)
            payload = response.get_json()
            self.assertEqual(
                payload["deposit_helper"]["address"]["address"],
                "bc1qmockaddress",
            )
            self.assertEqual(
                payload["deposit_history"][0]["txid"],
                "mock-txid",
            )
            self.assertTrue(payload["withdrawal_disabled"])
            self.assertEqual(payload["withdrawal_routes"], [])
            with database.connection() as connection:
                row = connection.execute(
                    "SELECT txid FROM deposit_history "
                    "WHERE txid = 'mock-txid'"
                ).fetchone()
            self.assertEqual(row["txid"], "mock-txid")

    def test_no_withdrawal_routes_or_methods_exist(self) -> None:
        adapter = self._adapter()
        self.assertFalse(adapter.capabilities()["withdrawal_supported"])
        self.assertFalse(hasattr(adapter, "withdraw"))
        self.assertFalse(
            hasattr(adapter, "create_withdrawal")
        )
        observe_env = dict(
            self.live_env,
            CRYPTOCOM_MODE="observe",
            CRYPTOCOM_LIVE_ENABLED="false",
            CRYPTOCOM_ENDPOINT_VERIFIED="false",
            CRYPTOCOM_API_KEY="",
            CRYPTOCOM_API_SECRET="",
        )
        with patch.dict(os.environ, observe_env, clear=True):
            app, _ = build_hub(Settings.from_env(self.root))
        withdrawal_routes = [
            rule.rule
            for rule in app.url_map.iter_rules()
            if "withdraw" in rule.rule.lower()
        ]
        self.assertEqual(withdrawal_routes, [])

    def test_paper_mode_uses_live_public_quote_without_keys(self) -> None:
        paper_env = dict(
            self.live_env,
            CRYPTOCOM_MODE="paper",
            CRYPTOCOM_LIVE_ENABLED="false",
            CRYPTOCOM_ENDPOINT_VERIFIED="false",
            CRYPTOCOM_API_KEY="",
            CRYPTOCOM_API_SECRET="",
        )
        with patch.dict(os.environ, paper_env, clear=True):
            settings = Settings.from_env(self.root)
            settings = replace(
                settings,
                cryptocom_base_url=self.server.base_url,
            )
            app, _ = build_hub(settings)
            client = app.test_client()
            client.post(
                "/api/actions/arm-paper",
                json={"reason": "paper live quote test"},
            )
            submitted = client.post(
                "/api/orders",
                json={
                    "pair": "BTC_USD",
                    "side": "buy",
                    "order_type": "market",
                    "qty": "0.001",
                    "idempotency_key": "paper-live-quote",
                },
            )
            self.assertEqual(submitted.status_code, 201)
            self.assertEqual(
                submitted.get_json()["status"], "filled"
            )

    def test_public_ticker_uses_documented_path_and_last_price(self) -> None:
        adapter = self._adapter()
        quote = adapter.get_quote("BTC_USD")
        self.assertEqual(quote["price"], "50000")
        self.assertEqual(
            self.server.state["last_public_path"],
            "/exchange/v1/public/get-tickers",
        )
        self.assertEqual(
            self.server.state["last_public_params"]["instrument_name"],
            ["BTC_USD"],
        )
        self.assertIsNone(self.server.state["public_auth_header"])

    def test_public_ticker_rejects_wrong_instrument_and_invalid_time(self) -> None:
        adapter = self._adapter()
        payload = {"result": {"data": [{
            "i": "OTHER_USD",
            "a": "50000",
            "t": "1700000000000",
        }]}}
        with patch.object(adapter, "_request", return_value=payload):
            with self.assertRaisesRegex(AdapterError, "different ticker"):
                adapter.get_quote("BTC_USD")
            payload["result"]["data"][0]["i"] = "BTC_USD"
            payload["result"]["data"][0]["t"] = "NaN"
            with self.assertRaisesRegex(AdapterError, "ticker timestamp"):
                adapter.get_quote("BTC_USD")

    def test_full_order_lifecycle_and_orderbook(self) -> None:
        adapter = self._adapter()
        book = adapter.get_orderbook("BTC_USD")
        self.assertEqual(book["bid"], "49999")
        self.assertEqual(book["ask"], "50001")
        self.assertEqual(
            self.server.state["last_public_path"],
            "/exchange/v1/public/get-book",
        )
        submitted = adapter.submit_order({
            "pair": "BTC_USD",
            "side": "buy",
            "order_type": "limit",
            "qty": "0.001",
            "limit_price": "49999",
            "client_order_id": "client-order",
        })
        self.assertEqual(submitted["exchange_order_id"], "exchange-order")
        self.assertEqual(submitted["status"], "pending")
        self.server.state["order_status"] = "FILLED"
        self.server.state["order_filled_qty"] = "0.001"
        queried = adapter.query_order("exchange-order")
        self.assertEqual(queried["status"], "filled")
        self.server.state["order_trades"] = [{
            "trade_id": "trade-1",
            "order_id": "exchange-order",
            "instrument_name": "BTC_USD",
            "traded_price": "49999",
            "traded_quantity": "0.001",
            "fees": "-0.01",
            "fee_instrument_name": "USD",
            "create_time": int(time.time() * 1000),
            "create_time_ns": time.time_ns(),
        }]
        trades = adapter.order_trades("exchange-order")
        self.assertEqual(trades[0]["trade_id"], "trade-1")
        self.assertEqual(adapter.cancel_order("exchange-order")["status"], "pending")
        self.assertEqual(self.server.state["cancel_count"], 1)
        self.server.state["open_orders"] = [{
            "order_id": "open-order",
            "status": "ACTIVE",
        }]
        cancelled = adapter.cancel_all_orders()
        self.assertEqual(cancelled["status"], "pending")
        self.assertEqual(self.server.state["cancel_all_count"], 1)
        with self.assertRaisesRegex(AdapterError, "spot crypto only"):
            adapter.submit_order({
                "pair": "SPY",
                "side": "buy",
                "order_type": "market",
                "qty": "1",
                "client_order_id": "equity-order",
                "asset_class": "us_equity",
            })

    def test_order_detail_rejects_mismatched_or_incomplete_response(self) -> None:
        adapter = self._adapter()
        data = {
            "order_id": "different",
            "status": "ACTIVE",
            "cumulative_quantity": "0",
        }
        with patch.object(adapter, "_request", return_value={"result": data}):
            with self.assertRaisesRegex(AdapterError, "different order"):
                adapter.query_order("expected")
            data["order_id"] = "expected"
            del data["cumulative_quantity"]
            with self.assertRaisesRegex(AdapterError, "executed quantity"):
                adapter.query_order("expected")

    def test_account_recovery_rejects_malformed_rows(self) -> None:
        adapter = self._adapter()
        with patch.object(
            adapter, "_request", return_value={"result": {"data": [{}]}}
        ):
            with self.assertRaisesRegex(AdapterError, "open order ID"):
                adapter.open_orders()
            with self.assertRaisesRegex(AdapterError, "position fields"):
                adapter.positions()

    def test_trade_recovery_filters_orders_and_pages_without_skipping(self) -> None:
        adapter = self._adapter()
        start = 1_700_000_000_000_000_000
        order = {
            "order_id": "expected",
            "status": "FILLED",
            "cumulative_quantity": "0.5",
            "instrument_name": "BTC_USD",
            "create_time_ns": start,
        }

        def trade(trade_id: str, order_id: str, timestamp: int) -> dict[str, object]:
            return {
                "trade_id": trade_id,
                "order_id": order_id,
                "instrument_name": "BTC_USD",
                "create_time_ns": timestamp,
                "create_time": timestamp // 1_000_000,
                "traded_price": "10",
                "traded_quantity": "0.5",
                "fees": "-0.01",
                "fee_instrument_name": "USD",
            }

        page = [trade(str(i), "other", start + i + 2) for i in range(100)]
        target = trade("target", "expected", start + 1)
        with patch.object(adapter, "_request", side_effect=[
            {"result": order},
            {"result": {"data": page}},
            {"result": {"data": [page[0], target]}},
        ]) as request:
            trades = adapter.order_trades("expected")
        self.assertEqual([item["trade_id"] for item in trades], ["target"])
        self.assertEqual(trades[0]["fee"], "0.01")
        params = request.call_args_list[-1].args[1]
        self.assertNotIn("order_id", params)
        self.assertEqual(params["end_time"], start + 3)

        same_time = [trade(str(i), "other", start + 1) for i in range(100)]
        with patch.object(adapter, "_request", side_effect=[
            {"result": order},
            {"result": {"data": same_time}},
            {"result": {"data": same_time}},
        ]):
            with self.assertRaisesRegex(AdapterError, "pagination did not advance"):
                adapter.order_trades("expected")

    def test_timeout_returns_adapter_error(self) -> None:
        self.server.state["sleep_seconds"] = 0.2
        with self.assertRaises(AdapterError):
            self._adapter(timeout_seconds=0.05).balances()

    def test_exchange_retry_events_do_not_expose_credentials(self) -> None:
        self.server.state["failures_remaining"] = 1
        adapter = self._adapter()
        adapter.live_activity = LiveActivityBuffer()
        adapter.balances()
        events = adapter.live_activity.snapshot()["events"]
        self.assertTrue(any(event["stage"] == "retry" for event in events))
        self.assertTrue(any(
            event["stage"] == "request_complete" for event in events
        ))
        self.assertNotIn("test-key", json.dumps(events))
        self.assertNotIn("test-secret", json.dumps(events))

    def test_requests_recover_after_repeated_failures(self) -> None:
        self.server.state["failures_remaining"] = 3
        adapter = self._adapter()
        with self.assertRaises(AdapterError):
            adapter.balances()
        self.assertIn("USD", adapter.balances())
        self.assertEqual(self.server.state["request_count"], 4)

    def test_exchange_clock_is_explicitly_unverified(self) -> None:
        adapter = self._adapter()
        with self.assertRaisesRegex(AdapterError, "server clock cannot be verified"):
            adapter.clock_timestamp()
        self.assertEqual(self.server.state["request_count"], 0)

    @patch.object(CryptoComAdapter, "clock_timestamp", new=lambda self: time.time())
    def test_reconciliation_failure_clears_previous_ready(self) -> None:
        with patch.dict(os.environ, self.live_env, clear=True):
            settings = Settings.from_env(self.root)
            database = Database(settings.db_path)
            database.initialize()
            database.set_reconciliation_ready(True)
            adapter = self._adapter()
            oms = OMS(settings, database, adapter, RiskEngine(settings, database))
            with patch.object(
                adapter, "balances", side_effect=AdapterError("disconnected")
            ):
                with self.assertRaisesRegex(AdapterError, "disconnected"):
                    oms.reconcile()
            self.assertFalse(database.reconciliation_ready())

            database.set_reconciliation_ready(True)
            with patch.object(database, "audit", side_effect=RuntimeError("audit failed")):
                with self.assertRaisesRegex(RuntimeError, "audit failed"):
                    oms.reconcile()
            self.assertFalse(database.reconciliation_ready())

    @patch.object(CryptoComAdapter, "clock_timestamp", new=lambda self: time.time())
    def test_reconciliation_detects_missing_remote_order(self) -> None:
        with patch.dict(os.environ, self.live_env, clear=True):
            settings = Settings.from_env(self.root)
            database = Database(settings.db_path)
            database.initialize()
            live_activity = LiveActivityBuffer(capacity=100)
            oms = OMS(
                settings,
                database,
                self._adapter(),
                RiskEngine(settings, database),
                live_activity=live_activity,
            )
            created_at = "2026-12-25T00:00:00+00:00"
            with database.transaction() as connection:
                connection.execute(
                    "INSERT INTO orders"
                    "(client_order_id, exchange_order_id, exchange, pair,"
                    " side, order_type, qty, status, created_at,"
                    " updated_at, payload_json) VALUES"
                    " (?, ?, 'cryptocom', 'BTC_USD', 'buy', 'market',"
                    " '0.001', 'open', ?, ?, '{}')",
                    (
                        "local-client-order",
                        "local-exchange-order",
                        created_at,
                        created_at,
                    ),
                )

            result = oms.reconcile()
            self.assertTrue(result["drift_detected"])
            self.assertIn(
                "missing_remote_order",
                [item["type"] for item in result["drift"]],
            )
            self.assertFalse(database.reconciliation_ready())
            activity = live_activity.snapshot(limit=20)
            self.assertTrue(
                any(
                    event["stage"] == "reconcile_started"
                    for event in activity["events"]
                )
            )

    @patch.object(CryptoComAdapter, "clock_timestamp", new=lambda self: time.time())
    def test_reconciliation_persists_orphan_remote_order(self) -> None:
        with patch.dict(os.environ, self.live_env, clear=True):
            settings = Settings.from_env(self.root)
            database = Database(settings.db_path)
            database.initialize()
            oms = OMS(
                settings,
                database,
                self._adapter(),
                RiskEngine(settings, database),
            )
            self.server.state["open_orders"] = [{
                "order_id": "orphan-exchange-order",
                "client_oid": "orphan-client-order",
                "instrument_name": "BTC_USD",
                "side": "BUY",
                "order_type": "LIMIT",
                "limit_price": "49900",
                "quantity": "0.001",
                "status": "ACTIVE",
            }]

            result = oms.reconcile()
            self.assertTrue(result["drift_detected"])
            self.assertIn(
                "orphan_remote_order",
                [item["type"] for item in result["drift"]],
            )
            with database.connection() as connection:
                row = connection.execute(
                    "SELECT exchange_order_id, status, order_type, limit_price FROM orders "
                    "WHERE client_order_id = 'orphan-client-order'"
                ).fetchone()
            self.assertEqual(
                row["exchange_order_id"], "orphan-exchange-order"
            )
            self.assertEqual(row["status"], "open")
            self.assertEqual(row["order_type"], "limit")
            self.assertEqual(row["limit_price"], "49900")

    @patch.object(CryptoComAdapter, "clock_timestamp", new=lambda self: time.time())
    def test_reconciliation_applies_partial_fill_and_reports_drift(
        self,
    ) -> None:
        with patch.dict(os.environ, self.live_env, clear=True):
            settings = Settings.from_env(self.root)
            database = Database(settings.db_path)
            database.initialize()
            oms = OMS(
                settings,
                database,
                self._adapter(),
                RiskEngine(settings, database),
            )
            created_at = "2026-12-25T00:00:00+00:00"
            with database.transaction() as connection:
                connection.execute(
                    "INSERT INTO orders"
                    "(client_order_id, exchange_order_id, exchange, pair,"
                    " side, order_type, qty, status, created_at,"
                    " updated_at, payload_json) VALUES"
                    " (?, ?, 'cryptocom', 'BTC_USD', 'buy', 'market',"
                    " '0.001', 'open', ?, ?, '{}')",
                    (
                        "partial-client-order",
                        "partial-exchange-order",
                        created_at,
                        created_at,
                    ),
                )
            self.server.state["order_status"] = "ACTIVE"
            self.server.state["order_filled_qty"] = "0.0004"
            self.server.state["order_trades"] = [{
                "trade_id": "partial-trade",
                "order_id": "partial-exchange-order",
                "instrument_name": "BTC_USD",
                "traded_price": "50000",
                "traded_quantity": "0.0004",
                "fees": "-0.01",
                "fee_instrument_name": "USD",
                "create_time": int(time.time() * 1000),
                "create_time_ns": time.time_ns(),
            }]

            with patch.object(oms.adapter, "order_trades", return_value=[]):
                with self.assertRaisesRegex(AdapterError, "do not match"):
                    oms.reconcile()
            self.assertFalse(database.reconciliation_ready())
            with database.connection() as connection:
                self.assertEqual(
                    connection.execute("SELECT COUNT(*) FROM fills").fetchone()[0],
                    0,
                )
            result = oms.reconcile()
            self.assertTrue(result["drift_detected"])
            with database.connection() as connection:
                fills = connection.execute(
                    "SELECT fill_qty FROM fills"
                ).fetchall()
                position = connection.execute(
                    "SELECT qty FROM positions "
                    "WHERE exchange = 'cryptocom'"
                ).fetchone()
            self.assertEqual(str(fills[0]["fill_qty"]), "0.0004")
            self.assertEqual(str(position["qty"]), "0.0004")

    def test_fill_recovery_is_atomic_and_idempotent(self) -> None:
        with patch.dict(os.environ, self.live_env, clear=True):
            settings = Settings.from_env(self.root)
            database = Database(settings.db_path)
            database.initialize()
            oms = OMS(settings, database, self._adapter(), RiskEngine(settings, database))
            created_at = datetime.now(timezone.utc).isoformat()
            with database.transaction() as connection:
                cursor = connection.execute(
                    "INSERT INTO orders"
                    "(client_order_id, exchange_order_id, exchange, pair,"
                    " side, order_type, qty, status, created_at, updated_at, payload_json)"
                    " VALUES ('atomic-client', 'atomic-order', 'cryptocom',"
                    " 'BTC_USD', 'buy', 'market', '1', 'open', ?, ?, '{}')",
                    (created_at, created_at),
                )
                order_id = cursor.lastrowid
            trade = {
                "trade_id": "atomic-trade",
                "price": "10",
                "quantity": "1",
                "fee": "0.1",
                "fee_currency": "USD",
                "create_time": created_at,
            }
            with patch.object(
                oms, "_apply_fill_position", side_effect=RuntimeError("position failed")
            ):
                with self.assertRaisesRegex(RuntimeError, "position failed"):
                    oms._apply_trades(order_id, "BTC_USD", "buy", [trade])
            with database.connection() as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM fills").fetchone()[0], 0)
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM executions").fetchone()[0], 0)
            oms._apply_trades(order_id, "BTC_USD", "buy", [trade])
            oms._apply_trades(order_id, "BTC_USD", "buy", [trade])
            with self.assertRaisesRegex(AdapterError, "conflicts"):
                oms._apply_trades(
                    order_id, "BTC_USD", "buy",
                    [dict(trade, quantity="2")],
                )
            with database.connection() as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM fills").fetchone()[0], 1)
                self.assertEqual(connection.execute("SELECT qty FROM positions").fetchone()[0], "1")

    def test_live_order_routes_without_readiness_or_risk_caps(self) -> None:
        with patch.dict(os.environ, self.live_env, clear=True):
            settings = Settings.from_env(self.root)
            database = Database(settings.db_path)
            database.initialize()
            oms = OMS(settings, database, self._adapter(), RiskEngine(settings, database))
            oms.autobalancer = Mock()
            with patch.object(oms.adapter, "get_quote", side_effect=AssertionError), \
                 patch.object(oms.adapter, "balances", side_effect=AssertionError), \
                 patch.object(oms.adapter, "positions", side_effect=AssertionError):
                result = oms.submit_order(
                    pair="BTC_USD", side="buy", order_type="market",
                    qty="1", limit_price=None, idempotency_key="unverified",
                )
                oms.submit_order(
                    pair="BTC_USD", side="buy", order_type="market",
                    qty="1", limit_price=None, idempotency_key="unreconciled-again",
                )
            self.assertEqual(result["status"], "pending")
            oms.autobalancer.caps.assert_not_called()
            self.assertEqual(self.server.state["create_count"], 2)
            with self.assertRaisesRegex(RiskRejection, "qty must be positive"):
                oms.submit_order(
                    pair="BTC_USD", side="buy", order_type="market",
                    qty="0", limit_price=None, idempotency_key="invalid",
                )
            self.assertEqual(self.server.state["create_count"], 2)
            with self.assertRaisesRegex(RiskRejection, "reconciliation"):
                oms.flatten_positions()
            self.assertEqual(self.server.state["cancel_all_count"], 0)

    def test_live_filled_order_records_reference_without_quote_read(self) -> None:
        with patch.dict(os.environ, self.live_env, clear=True):
            settings = Settings.from_env(self.root)
            database = Database(settings.db_path)
            database.initialize()
            adapter = self._adapter()
            oms = OMS(settings, database, adapter, RiskEngine(settings, database))
            result = {
                "status": "filled",
                "exchange_order_id": "exchange-order",
                "fill_price": "50000",
                "fill_qty": "0.001",
                "reference_price": "49999",
            }
            with patch.object(adapter, "submit_order", return_value=result), \
                 patch.object(adapter, "get_quote", side_effect=AssertionError):
                order = oms.submit_order(
                    pair="BTC_USD", side="buy", order_type="market",
                    qty="0.001", limit_price=None, idempotency_key="filled",
                )
            self.assertEqual(order["status"], "filled")
            with database.connection() as connection:
                fill = connection.execute(
                    "SELECT reference_price FROM fills"
                ).fetchone()
            self.assertEqual(fill["reference_price"], "49999")

    def test_live_strategy_routes_signal_despite_research_veto(self) -> None:
        with patch.dict(os.environ, self.live_env, clear=True):
            settings = Settings.from_env(self.root)
            database = Database(settings.db_path)
            database.initialize()
            research = ResearchWorker(database, (), (), interval_seconds=60)
            adaptive = AdaptiveEngine(database, research)
            oms = OMS(
                settings, database, self._adapter(),
                RiskEngine(settings, database), adaptive_engine=adaptive,
            )
            self.server.state["ticker"] = {
                "k": "51000", "h": "51000", "l": "49000",
            }
            quote = oms.adapter.get_quote("BTC_USD")
            self.assertEqual(adaptive.score("BTC_USD", quote)["action"], "hold")
            decision = adaptive.score("BTC_USD", quote, ignore_vetoes=True)
            self.assertEqual(decision["action"], "buy")
            self.assertTrue(decision["vetoes_ignored"])
            try:
                oms.start_strategy_loop(
                    pair="BTC_USD", qty="0.001", interval_seconds=1,
                )
                deadline = time.monotonic() + 5
                while self.server.state["create_count"] == 0 and time.monotonic() < deadline:
                    time.sleep(0.05)
            finally:
                oms.stop_strategy_loop()
            self.assertGreater(self.server.state["create_count"], 0)

    @patch.object(
        CryptoComAdapter,
        "permission_status",
        new=lambda self: {"trade_permission": True},
    )
    def test_idempotent_retry_submits_once(self) -> None:
        with patch.dict(os.environ, self.live_env, clear=True):
            settings = Settings.from_env(self.root)
            database = Database(settings.db_path)
            database.initialize()
            database.set_reconciliation_ready(True)
            oms = OMS(
                settings,
                database,
                self._adapter(),
                RiskEngine(settings, database),
            )
            order = {
                "pair": "BTC_USD",
                "side": "buy",
                "order_type": "market",
                "qty": "0.001",
                "limit_price": None,
                "idempotency_key": "controlled-retry",
            }
            first = oms.submit_order(**order)
            second = oms.submit_order(**order)
            self.assertEqual(
                first["client_order_id"],
                second["client_order_id"],
            )
            self.assertEqual(self.server.state["create_count"], 1)

    @patch.object(
        CryptoComAdapter,
        "permission_status",
        new=lambda self: {"trade_permission": True},
    )
    @patch.object(CryptoComAdapter, "clock_timestamp", new=lambda self: time.time())
    def test_uncertain_submission_is_recovered_by_client_id(self) -> None:
        with patch.dict(os.environ, self.live_env, clear=True):
            settings = Settings.from_env(self.root)
            database = Database(settings.db_path)
            database.initialize()
            database.set_reconciliation_ready(True)
            adapter = self._adapter()
            risk = RiskEngine(settings, database)
            oms = OMS(settings, database, adapter, risk)
            order = {
                "pair": "BTC_USD",
                "side": "buy",
                "order_type": "market",
                "qty": "0.001",
                "limit_price": None,
                "idempotency_key": "uncertain-retry",
            }
            with patch.object(adapter, "submit_order", side_effect=AdapterError("timeout")) as submit:
                with self.assertRaisesRegex(AdapterError, "timeout"):
                    oms.submit_order(**order)
                recovered = oms.submit_order(**order)
            self.assertEqual(submit.call_count, 1)
            self.assertEqual(recovered["status"], "pending")
            self.assertFalse(database.reconciliation_ready())
            self.assertEqual(risk._open_order_count(), 1)
            self.server.state["open_orders"] = [{
                "order_id": "exchange-order",
                "status": "ACTIVE",
            }]
            result = oms.reconcile()
            self.assertFalse(result["drift_detected"])
            self.assertTrue(database.reconciliation_ready())
            row = oms._existing_order(recovered["client_order_id"])
            self.assertEqual(row["exchange_order_id"], "exchange-order")
            self.assertEqual(row["status"], "open")

    @patch.object(
        CryptoComAdapter,
        "permission_status",
        new=lambda self: {"trade_permission": True},
    )
    def test_cancel_all_waits_for_confirmation_and_live_flatten_is_blocked(self) -> None:
        with patch.dict(os.environ, self.live_env, clear=True):
            settings = Settings.from_env(self.root)
            database = Database(settings.db_path)
            database.initialize()
            database.set_reconciliation_ready(True)
            oms = OMS(
                settings,
                database,
                self._adapter(),
                RiskEngine(settings, database),
            )
            created_at = "2026-12-25T00:00:00+00:00"
            with database.transaction() as connection:
                connection.execute(
                    "INSERT INTO orders"
                    "(client_order_id, exchange_order_id, exchange, pair,"
                    " side, order_type, qty, status, created_at,"
                    " updated_at, payload_json) VALUES"
                    " (?, ?, 'cryptocom', 'BTC_USD', 'buy', 'market',"
                    " '0.001', 'open', ?, ?, '{}')",
                    (
                        "cancel-client-order",
                        "cancel-exchange-order",
                        created_at,
                        created_at,
                    ),
                )
            self.server.state["open_orders"] = [{
                "order_id": "cancel-exchange-order",
                "status": "ACTIVE",
            }]
            cancel_result = oms.cancel_all_open_orders()
            self.assertEqual(cancel_result["status"], "pending")
            with database.connection() as connection:
                status = connection.execute(
                    "SELECT status FROM orders "
                    "WHERE client_order_id = 'cancel-client-order'"
                ).fetchone()["status"]
            self.assertEqual(status, "open")
            self.assertFalse(database.reconciliation_ready())

            self.server.state["balances"] = {
                "USD": {"available": "10000", "held": "0"},
                "BTC": {"available": "0.01", "held": "0"},
            }
            self.server.state["positions"] = [{
                "instrument_name": "BTC_USD",
                "quantity": "0.01",
            }]
            database.set_reconciliation_ready(True)
            with self.assertRaisesRegex(RiskRejection, "not supported"):
                oms.flatten_positions()
            self.assertEqual(self.server.state["create_count"], 0)
            self.assertEqual(self.server.state["cancel_all_count"], 1)

    @patch.object(
        CryptoComAdapter,
        "permission_status",
        new=lambda self: {"trade_permission": True},
    )
    def test_strategy_loop_executes_deterministic_rule(self) -> None:
        with patch.dict(os.environ, self.live_env, clear=True):
            settings = Settings.from_env(self.root)
            database = Database(settings.db_path)
            database.initialize()
            database.set_reconciliation_ready(True)
            oms = OMS(
                settings,
                database,
                self._adapter(),
                RiskEngine(settings, database),
            )
            self.server.state["ticker"] = {
                "k": "49000",
                "h": "51000",
                "l": "49000",
            }
            oms.start_strategy_loop(
                pair="BTC_USD",
                qty="0.001",
                interval_seconds=1,
                threshold_bps=50,
            )
            deadline = time.time() + 2
            while (
                self.server.state["create_count"] == 0
                and time.time() < deadline
            ):
                time.sleep(0.02)
            status = oms.stop_strategy_loop()
            self.assertEqual(status["running"], False)
            self.assertGreaterEqual(
                self.server.state["create_count"], 1
            )

    def test_walk_forward_records_weights_and_rollback(self) -> None:
        with patch.dict(os.environ, self.live_env, clear=True):
            settings = Settings.from_env(self.root)
            database = Database(settings.db_path)
            database.initialize()
            worker = ResearchWorker(database, (), ())
            adaptive = AdaptiveEngine(database, worker)
            empty = adaptive.run_walk_forward()
            self.assertEqual(empty["status"], "no_fills")

            created_at = "2026-12-25T00:00:00+00:00"
            with database.transaction() as connection:
                cursor = connection.execute(
                    "INSERT INTO orders"
                    "(client_order_id, exchange_order_id, exchange, pair,"
                    " side, order_type, qty, status, created_at,"
                    " updated_at, payload_json) VALUES"
                    " ('walk-client', 'walk-exchange', 'cryptocom',"
                    " 'BTC_USD', 'buy', 'market', '0.001', 'filled',"
                    " ?, ?, '{}')",
                    (created_at, created_at),
                )
                connection.execute(
                    "INSERT INTO fills"
                    "(order_id, fill_price, fill_qty, fee, fee_asset,"
                    " reference_price, slippage_bps, execution_timestamp)"
                    " VALUES (?, '50000', '0.001', '0', 'USD',"
                    " '50000', '0', ?)",
                    (cursor.lastrowid, created_at),
                )
            result = adaptive.run_walk_forward()
            self.assertIn("before", result)
            self.assertIn("after", result)
            self.assertIn("rollback", result)

    def test_autobalancer_ramp_down_and_floor_lock(self) -> None:
        with patch.dict(os.environ, self.live_env, clear=True):
            settings = Settings.from_env(self.root)
            database = Database(settings.db_path)
            database.initialize()
            streams = StreamStore(database)
            worker = ResearchWorker(database, (), ())
            balancer = Autobalancer(
                database,
                worker,
                streams,
                hard_max_notional=Decimal("100"),
                hard_max_position=Decimal("100"),
                hard_max_open_orders=3,
                sustained_windows=1,
            )
            positive = {
                "rolling_pnl": 10,
                "win_rate": 0.8,
                "expectancy": 0.01,
                "profit_giveback": 0,
                "rolling_drawdown": 0,
                "consecutive_losses": 0,
                "clean_reconciliation": True,
                "fresh_external_data": True,
                "drift_detected": False,
            }
            status = balancer.evaluate(**positive)
            self.assertEqual(status["score"], 0.08)
            status = balancer.evaluate(
                **dict(positive, profit_giveback=0.02)
            )
            self.assertEqual(status["score"], 0.0)
            self.assertEqual(
                status["caps"]["allowed_order_types"], ["market"]
            )
            balancer.evaluate(**positive)
            balancer.lock_conservative()
            self.assertEqual(balancer.status()["score"], 0.0)

    def test_autobalancer_drawdown_snapback_to_floor(self) -> None:
        with patch.dict(os.environ, self.live_env, clear=True):
            settings = Settings.from_env(self.root)
            database = Database(settings.db_path)
            database.initialize()
            streams = StreamStore(database)
            worker = ResearchWorker(database, (), ())
            balancer = Autobalancer(
                database,
                worker,
                streams,
                hard_max_notional=Decimal("100"),
                hard_max_position=Decimal("100"),
                hard_max_open_orders=3,
                sustained_windows=1,
            )
            balancer.evaluate(
                rolling_pnl=10,
                win_rate=0.8,
                expectancy=0.01,
                profit_giveback=0,
                rolling_drawdown=0,
                consecutive_losses=0,
                clean_reconciliation=True,
                fresh_external_data=True,
                drift_detected=False,
            )
            self.assertEqual(balancer.status()["score"], 0.08)
            snapped = balancer.evaluate(
                rolling_pnl=10,
                win_rate=0.8,
                expectancy=0.01,
                profit_giveback=0,
                rolling_drawdown=0.03,
                consecutive_losses=0,
                clean_reconciliation=True,
                fresh_external_data=True,
                drift_detected=False,
            )
            self.assertEqual(snapped["score"], 0.0)

    def test_profit_vault_skim_exclusion_and_approval(self) -> None:
        with patch.dict(os.environ, self.live_env, clear=True):
            settings = Settings.from_env(self.root)
            database = Database(settings.db_path)
            database.initialize()
            streams = StreamStore(database)
            vault = ProfitVault(
                database,
                streams,
                thresholds=("100", "250"),
                skim_percentages=("0.10", "0.15"),
            )
            vault.evaluate(Decimal("260"))
            status = vault.status()
            self.assertEqual(
                Decimal(status["locked_balance"]), Decimal("32.5")
            )
            self.assertEqual(len(status["pending_milestones"]), 2)

            active = vault.active_balances({
                "USD": {"available": "1000", "held": "0"}
            })
            self.assertEqual(
                Decimal(active["USD"]["available"]), Decimal("967.5")
            )

            approved = vault.approve(
                "100",
                actor="operator",
                reason="approve test",
            )
            self.assertEqual(
                Decimal(approved["locked_balance"]), Decimal("22.5")
            )
            self.assertEqual(
                Decimal(approved["approved_reinvested"]), Decimal("10")
            )
            rejected = vault.reject(
                "250",
                actor="operator",
                reason="reject test",
            )
            self.assertEqual(
                Decimal(rejected["locked_balance"]), Decimal("22.5")
            )
            self.assertEqual(
                Decimal(rejected["pending_amount"]), Decimal("0")
            )

    def test_profit_vault_reject_keeps_locked_reserve(self) -> None:
        with patch.dict(os.environ, self.live_env, clear=True):
            settings = Settings.from_env(self.root)
            database = Database(settings.db_path)
            database.initialize()
            streams = StreamStore(database)
            vault = ProfitVault(
                database,
                streams,
                thresholds=("100",),
                skim_percentages=("0.10",),
            )
            vault.evaluate(Decimal("100"))
            status = vault.reject(
                "100",
                actor="operator",
                reason="keep reserve",
            )
            self.assertEqual(
                Decimal(status["locked_balance"]), Decimal("10")
            )
            self.assertEqual(
                Decimal(status["pending_amount"]), Decimal("0")
            )
            self.assertEqual(status["approved_reinvested"], "0")

    def test_autobalancer_stale_data_dampens_and_stream_filters(
        self,
    ) -> None:
        with patch.dict(os.environ, self.live_env, clear=True):
            settings = Settings.from_env(self.root)
            database = Database(settings.db_path)
            database.initialize()
            streams = StreamStore(database)
            worker = ResearchWorker(database, (), ())
            balancer = Autobalancer(
                database,
                worker,
                streams,
                hard_max_notional=Decimal("100"),
                hard_max_position=Decimal("100"),
                hard_max_open_orders=3,
                sustained_windows=1,
            )
            balancer.evaluate(
                rolling_pnl=10,
                win_rate=0.8,
                expectancy=0.01,
                profit_giveback=0,
                rolling_drawdown=0,
                consecutive_losses=0,
                clean_reconciliation=True,
                fresh_external_data=False,
                drift_detected=False,
            )
            self.assertEqual(balancer.status()["score"], 0.0)
            streams.emit(
                "findings",
                source="test-source",
                severity="info",
                status="ingested",
            )
            streams.emit(
                "diagnostics",
                source="test-source",
                severity="error",
                status="retry",
            )
            findings = streams.query(
                "findings",
                source="test-source",
                severity="info",
            )
            diagnostics = streams.query(
                "diagnostics",
                severity="error",
            )
            self.assertEqual(len(findings["rows"]), 1)
            self.assertEqual(len(diagnostics["rows"]), 1)
            streams.set_paused("findings", True)
            streams.emit(
                "findings",
                source="test-source",
                status="paused_item",
            )
            self.assertEqual(
                len(streams.query("findings")["rows"]), 1
            )

    def test_dashboard_control_endpoints_and_readiness(self) -> None:
        with patch.dict(os.environ, self.live_env, clear=True):
            settings = Settings.from_env(self.root)
            settings = replace(
                settings,
                cryptocom_base_url=self.server.base_url,
            )
            app, _ = build_hub(settings)
            database = app.extensions["cryptocom_database"]
            database.set_reconciliation_ready(True)
            client = app.test_client()

            readiness = client.get("/api/readiness")
            self.assertEqual(readiness.status_code, 200)
            self.assertTrue(
                readiness.get_json()["endpoint_handshake"]
            )
            self.assertTrue(
                readiness.get_json()["live_routing_armed"]
            )
            research = client.get("/api/research")
            self.assertEqual(research.status_code, 200)
            self.assertIn("market_sessions", research.get_json())
            adaptive = client.get("/api/adaptive")
            self.assertEqual(adaptive.status_code, 200)
            self.assertIn("weights", adaptive.get_json())
            explainability = client.get("/api/explainability")
            self.assertEqual(explainability.status_code, 200)
            self.assertIn("rows", explainability.get_json())
            capabilities = client.get("/api/capabilities")
            self.assertEqual(capabilities.status_code, 200)
            classes = capabilities.get_json()["asset_classes"]
            self.assertTrue(classes["spot_crypto"]["supported"])
            self.assertFalse(classes["us_equity"]["supported"])
            autobalance = client.get("/api/autobalance")
            self.assertEqual(autobalance.status_code, 200)
            self.assertEqual(autobalance.get_json()["score"], 0.0)
            stream = client.get(
                "/api/streams?stream=diagnostics&severity=error"
            )
            self.assertEqual(stream.status_code, 200)
            self.assertIn("rows", stream.get_json())
            locked = client.post(
                "/api/actions/lock-conservative",
                json={"reason": "control test"},
            )
            self.assertEqual(locked.status_code, 200)
            vault = client.get("/api/vault")
            self.assertEqual(vault.status_code, 200)
            self.assertIn("locked_balance", vault.get_json())

            self.server.state["open_orders"] = [{
                "order_id": "control-open",
                "status": "ACTIVE",
            }]
            cancelled = client.post(
                "/api/actions/cancel-all",
                json={"reason": "control test"},
            )
            self.assertEqual(cancelled.status_code, 200)
            self.assertEqual(
                self.server.state["cancel_all_count"], 1
            )

            self.server.state["balances"] = {
                "USD": {"available": "10000", "held": "0"},
                "BTC": {"available": "0.01", "held": "0"},
            }
            self.server.state["positions"] = [{
                "instrument_name": "BTC_USD",
                "quantity": "0.01",
            }]
            flattened = client.post(
                "/api/actions/flatten",
                json={"reason": "control test"},
            )
            self.assertEqual(flattened.status_code, 409)

            self.server.state["ticker"] = {
                "k": "49000",
                "h": "51000",
                "l": "49000",
            }
            started = client.post(
                "/api/actions/start-strategy",
                json={
                    "reason": "control test",
                    "pair": "BTC_USD",
                    "qty": "0.001",
                    "interval_seconds": 1,
                    "threshold_bps": 50,
                },
            )
            self.assertEqual(started.status_code, 200)
            stopped = client.post(
                "/api/actions/stop-strategy",
                json={"reason": "control test"},
            )
            self.assertEqual(stopped.status_code, 200)
