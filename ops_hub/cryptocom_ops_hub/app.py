from pathlib import Path
from decimal import Decimal
from datetime import datetime, timezone
from dataclasses import replace
from threading import Lock
from typing import Any
import json
import time

from flask import Flask, jsonify, render_template, request

from .adapters import AdapterError, PaperAdapter, CryptoComAdapter
from .auth import RemoteAuth
from .adaptive import AdaptiveEngine
from .autobalancer import Autobalancer
from .config import Settings
from .db import Database
from .oms import IdempotencyConflict, OMS
from .risk import RiskEngine, RiskRejection
from .snapshots import SnapshotService
from .research import ResearchWorker
from .streams import StreamStore
from .vault import ProfitVault
from .live_activity import LiveActivityBuffer
from .workers import HostLoadGuard, WorkerPoolManager


def _json_error(message: str, status: int):
    return jsonify({"status": "error", "message": message}), status


def create_app(
    settings: Settings,
    database: Database,
    oms: OMS,
    snapshot: SnapshotService,
    research: ResearchWorker | None = None,
    adaptive: AdaptiveEngine | None = None,
    autobalancer: Autobalancer | None = None,
    streams: StreamStore | None = None,
    vault: ProfitVault | None = None,
    auth: RemoteAuth | None = None,
    worker_pool: WorkerPoolManager | None = None,
    live_activity: LiveActivityBuffer | None = None,
) -> Flask:
    app = Flask(__name__, template_folder="templates")
    app.config["JSON_SORT_KEYS"] = True
    readiness_lock = Lock()
    readiness_cache: dict[str, Any] = {}
    if auth is not None:
        auth.configure_flask(app)
        app.before_request(auth.before_request)

    @app.post("/api/auth/session")
    def auth_session_login():
        if auth is None:
            return _json_error("remote auth is not configured", 409)
        return auth.login()

    @app.get("/api/auth/session")
    def auth_session_status():
        if auth is None:
            return jsonify({"status": "ok", "role": "operator"})
        return auth.session_status()

    @app.post("/api/auth/logout")
    def auth_logout():
        if auth is None:
            return jsonify({"status": "ok"})
        return auth.logout()

    @app.get("/api/health")
    def health():
        return jsonify(
            {
                "status": "ok",
                "mode": database.execution_mode(),
                "host": settings.host,
                "paper_armed": database.paper_armed(),
                "db": str(settings.db_path),
            }
        )

    @app.get("/api/ping")
    def ping():
        return jsonify({
            "status": "ok",
            "mode": database.execution_mode(),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })

    @app.get("/api/live-activity")
    def live_activity_status():
        if live_activity is None:
            return jsonify({"status": "not_configured", "events": []})
        try:
            limit = min(
                max(int(request.args.get("limit", "100")), 1),
                500,
            )
        except ValueError:
            return _json_error("limit must be an integer", 400)
        return jsonify(live_activity.snapshot(limit))

    @app.get("/api/live-system-monitor")
    def live_system_monitor_status():
        with readiness_lock:
            readiness_payload = dict(readiness_cache)
        research_payload: dict[str, Any] = (
            research.status() if research is not None else
            {"enabled": False, "running": False, "phase": "not_configured",
             "interval_seconds": None, "next_run_at": None, "sources": []}
        )
        if research is not None:
            known_sources = {
                row["source_key"] for row in research_payload["sources"]
            }
            for source in research.sources:
                if source.key not in known_sources:
                    research_payload["sources"].append({
                        "source_key": source.key,
                        "url": source.url,
                        "category": source.category,
                        "last_status": "not_checked",
                        "last_success_at": None,
                    })
        activity_payload: dict[str, Any] = (
            live_activity.snapshot(200)
            if live_activity is not None
            else {"status": "not_configured", "active": None,
                  "active_tasks": [], "events": []}
        )
        with database.connection() as connection:
            risk_rows = [
                dict(row)
                for row in connection.execute(
                    "SELECT event_type, severity, reason, "
                    "created_at FROM risk_events "
                    "ORDER BY id DESC LIMIT 20"
                ).fetchall()
            ]
            auth_rows = [
                dict(row)
                for row in connection.execute(
                    "SELECT action, reason, payload_json, "
                    "created_at FROM audit_log "
                    "WHERE action = 'remote_auth_failure' "
                    "ORDER BY id DESC LIMIT 20"
                ).fetchall()
            ]
            stream_rows = [
                dict(row)
                for row in connection.execute(
                    "SELECT stream, severity, source, status, payload_json,"
                    " created_at FROM stream_events "
                    "ORDER BY id DESC LIMIT 100"
                ).fetchall()
            ]
        timeline = list(activity_payload["events"])
        for row in stream_rows:
            try:
                payload = json.loads(row["payload_json"])
            except json.JSONDecodeError:
                payload = {"message": "invalid recorded event payload"}
            if not isinstance(payload, dict):
                payload = {"message": "invalid recorded event payload"}
            details = ", ".join(
                f"{key}={payload[key]}"
                for key in (
                    "message", "reason", "url", "category", "before",
                    "after", "exit_code", "uptime_seconds",
                    "backoff_seconds",
                )
                if key in payload
            )
            timeline.append({
                "timestamp": row["created_at"],
                "worker": row["source"] or row["stream"],
                "stage": row["status"],
                "task": row["stream"],
                "severity": row["severity"],
                "result": details or row["status"],
            })
        for row in risk_rows:
            timeline.append({
                "timestamp": row["created_at"], "worker": "risk",
                "stage": row["event_type"], "severity": row["severity"],
                "result": row["reason"],
            })
        for row in auth_rows:
            try:
                details = json.loads(row.pop("payload_json"))
            except json.JSONDecodeError:
                details = {}
            path = details.get("path", "") if isinstance(details, dict) else ""
            timeline.append({
                "timestamp": row["created_at"], "worker": "security",
                "stage": row["action"], "severity": "warning",
                "result": f"{row['reason']} ({path})" if path else row["reason"],
            })
        timeline.sort(
            key=lambda event: str(event.get("timestamp", "")).replace(" ", "T"),
            reverse=True,
        )
        next_run_at = research_payload.get("next_run_at")
        countdown = None
        if isinstance(next_run_at, str):
            countdown = max(
                0,
                int((datetime.fromisoformat(next_run_at)
                     - datetime.now(timezone.utc)).total_seconds() + 0.999),
            )
        return jsonify({
            "status": "ok",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "research": research_payload,
            "security": {
                "auth": {"role": auth.role() if auth is not None else "local",
                         "enabled": bool(auth and auth.enabled)},
                "credentials_loaded": bool(
                    settings.cryptocom_api_key and settings.cryptocom_api_secret
                ),
                "api_connected": readiness_payload.get("api_connected"),
                "read_only_key": readiness_payload.get("read_only_key"),
                "trade_permission": readiness_payload.get("trade_permission"),
                "permission_error": readiness_payload.get("permission_error"),
                "checked_at": readiness_payload.get("checked_at"),
                "check_latency_ms": readiness_payload.get("check_latency_ms"),
                "recent_rejections": risk_rows,
                "recent_auth_failures": auth_rows,
            },
            "diagnostics": {
                "mode": database.execution_mode(),
                "host": settings.host,
                "reconciliation_ready": database.reconciliation_ready(),
                "endpoint_error": readiness_payload.get("endpoint_error"),
                "live_routing_locked":
                    readiness_payload.get("live_routing_locked"),
                "worker_pool":
                    worker_pool.status()
                    if worker_pool is not None
                    else None,
            },
            "repairs": [
                event for event in timeline
                if any(
                    term in (
                        str(event.get("stage", "")) + " "
                        + str(event.get("task", "")) + " "
                        + str(event.get("result", ""))
                    ).lower()
                    for term in (
                        "retry", "reconnect", "recover", "fallback",
                        "refresh", "restart", "repair", "cache", "service_exit",
                    )
                )
            ][:20],
            "heartbeat": {
                "status": research_payload.get("phase"),
                "countdown_seconds": countdown,
                "interval_seconds": research_payload.get("interval_seconds"),
            },
            "activity": activity_payload,
            "timeline": timeline[:200],
        })

    @app.get("/api/state")
    def state():
        return jsonify(oms.state())

    @app.get("/api/recon")
    def recon():
        try:
            return jsonify(oms.reconcile())
        except AdapterError as error:
            return _json_error(str(error), 503)

    @app.get("/api/readiness")
    def readiness():
        started = time.monotonic()
        result = oms.readiness()
        with readiness_lock:
            readiness_cache.clear()
            readiness_cache.update(result)
            readiness_cache["checked_at"] = datetime.now(timezone.utc).isoformat()
            readiness_cache["check_latency_ms"] = round(
                (time.monotonic() - started) * 1000, 1
            )
        return jsonify(result)

    @app.get("/api/strategy")
    def strategy_status():
        return jsonify(oms.strategy_status())

    @app.get("/api/research")
    def research_status():
        latest = request.args.get("latest", "false").lower()
        if latest not in {"true", "false"}:
            return _json_error("latest must be true or false", 400)
        if research is None:
            return jsonify({"status": "not_configured", "rows": []})
        payload = research.status()
        payload.update(research.snapshot(latest_per_source=latest == "true"))
        return jsonify(payload)

    @app.get("/api/explainability")
    def explainability():
        try:
            limit = min(max(int(request.args.get("limit", "100")), 1), 500)
        except ValueError:
            return _json_error("limit must be an integer", 400)
        return jsonify(oms.decision_explainability(limit))

    @app.get("/api/adaptive")
    def adaptive_status():
        if adaptive is None:
            return jsonify({"status": "not_configured"})
        return jsonify(adaptive.status())

    @app.get("/api/autobalance")
    def autobalance_status():
        if autobalancer is None:
            return jsonify({"status": "not_configured"})
        return jsonify(autobalancer.status())

    @app.get("/api/vault")
    def vault_status():
        if vault is None:
            return jsonify({"status": "not_configured"})
        return jsonify(vault.status())

    @app.get("/api/funds")
    def funds_overview():
        currency = request.args.get("currency", "BTC").strip().upper()
        network = request.args.get("network", "BTC").strip()
        try:
            return jsonify(
                oms.funds_overview(
                    currency=currency,
                    network=network,
                )
            )
        except AdapterError as error:
            return _json_error(str(error), 503)

    @app.get("/api/streams")
    def stream_status():
        if streams is None:
            return jsonify({"streams": {}})
        stream = request.args.get("stream", "diagnostics")
        try:
            limit = min(max(int(request.args.get("limit", "100")), 1), 500)
        except ValueError:
            return _json_error("limit must be an integer", 400)
        try:
            return jsonify(
                streams.query(
                    stream,
                    limit=limit,
                    source=request.args.get("source", ""),
                    severity=request.args.get("severity", ""),
                )
            )
        except ValueError as error:
            return _json_error(str(error), 400)

    @app.get("/api/capabilities")
    def capabilities():
        return jsonify(oms.capabilities())

    @app.get("/api/workers")
    def workers_status():
        if worker_pool is None:
            return jsonify({"status": "not_configured"})
        return jsonify(worker_pool.status())

    @app.get("/api/logs")
    def logs():
        try:
            limit = min(max(int(request.args.get("limit", "100")), 1), 500)
        except ValueError:
            return _json_error("limit must be an integer", 400)
        with database.connection() as connection:
            risk = [
                dict(row)
                for row in connection.execute(
                    "SELECT id, event_type, severity, reason, payload_json,"
                    " created_at FROM risk_events "
                    "ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            ]
            audit = [
                dict(row)
                for row in connection.execute(
                    "SELECT id, action, actor, reason, payload_json,"
                    " created_at FROM audit_log "
                    "ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            ]
        return jsonify({"risk_events": risk, "audit_log": audit})

    @app.post("/api/actions/<action>")
    def action(action: str):
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return _json_error("a JSON object is required", 400)
        reason = payload.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            return _json_error("reason is required", 400)
        actor = payload.get("actor", "operator")
        if not isinstance(actor, str) or not actor.strip():
            return _json_error("actor must be a non-empty string", 400)
        if auth is not None and auth.enabled:
            actor = auth.actor()
            if not auth.require_confirmation(action, payload):
                return _json_error(
                    "high-risk action requires confirmation",
                    409,
                )
            database.audit(
                "remote_operator_action",
                actor,
                reason.strip(),
                {
                    "action": action,
                    "role": auth.role(),
                    "confirmation": payload.get("confirmation"),
                },
            )

        if action == "arm-paper":
            if database.execution_mode() != "paper":
                return _json_error("paper arm is only valid in paper mode", 409)
            database.set_paper_armed(True, actor)
            return jsonify({"status": "armed", "paper_armed": True})
        if action == "disarm-paper":
            database.set_paper_armed(False, actor)
            return jsonify({"status": "disarmed", "paper_armed": False})
        if action == "snapshot":
            paths = snapshot.run_once()
            database.audit(
                "snapshot",
                actor,
                reason,
                {"paths": paths},
            )
            return jsonify({"status": "ok", "paths": paths})
        if action == "cancel-all":
            try:
                result = oms.cancel_all_open_orders()
            except AdapterError as error:
                status = 409 if "OBSERVE" in str(error) else 503
                return _json_error(str(error), status)
            return jsonify(result)
        if action == "flatten":
            try:
                result = oms.flatten_positions()
            except (RiskRejection, AdapterError) as error:
                return _json_error(str(error), 409)
            return jsonify(result)
        if action == "start-strategy":
            try:
                result = oms.start_strategy_loop(
                    pair=str(payload.get("pair", "BTC_USD")),
                    qty=str(payload.get("qty", "0.001")),
                    interval_seconds=float(
                        payload.get("interval_seconds", 60)
                    ),
                    threshold_bps=float(
                        payload.get("threshold_bps", 50)
                    ),
                )
            except (ValueError, TypeError) as error:
                return _json_error(str(error), 400)
            return jsonify(result)
        if action == "stop-strategy":
            return jsonify(oms.stop_strategy_loop())
        if action == "run-walk-forward":
            try:
                return jsonify(oms.run_walk_forward())
            except RuntimeError as error:
                return _json_error(str(error), 409)
        if action == "lock-conservative":
            if autobalancer is None:
                return _json_error("autobalancer is not configured", 409)
            return jsonify(autobalancer.lock_conservative())
        if action == "reset-autobalance":
            if autobalancer is None:
                return _json_error("autobalancer is not configured", 409)
            return jsonify(autobalancer.reset_to_floor())
        if action == "activate-live":
            try:
                result = oms.activate_live(
                    actor=actor,
                    reason=reason.strip(),
                )
            except (RiskRejection, AdapterError) as error:
                return _json_error(str(error), 409)
            return jsonify(result)
        if action == "drop-observe":
            result = oms.drop_to_observe(
                actor=actor,
                reason=reason.strip(),
            )
            return jsonify(result)
        if action == "approve-vault":
            if vault is None:
                return _json_error("profit vault is not configured", 409)
            milestone = str(payload.get("milestone", ""))
            if not milestone:
                return _json_error("milestone is required", 400)
            try:
                return jsonify(
                    vault.approve(
                        milestone,
                        actor=actor,
                        reason=reason.strip(),
                    )
                )
            except ValueError as error:
                return _json_error(str(error), 409)
        if action == "reject-vault":
            if vault is None:
                return _json_error("profit vault is not configured", 409)
            milestone = str(payload.get("milestone", ""))
            if not milestone:
                return _json_error("milestone is required", 400)
            try:
                return jsonify(
                    vault.reject(
                        milestone,
                        actor=actor,
                        reason=reason.strip(),
                    )
                )
            except ValueError as error:
                return _json_error(str(error), 409)
        if action == "pause-stream":
            if streams is None:
                return _json_error("streams are not configured", 409)
            stream = str(payload.get("stream", ""))
            try:
                streams.set_paused(stream, True)
            except ValueError as error:
                return _json_error(str(error), 400)
            return jsonify({"status": "paused", "stream": stream})
        if action == "resume-stream":
            if streams is None:
                return _json_error("streams are not configured", 409)
            stream = str(payload.get("stream", ""))
            try:
                streams.set_paused(stream, False)
            except ValueError as error:
                return _json_error(str(error), 400)
            return jsonify({"status": "resumed", "stream": stream})
        return _json_error("unknown operator action", 404)

    @app.post("/api/orders")
    def submit_order():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return _json_error("a JSON object is required", 400)
        if auth is not None and auth.enabled:
            if not auth.require_confirmation("submit-order", payload):
                return _json_error(
                    "high-risk action requires confirmation",
                    409,
                )
        required = ("pair", "side", "order_type", "qty", "idempotency_key")
        missing = [field for field in required if field not in payload]
        if missing:
            return _json_error(
                f"missing fields: {', '.join(missing)}", 400
            )
        try:
            result = oms.submit_order(
                pair=str(payload["pair"]),
                side=str(payload["side"]),
                order_type=str(payload["order_type"]),
                qty=str(payload["qty"]),
                limit_price=(
                    str(payload["limit_price"])
                    if payload.get("limit_price") is not None
                    else None
                ),
                idempotency_key=str(payload["idempotency_key"]),
                asset_class=str(
                    payload.get("asset_class", "spot_crypto")
                ),
            )
        except (RiskRejection, IdempotencyConflict, AdapterError) as error:
            return _json_error(str(error), 409)
        return jsonify(result), 201

    @app.post("/api/market/quote")
    def set_quote():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return _json_error("a JSON object is required", 400)
        if "pair" not in payload or "price" not in payload:
            return _json_error("pair and price are required", 400)
        try:
            oms.set_quote(str(payload["pair"]), str(payload["price"]))
        except AdapterError as error:
            return _json_error(str(error), 409)
        return jsonify({"status": "ok"})

    @app.post("/api/market/tick")
    def ingest_tick():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return _json_error("a JSON object is required", 400)
        required = ("pair", "price", "volume", "timestamp")
        missing = [field for field in required if field not in payload]
        if missing:
            return _json_error(
                f"missing fields: {', '.join(missing)}", 400
            )
        try:
            oms.ingest_tick(
                pair=str(payload["pair"]),
                price=str(payload["price"]),
                volume=str(payload["volume"]),
                timestamp=str(payload["timestamp"]),
            )
        except AdapterError as error:
            return _json_error(str(error), 409)
        return jsonify({"status": "ok"})

    @app.post("/api/market/bar")
    def ingest_bar():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return _json_error("a JSON object is required", 400)
        required = (
            "pair",
            "timestamp",
            "open",
            "high",
            "low",
            "close",
            "volume",
        )
        missing = [field for field in required if field not in payload]
        if missing:
            return _json_error(
                f"missing fields: {', '.join(missing)}", 400
            )
        try:
            oms.ingest_bar(
                pair=str(payload["pair"]),
                timestamp=str(payload["timestamp"]),
                open_price=str(payload["open"]),
                high_price=str(payload["high"]),
                low_price=str(payload["low"]),
                close_price=str(payload["close"]),
                volume=str(payload["volume"]),
            )
        except AdapterError as error:
            return _json_error(str(error), 409)
        return jsonify({"status": "ok"})

    @app.get("/")
    def diagnostics():
        return render_template("diagnostics.html")

    return app


def build_hub(settings: Settings) -> tuple[Flask, SnapshotService]:
    database = Database(settings.db_path)
    database.initialize()
    database.set_reconciliation_ready(False)
    persisted_mode = database.ensure_execution_mode(settings.mode)
    settings = replace(settings, mode=persisted_mode)
    database.record_config_snapshot(
        settings.startup_hash(),
        settings.mode,
        settings.as_snapshot(),
    )
    live_activity = LiveActivityBuffer(capacity=500)
    if settings.mode == "paper":
        public_quote_provider = CryptoComAdapter(
            settings.cryptocom_base_url,
            "",
            "",
            False,
            execution_mode="observe",
            live_activity=live_activity,
        )
        adapter = PaperAdapter(
            slippage_bps=settings.paper_slippage_bps,
            fee_bps=settings.paper_fee_bps,
            latency_seconds=settings.paper_latency_seconds,
            quote_provider=public_quote_provider,
        )
    else:
        adapter = CryptoComAdapter(
            settings.cryptocom_base_url,
            settings.cryptocom_api_key,
            settings.cryptocom_api_secret,
            settings.live_endpoint_verified,
            execution_mode=settings.mode,
            live_activity=live_activity,
        )
    risk_engine = RiskEngine(settings, database)
    streams = StreamStore(database)
    load_guard = HostLoadGuard(
        enabled=settings.host_load_guard_enabled,
        cpu_threshold=settings.host_cpu_threshold,
        memory_threshold=settings.host_memory_threshold,
        temp_threshold=settings.host_temp_threshold,
        research_floor=settings.research_concurrency_floor,
        research_ceiling=settings.research_concurrency_ceiling,
    )
    worker_pool = WorkerPoolManager(
        worker_cap=settings.worker_cap,
        research_workers=settings.research_workers,
        feature_workers=settings.feature_workers,
        autobalance_workers=settings.autobalance_workers,
        oms_workers=settings.oms_workers,
        cpu_affinity=settings.cpu_affinity,
        process_priority=settings.process_priority,
        load_guard=load_guard,
        live_activity=live_activity,
    )
    auth = RemoteAuth(
        database,
        enabled=settings.remote_auth_enabled,
        read_token=settings.remote_read_token,
        operator_token=settings.remote_operator_token,
        session_secret=(
            settings.remote_session_secret
            or "local-cryptocom-ops-hub"
        ),
        session_ttl_seconds=settings.remote_session_ttl_seconds,
    )
    research = ResearchWorker(
        database,
        settings.research_sources,
        settings.research_domains,
        interval_seconds=settings.research_interval_seconds,
        timeout_seconds=settings.research_timeout_seconds,
        stale_seconds=settings.research_stale_seconds,
        enabled=settings.research_enabled,
        streams=streams,
        worker_pool=worker_pool,
        live_activity=live_activity,
        load_guard=load_guard,
    )
    adaptive = AdaptiveEngine(
        database,
        research,
        streams=streams,
        worker_pool=worker_pool,
        live_activity=live_activity,
    )
    autobalancer = Autobalancer(
        database,
        research,
        streams,
        hard_max_notional=Decimal(settings.max_notional_per_order),
        hard_max_position=Decimal(
            settings.max_notional_per_order
        ) * Decimal("10"),
        hard_max_open_orders=settings.max_open_orders,
        worker_pool=worker_pool,
        live_activity=live_activity,
    )
    vault = ProfitVault(
        database,
        streams,
        thresholds=settings.profit_vault_thresholds,
        skim_percentages=settings.profit_vault_skim_percentages,
        enabled=settings.profit_vault_enabled,
        interval_seconds=settings.profit_vault_interval_seconds,
    )
    oms = OMS(
        settings,
        database,
        adapter,
        risk_engine,
        adaptive_engine=adaptive,
        autobalancer=autobalancer,
        streams=streams,
        vault=vault,
        worker_pool=worker_pool,
        live_activity=live_activity,
    )
    snapshot = SnapshotService(database, settings.snapshot_dir)
    app = create_app(
        settings,
        database,
        oms,
        snapshot,
        research=research,
        adaptive=adaptive,
        autobalancer=autobalancer,
        streams=streams,
        vault=vault,
        auth=auth,
        worker_pool=worker_pool,
        live_activity=live_activity,
    )
    app.extensions["cryptocom_database"] = database
    app.extensions["cryptocom_oms"] = oms
    app.extensions["cryptocom_snapshot"] = snapshot
    app.extensions["cryptocom_research"] = research
    app.extensions["cryptocom_adaptive"] = adaptive
    app.extensions["cryptocom_autobalancer"] = autobalancer
    app.extensions["cryptocom_streams"] = streams
    app.extensions["cryptocom_vault"] = vault
    app.extensions["cryptocom_auth"] = auth
    app.extensions["cryptocom_worker_pool"] = worker_pool
    app.extensions["cryptocom_live_activity"] = live_activity
    return app, snapshot
