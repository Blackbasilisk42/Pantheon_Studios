from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event, Thread
from urllib.parse import urlparse
from zoneinfo import ZoneInfo
import hashlib
import json
import sqlite3
import time

import requests

from .db import Database
from .streams import StreamStore
from .workers import HostLoadGuard, WorkerPoolManager
from .live_activity import LiveActivityBuffer


class ResearchError(RuntimeError):
    pass


@dataclass(frozen=True)
class ResearchSource:
    key: str
    url: str
    category: str
    asset_class: str
    market_session: str
    freshness_seconds: int


class ResearchWorker:
    def __init__(
        self,
        database: Database,
        sources: tuple[ResearchSource, ...],
        allow_domains: tuple[str, ...],
        interval_seconds: int = 10,
        timeout_seconds: float = 8,
        stale_seconds: int = 1800,
        enabled: bool = True,
        streams: StreamStore | None = None,
        worker_pool: WorkerPoolManager | None = None,
        load_guard: HostLoadGuard | None = None,
        live_activity: LiveActivityBuffer | None = None,
    ) -> None:
        self.database = database
        self.sources = sources
        self.allow_domains = tuple(
            domain.lower().strip(".")
            for domain in allow_domains
        )
        self.interval_seconds = min(max(interval_seconds, 1), 10)
        self.timeout_seconds = timeout_seconds
        self.stale_seconds = stale_seconds
        self.enabled = enabled
        self._stop = Event()
        self._thread: Thread | None = None
        self._last_error: str | None = None
        self._last_run_at: str | None = None
        self._phase = "stopped" if enabled else "disabled"
        self._next_run_at: str | None = None
        self._session = requests.Session()
        self.streams = streams
        self.worker_pool = worker_pool
        self.load_guard = load_guard
        self.live_activity = live_activity

    def start(self) -> None:
        if not self.enabled:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = Thread(
            target=self._periodic,
            name="cryptocom-research",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)

    def run_once(self) -> dict[str, object]:
        if self.live_activity is not None:
            self.live_activity.emit(
                worker="research",
                stage="cycle_started",
                task="research_cycle",
                looking_for="configured external sources",
                status="running",
            )
        results: list[dict[str, object]] = []
        if self.worker_pool is None:
            source_results = [
                self._fetch_result(source)
                for source in self.sources
            ]
        else:
            futures = [
                self.worker_pool.submit_research(
                    self._fetch_result,
                    source,
                )
                for source in self.sources
            ]
            source_results = [
                future.result(timeout=self.timeout_seconds * 3)
                for future in futures
            ]
        for result in source_results:
            results.append(result)
        self._last_run_at = datetime.now(timezone.utc).isoformat()
        failures = sum(result.get("status") != "ok" for result in results)
        if not failures:
            self._last_error = None
        if self.live_activity is not None:
            self.live_activity.emit(
                worker="research",
                stage="cycle_complete",
                task="research_cycle",
                looking_for="configured external sources",
                result=f"sources={len(results)}; unsuccessful={failures}",
                status="complete",
            )
        return {
            "status": "ok",
            "ran_at": self._last_run_at,
            "results": results,
        }

    def _fetch_result(
        self, source: ResearchSource
    ) -> dict[str, object]:
        if self.live_activity is not None:
            self.live_activity.emit(
                worker="research",
                stage="source_started",
                task=f"fetch:{source.key}",
                source=source.key,
                source_url=source.url,
                domain=(urlparse(source.url).hostname or ""),
                looking_for=source.category,
                status="running",
            )
        if self.load_guard is not None:
            load = self.load_guard.snapshot()
            if load["throttled"]:
                if self.streams is not None:
                    self.streams.emit(
                        "diagnostics",
                        severity="warning",
                        source="host_load_guard",
                        status="research_throttled",
                        payload=load,
                    )
                if self.live_activity is not None:
                    self.live_activity.emit(
                        worker="research",
                        stage="source_throttled",
                        task=f"fetch:{source.key}",
                        source=source.key,
                        source_url=source.url,
                        domain=(urlparse(source.url).hostname or ""),
                        looking_for=source.category,
                        result=f"host load guard active: {load}",
                        status="complete",
                        severity="warning",
                    )
                return {
                    "source": source.key,
                    "status": "throttled",
                    "message": "host load guard active",
                }
        try:
            result = self._fetch(source)
        except (
            ResearchError,
            requests.RequestException,
            ValueError,
        ) as error:
            result: dict[str, object] = {
                "source": source.key,
                "status": "error",
                "message": str(error),
            }
            self._record_source_error(source, str(error))
            if self.live_activity is not None:
                self.live_activity.emit(
                    worker="research",
                    stage="source_failed",
                    task=f"fetch:{source.key}",
                    source=source.key,
                    source_url=source.url,
                    domain=(urlparse(source.url).hostname or ""),
                    looking_for=source.category,
                    result=str(error),
                    status="failed",
                    severity="error",
                )
            return result
        if self.live_activity is not None:
            self.live_activity.emit(
                worker="research",
                stage="source_complete",
                task=f"fetch:{source.key}",
                source=source.key,
                source_url=source.url,
                domain=(urlparse(source.url).hostname or ""),
                looking_for=source.category,
                result=str(result.get("status", "ok")),
                status="complete",
                payload={"source_hash": result.get("source_hash")},
            )
        return result

    def _periodic(self) -> None:
        while not self._stop.wait(0):
            self._phase = "running"
            self._next_run_at = None
            try:
                self.run_once()
            except (
                ResearchError,
                requests.RequestException,
                TimeoutError,
                ValueError,
                sqlite3.Error,
            ) as error:
                self._last_error = str(error)
                if self.live_activity is not None:
                    self.live_activity.emit(
                        worker="research",
                        stage="cycle_failed",
                        task="research_cycle",
                        result=f"{type(error).__name__}: {error}",
                        status="failed",
                        severity="error",
                    )
            self._phase = "waiting"
            self._next_run_at = (
                datetime.now(timezone.utc)
                + timedelta(seconds=self.interval_seconds)
            ).isoformat()
            if self.live_activity is not None:
                self.live_activity.emit(
                    worker="research",
                    stage="heartbeat_waiting",
                    task="research_cycle",
                    looking_for="configured external sources",
                    result=f"next check in {self.interval_seconds}s",
                    status="idle",
                    severity="info",
                )
            if self._stop.wait(self.interval_seconds):
                break
        self._phase = "stopped"
        self._next_run_at = None

    def _fetch(self, source: ResearchSource) -> dict[str, object]:
        if self.streams is not None:
            self.streams.emit(
                "researching",
                source=source.key,
                symbol=source.key,
                status="fetch_started",
                rate_state="throttled",
                payload={"url": source.url, "category": source.category},
            )
        hostname = (urlparse(source.url).hostname or "").lower()
        if not any(
            hostname == domain or hostname.endswith(f".{domain}")
            for domain in self.allow_domains
        ):
            raise ResearchError(
                f"source domain is not allowlisted: {hostname}"
            )
        started = time.monotonic()
        response = self._session.get(
            source.url,
            timeout=self.timeout_seconds,
            headers={
                "User-Agent": "CryptoComOpsHub/1.0 local research",
                "Accept": "application/json,text/plain,*/*",
            },
        )
        response.raise_for_status()
        content_type = response.headers.get("Content-Type", "")
        if "json" in content_type.lower():
            payload = response.json()
        else:
            payload = {"text": response.text[:100000]}
        encoded = json.dumps(
            payload, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        source_hash = hashlib.sha256(encoded).hexdigest()
        fetched_at = datetime.now(timezone.utc).isoformat()
        if self.live_activity is not None:
            self.live_activity.emit(
                worker="research",
                stage="response_found",
                task=f"fetch:{source.key}",
                source=source.key,
                source_url=source.url,
                domain=hostname,
                looking_for=source.category,
                result=(
                    f"HTTP {response.status_code}; "
                    f"{time.monotonic() - started:.2f}s; "
                    f"{len(encoded)} bytes; "
                    f"preview: {encoded.decode('utf-8')[:400]}"
                ),
                status="running",
            )
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO research_sources"
                "(source_key, url, category, asset_class, market_session,"
                " freshness_seconds, last_fetched_at, last_status,"
                " source_hash, last_error) VALUES (?, ?, ?, ?, ?, ?, ?,"
                " 'ok', ?, '')"
                " ON CONFLICT(source_key) DO UPDATE SET"
                " url = excluded.url,"
                " category = excluded.category,"
                " asset_class = excluded.asset_class,"
                " market_session = excluded.market_session,"
                " freshness_seconds = excluded.freshness_seconds,"
                " last_fetched_at = excluded.last_fetched_at,"
                " last_status = 'ok',"
                " source_hash = excluded.source_hash,"
                " last_error = ''",
                (
                    source.key,
                    source.url,
                    source.category,
                    source.asset_class,
                    source.market_session,
                    source.freshness_seconds,
                    fetched_at,
                    source_hash,
                ),
            )
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO research_cache"
                "(source_key, payload_json, source_hash, fetched_at,"
                " observed_at, freshness_seconds) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    source.key,
                    json.dumps(payload, sort_keys=True),
                    source_hash,
                    fetched_at,
                    fetched_at,
                    source.freshness_seconds,
                ),
            )
        if self.live_activity is not None:
            self.live_activity.emit(
                worker="research",
                stage="cache_refreshed",
                task=f"fetch:{source.key}",
                source=source.key,
                source_url=source.url,
                domain=hostname,
                looking_for=source.category,
                result=f"research cache updated; hash={source_hash}",
                status="running",
            )
        if self.streams is not None:
            self.streams.emit(
                "findings",
                source=source.key,
                symbol=source.key,
                status="ingested",
                source_hash=source_hash,
                confidence=1.0,
                payload={
                    "category": source.category,
                    "fetched_at": fetched_at,
                },
            )
        return {
            "source": source.key,
            "status": "ok",
            "source_hash": source_hash,
            "fetched_at": fetched_at,
        }

    def _record_source_error(
        self, source: ResearchSource, message: str
    ) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO research_sources"
                "(source_key, url, category, asset_class, market_session,"
                " freshness_seconds, last_fetched_at, last_status,"
                " source_hash, last_error) VALUES (?, ?, ?, ?, ?, ?,"
                " CURRENT_TIMESTAMP, 'error', '', ?)"
                " ON CONFLICT(source_key) DO UPDATE SET"
                " last_fetched_at = CURRENT_TIMESTAMP,"
                " last_status = 'error',"
                " last_error = excluded.last_error",
                (
                    source.key,
                    source.url,
                    source.category,
                    source.asset_class,
                    source.market_session,
                    source.freshness_seconds,
                    message,
                ),
            )
        self._last_error = message
        if self.streams is not None:
            self.streams.emit(
                "diagnostics",
                severity="error",
                source=source.key,
                status="research_error",
                payload={
                    "message": message,
                    "suggested_self_fix": (
                        "retry with backoff; verify allowlist"
                    ),
                },
            )

    def status(self) -> dict[str, object]:
        with self.database.connection() as connection:
            rows = [
                dict(row)
                for row in connection.execute(
                    "SELECT s.source_key, s.url, s.category, s.asset_class,"
                    " s.market_session, s.freshness_seconds, s.last_fetched_at,"
                    " s.last_status, s.source_hash, s.last_error,"
                    " (SELECT MAX(c.fetched_at) FROM research_cache c"
                    " WHERE c.source_key = s.source_key) AS last_success_at"
                    " FROM research_sources s ORDER BY s.source_key"
                ).fetchall()
            ]
        running = bool(
            self._thread is not None and self._thread.is_alive()
        )
        return {
            "enabled": self.enabled,
            "running": running,
            "interval_seconds": self.interval_seconds,
            "stale_seconds": self.stale_seconds,
            "last_run_at": self._last_run_at,
            "last_error": self._last_error,
            "phase": self._phase if running else (
                "stopped" if self.enabled else "disabled"
            ),
            "next_run_at": self._next_run_at if running else None,
            "worker_pool": (
                self.worker_pool.status()
                if self.worker_pool is not None
                else None
            ),
            "sources": rows,
            "market_sessions": {
                "crypto": market_session("crypto"),
                "equity": market_session("equity"),
            },
        }

    def snapshot(
        self, limit: int = 100, *, latest_per_source: bool = False
    ) -> dict[str, object]:
        latest_filter = (
            " WHERE c.id = (SELECT MAX(recent.id) FROM research_cache recent"
            " WHERE recent.source_key = c.source_key)"
            if latest_per_source else ""
        )
        with self.database.connection() as connection:
            rows = [
                dict(row)
                for row in connection.execute(
                    "SELECT c.id, c.source_key, c.payload_json,"
                    " c.source_hash, c.fetched_at, c.observed_at,"
                    " c.freshness_seconds, s.category, s.asset_class,"
                    " s.market_session FROM research_cache c"
                    " JOIN research_sources s"
                    " ON s.source_key = c.source_key"
                    + latest_filter
                    + " ORDER BY c.id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            ]
        now = time.time()
        for row in rows:
            fetched = datetime.fromisoformat(
                str(row["fetched_at"]).replace("Z", "+00:00")
            ).timestamp()
            age = max(0.0, now - fetched)
            row["age_seconds"] = age
            effective_freshness = min(
                int(row["freshness_seconds"]),
                self.stale_seconds,
            )
            row["fresh"] = age <= effective_freshness
            row["staleness_penalty"] = min(
                1.0,
                age / max(1, effective_freshness),
            )
        return {
            "status": "ok",
            "market_sessions": {
                "crypto": market_session("crypto"),
                "equity": market_session("equity"),
            },
            "rows": rows,
        }


def market_session(asset_class: str) -> str:
    if asset_class.lower() in {"spot_crypto", "derivatives"}:
        return "24_7"
    now = datetime.now(ZoneInfo("America/New_York"))
    if now.weekday() >= 5:
        return "closed_weekend"
    minutes = now.hour * 60 + now.minute
    if 240 <= minutes < 570:
        return "pre_market"
    if 570 <= minutes < 960:
        return "regular"
    if 960 <= minutes < 1200:
        return "after_hours"
    return "closed"
