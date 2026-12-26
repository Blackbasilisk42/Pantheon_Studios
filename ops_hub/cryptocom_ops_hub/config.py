from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlparse
import hashlib
import json
import math
import os
import socket

from .research import ResearchSource


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = ROOT / "data" / "cryptocom_ops.db"
DEFAULT_SNAPSHOT_DIR = ROOT / "snapshots"

DEFAULT_RESEARCH_SOURCES = (
    {
        "key": "crypto_cross_exchange",
        "url": "https://api.coingecko.com/api/v3/exchange_rates",
        "category": "cross_exchange",
        "asset_class": "spot_crypto",
        "market_session": "24_7",
        "freshness_seconds": 300,
    },
    {
        "key": "crypto_funding",
        "url": "https://api.coingecko.com/api/v3/derivatives",
        "category": "crypto_funding",
        "asset_class": "derivatives",
        "market_session": "24_7",
        "freshness_seconds": 300,
    },
    {
        "key": "equity_price",
        "url": "https://query1.finance.yahoo.com/v8/finance/chart/SPY"
        "?interval=1d&range=5d",
        "category": "equity_price",
        "asset_class": "us_equity",
        "market_session": "equity",
        "freshness_seconds": 900,
    },
    {
        "key": "equity_fundamental",
        "url": "https://query1.finance.yahoo.com/v10/finance/"
        "quoteSummary/SPY?modules=summaryDetail",
        "category": "equity_fundamental",
        "asset_class": "us_equity",
        "market_session": "equity",
        "freshness_seconds": 3600,
    },
    {
        "key": "macro_calendar",
        "url": "https://www.ecb.europa.eu/rss/press.xml",
        "category": "macro",
        "asset_class": "macro",
        "market_session": "equity",
        "freshness_seconds": 3600,
    },
    {
        "key": "sec_filings",
        "url": "https://www.sec.gov/files/company_tickers.json",
        "category": "sec",
        "asset_class": "us_equity",
        "market_session": "equity",
        "freshness_seconds": 21600,
    },
    {
        "key": "earnings_news",
        "url": "https://feeds.finance.yahoo.com/rss/2.0/headline"
        "?s=SPY&region=US&lang=en-US",
        "category": "news",
        "asset_class": "us_equity",
        "market_session": "equity",
        "freshness_seconds": 1800,
    },
    {
        "key": "social_sentiment",
        "url": "https://www.reddit.com/r/CryptoCurrency/.rss",
        "category": "social",
        "asset_class": "spot_crypto",
        "market_session": "24_7",
        "freshness_seconds": 1800,
    },
)


def _load_local_env(root: Path) -> None:
    env_path = root / ".env"
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key or key in os.environ:
            continue
        if (
            len(value) >= 2
            and value[0] == value[-1]
            and value[0] in {"'", '"'}
        ):
            value = value[1:-1]
        os.environ[key] = value


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean")


def _env_decimal(name: str, default: str) -> str:
    raw = os.getenv(name, default).strip()
    try:
        value = Decimal(raw)
    except (InvalidOperation, ValueError) as error:
        raise ValueError(f"{name} must be numeric") from error
    if not value.is_finite():
        raise ValueError(f"{name} must be finite")
    if value <= 0:
        raise ValueError(f"{name} must be greater than zero")
    return raw


def _env_decimal_list(name: str, default: str) -> tuple[str, ...]:
    values = tuple(
        value.strip()
        for value in os.getenv(name, default).split(",")
        if value.strip()
    )
    if not values:
        raise ValueError(f"{name} must contain values")
    for value in values:
        try:
            decimal = Decimal(value)
        except (InvalidOperation, ValueError) as error:
            raise ValueError(f"{name} must contain numeric values") from error
        if not decimal.is_finite() or decimal <= 0:
            raise ValueError(
                f"{name} values must be finite and positive"
            )
    return values


def _research_sources() -> tuple[ResearchSource, ...]:
    raw = os.getenv("CRYPTOCOM_RESEARCH_SOURCES")
    source_data = DEFAULT_RESEARCH_SOURCES
    if raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as error:
            raise ValueError(
                "CRYPTOCOM_RESEARCH_SOURCES must be JSON"
            ) from error
        if not isinstance(parsed, list):
            raise ValueError(
                "CRYPTOCOM_RESEARCH_SOURCES must be a JSON list"
            )
        source_data = parsed
    sources = []
    for item in source_data:
        if not isinstance(item, dict):
            raise ValueError("research source entries must be objects")
        try:
            sources.append(
                ResearchSource(
                    key=str(item["key"]),
                    url=str(item["url"]),
                    category=str(item["category"]),
                    asset_class=str(item["asset_class"]),
                    market_session=str(item["market_session"]),
                    freshness_seconds=int(item["freshness_seconds"]),
                )
            )
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("invalid research source entry") from error
    return tuple(sources)


@dataclass(frozen=True)
class Settings:
    root: Path
    db_path: Path
    snapshot_dir: Path
    host: str
    port: int
    mode: str
    live_enabled: bool
    live_endpoint_verified: bool
    cryptocom_base_url: str
    cryptocom_api_key: str
    cryptocom_api_secret: str
    cryptocom_pairs: tuple[str, ...]
    max_notional_per_order: str
    max_open_orders: int
    max_position_concentration: str
    price_band_bps: str
    minimum_balance_buffer: str
    max_order_rate_per_minute: int
    daily_drawdown_cap: str
    consecutive_loss_lockout: int
    stale_data_seconds: int
    paper_slippage_bps: str
    paper_latency_seconds: float
    paper_fee_bps: str
    research_enabled: bool
    research_interval_seconds: int
    research_stale_seconds: int
    research_timeout_seconds: float
    research_domains: tuple[str, ...]
    research_sources: tuple[ResearchSource, ...]
    profit_vault_enabled: bool
    profit_vault_interval_seconds: int
    profit_vault_thresholds: tuple[str, ...]
    profit_vault_skim_percentages: tuple[str, ...]
    remote_auth_enabled: bool
    remote_read_token: str
    remote_operator_token: str
    remote_session_secret: str
    remote_session_ttl_seconds: int
    worker_cap: int
    research_workers: int
    feature_workers: int
    autobalance_workers: int
    oms_workers: int
    cpu_affinity: tuple[int, ...]
    process_priority: str
    host_load_guard_enabled: bool
    host_cpu_threshold: float
    host_memory_threshold: float
    host_temp_threshold: float
    research_concurrency_floor: int
    research_concurrency_ceiling: int
    mirror_read_only: bool
    waitress_threads: int

    @classmethod
    
    def from_env(cls, root: Path = ROOT) -> "Settings":
        _load_local_env(root)
        mode = os.getenv("CRYPTOCOM_MODE", "observe").strip().lower()
        if mode not in {"observe", "paper", "live_armed"}:
            raise ValueError(
                "CRYPTOCOM_MODE must be observe, paper, or live_armed"
            )

        live_enabled = _env_bool("CRYPTOCOM_LIVE_ENABLED")
        live_endpoint_verified = _env_bool("CRYPTOCOM_ENDPOINT_VERIFIED")
        base_url = os.getenv(
            "CRYPTOCOM_BASE_URL", "https://api.crypto.com/exchange/v1"
        ).strip()
        parsed = urlparse(base_url)
        if (
            parsed.scheme != "https"
            or parsed.hostname not in {"api.crypto.com", "exchange-api.crypto.com"}
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "CRYPTOCOM_BASE_URL must be an HTTPS "
                "api.crypto.com or exchange-api.crypto.com URL"
            )

        db_path = Path(
            os.getenv("CRYPTOCOM_DB_PATH", str(DEFAULT_DB_PATH))
        ).expanduser()
        snapshot_dir = Path(
            os.getenv("CRYPTOCOM_SNAPSHOT_DIR", str(DEFAULT_SNAPSHOT_DIR))
        ).expanduser()
        if not db_path.is_absolute():
            db_path = root / db_path
        if not snapshot_dir.is_absolute():
            snapshot_dir = root / snapshot_dir
        host = os.getenv("CRYPTOCOM_HOST", "127.0.0.1").strip()
        if host != "127.0.0.1":
            raise ValueError("CRYPTOCOM_HOST is restricted to 127.0.0.1")

        try:
            port = int(os.getenv("CRYPTOCOM_HUB_PORT", "5080"))
        except ValueError as error:
            raise ValueError(
                "CRYPTOCOM_HUB_PORT must be an integer"
            ) from error
        if not 1 <= port <= 65535:
            raise ValueError("PORT is out of range")

        settings = cls(
            root=root,
            db_path=db_path,
            snapshot_dir=snapshot_dir,
            host=host,
            port=port,
            mode=mode,
            live_enabled=live_enabled,
            live_endpoint_verified=live_endpoint_verified,
            cryptocom_base_url=base_url.rstrip("/"),
            cryptocom_api_key=os.getenv("CRYPTOCOM_API_KEY", "").strip(),
            cryptocom_api_secret=os.getenv(
                "CRYPTOCOM_API_SECRET", ""
            ).strip(),
            cryptocom_pairs=tuple(
                pair.strip()
                for pair in os.getenv(
                    "CRYPTOCOM_PAIRS", "BTC_USD"
                ).split(",")
                if pair.strip()
            ),
            max_notional_per_order=_env_decimal(
                "CRYPTOCOM_MAX_NOTIONAL_PER_ORDER", "100"
            ),
            max_open_orders=int(
                os.getenv("CRYPTOCOM_MAX_OPEN_ORDERS", "3")
            ),
            max_position_concentration=_env_decimal(
                "CRYPTOCOM_MAX_POSITION_CONCENTRATION", "0.50"
            ),
            price_band_bps=_env_decimal(
                "CRYPTOCOM_PRICE_BAND_BPS", "100"
            ),
            minimum_balance_buffer=_env_decimal(
                "CRYPTOCOM_MINIMUM_BALANCE_BUFFER", "10"
            ),
            max_order_rate_per_minute=int(
                os.getenv("CRYPTOCOM_MAX_ORDER_RATE_PER_MINUTE", "10")
            ),
            daily_drawdown_cap=_env_decimal(
                "CRYPTOCOM_DAILY_DRAWDOWN_CAP", "0.05"
            ),
            consecutive_loss_lockout=int(
                os.getenv("CRYPTOCOM_CONSECUTIVE_LOSS_LOCKOUT", "3")
            ),
            stale_data_seconds=int(
                os.getenv("CRYPTOCOM_STALE_DATA_SECONDS", "30")
            ),
            paper_slippage_bps=_env_decimal(
                "CRYPTOCOM_PAPER_SLIPPAGE_BPS", "5"
            ),
            paper_latency_seconds=float(
                os.getenv("CRYPTOCOM_PAPER_LATENCY_SECONDS", "0")
            ),
            paper_fee_bps=_env_decimal(
                "CRYPTOCOM_PAPER_FEE_BPS", "10"
            ),
            research_enabled=_env_bool("CRYPTOCOM_RESEARCH_ENABLED", True),
            research_interval_seconds=min(
                int(
                    os.getenv(
                        "CRYPTOCOM_RESEARCH_INTERVAL_SECONDS",
                        "10",
                    )
                ),
                10,
            ),
            research_stale_seconds=int(
                os.getenv("CRYPTOCOM_RESEARCH_STALE_SECONDS", "1800")
            ),
            research_timeout_seconds=float(
                os.getenv("CRYPTOCOM_RESEARCH_TIMEOUT_SECONDS", "8")
            ),
            research_domains=tuple(
                domain.strip()
                for domain in os.getenv(
                    "CRYPTOCOM_RESEARCH_DOMAINS",
                    "api.coingecko.com,"
                    "query1.finance.yahoo.com,"
                    "feeds.finance.yahoo.com,"
                    "www.ecb.europa.eu,"
                    "www.sec.gov,"
                    "www.reddit.com",
                ).split(",")
                if domain.strip()
            ),
            research_sources=_research_sources(),
            profit_vault_enabled=_env_bool(
                "CRYPTOCOM_PROFIT_VAULT_ENABLED", True
            ),
            profit_vault_interval_seconds=int(
                os.getenv(
                    "CRYPTOCOM_PROFIT_VAULT_INTERVAL_SECONDS", "60"
                )
            ),
            profit_vault_thresholds=_env_decimal_list(
                "CRYPTOCOM_PROFIT_VAULT_THRESHOLDS",
                "100,250,500",
            ),
            profit_vault_skim_percentages=_env_decimal_list(
                "CRYPTOCOM_PROFIT_VAULT_SKIM_PERCENTAGES",
                "0.10,0.15,0.20",
            ),
            remote_auth_enabled=_env_bool(
                "CRYPTOCOM_REMOTE_AUTH_ENABLED", False
            ),
            remote_read_token=os.getenv(
                "CRYPTOCOM_REMOTE_READ_TOKEN", ""
            ).strip(),
            remote_operator_token=os.getenv(
                "CRYPTOCOM_REMOTE_OPERATOR_TOKEN", ""
            ).strip(),
            remote_session_secret=os.getenv(
                "CRYPTOCOM_REMOTE_SESSION_SECRET", ""
            ).strip(),
            remote_session_ttl_seconds=int(
                os.getenv(
                    "CRYPTOCOM_REMOTE_SESSION_TTL_SECONDS", "28800"
                )
            ),
            worker_cap=int(
                os.getenv("CRYPTOCOM_WORKER_CAP", "4")
            ),
            research_workers=int(
                os.getenv("CRYPTOCOM_RESEARCH_WORKERS", "2")
            ),
            feature_workers=int(
                os.getenv("CRYPTOCOM_FEATURE_WORKERS", "1")
            ),
            autobalance_workers=int(
                os.getenv("CRYPTOCOM_AUTOBALANCE_WORKERS", "1")
            ),
            oms_workers=int(
                os.getenv("CRYPTOCOM_OMS_WORKERS", "1")
            ),
            cpu_affinity=tuple(
                int(cpu.strip())
                for cpu in os.getenv(
                    "CRYPTOCOM_CPU_AFFINITY", ""
                ).split(",")
                if cpu.strip()
            ),
            process_priority=os.getenv(
                "CRYPTOCOM_PROCESS_PRIORITY", "normal"
            ).strip().lower(),
            host_load_guard_enabled=_env_bool(
                "CRYPTOCOM_HOST_LOAD_GUARD_ENABLED", True
            ),
            host_cpu_threshold=float(
                os.getenv("CRYPTOCOM_HOST_CPU_THRESHOLD", "85")
            ),
            host_memory_threshold=float(
                os.getenv("CRYPTOCOM_HOST_MEMORY_THRESHOLD", "85")
            ),
            host_temp_threshold=float(
                os.getenv("CRYPTOCOM_HOST_TEMP_THRESHOLD", "90")
            ),
            research_concurrency_floor=int(
                os.getenv(
                    "CRYPTOCOM_RESEARCH_CONCURRENCY_FLOOR", "1"
                )
            ),
            research_concurrency_ceiling=int(
                os.getenv(
                    "CRYPTOCOM_RESEARCH_CONCURRENCY_CEILING", "4"
                )
            ),
            mirror_read_only=_env_bool(
                "CRYPTOCOM_MIRROR_READ_ONLY", False
            ),
            waitress_threads=int(
                os.getenv("CRYPTOCOM_WAITRESS_THREADS", "8")
            ),
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        if self.mode == "live_armed":
            if not self.cryptocom_api_key or not self.cryptocom_api_secret:
                raise ValueError(
                    "live mode requires CRYPTOCOM_API_KEY and "
                    "CRYPTOCOM_API_SECRET"
                )
        if not self.cryptocom_pairs:
            raise ValueError("CRYPTOCOM_PAIRS must contain a pair")
        for pair in self.cryptocom_pairs:
            if "_" not in pair:
                raise ValueError(
                    "CRYPTOCOM_PAIRS entries must use BASE_QUOTE"
                )
        if self.max_open_orders <= 0:
            raise ValueError("CRYPTOCOM_MAX_OPEN_ORDERS must be positive")
        if self.max_order_rate_per_minute <= 0:
            raise ValueError(
                "CRYPTOCOM_MAX_ORDER_RATE_PER_MINUTE must be positive"
            )
        if self.consecutive_loss_lockout <= 0:
            raise ValueError(
                "CRYPTOCOM_CONSECUTIVE_LOSS_LOCKOUT must be positive"
            )
        if self.stale_data_seconds <= 0:
            raise ValueError("CRYPTOCOM_STALE_DATA_SECONDS must be positive")
        if self.research_interval_seconds <= 0:
            raise ValueError(
                "CRYPTOCOM_RESEARCH_INTERVAL_SECONDS must be positive"
            )
        if self.research_stale_seconds <= 0:
            raise ValueError(
                "CRYPTOCOM_RESEARCH_STALE_SECONDS must be positive"
            )
        if self.research_timeout_seconds <= 0:
            raise ValueError(
                "CRYPTOCOM_RESEARCH_TIMEOUT_SECONDS must be positive"
            )
        if not self.research_domains:
            raise ValueError("CRYPTOCOM_RESEARCH_DOMAINS is required")
        if (
            len(self.profit_vault_thresholds)
            != len(self.profit_vault_skim_percentages)
        ):
            raise ValueError(
                "profit vault thresholds and skim percentages "
                "must have the same length"
            )
        for percentage in self.profit_vault_skim_percentages:
            if Decimal(percentage) > Decimal("1"):
                raise ValueError(
                    "profit vault skim percentages cannot exceed 1"
                )
        if self.profit_vault_interval_seconds <= 0:
            raise ValueError(
                "CRYPTOCOM_PROFIT_VAULT_INTERVAL_SECONDS "
                "must be positive"
            )
        if self.remote_auth_enabled:
            if not self.remote_read_token or not self.remote_operator_token:
                raise ValueError(
                    "remote auth requires read and operator tokens"
                )
            if not self.remote_session_secret:
                raise ValueError(
                    "remote auth requires CRYPTOCOM_REMOTE_SESSION_SECRET"
                )
            if self.remote_session_ttl_seconds <= 0:
                raise ValueError(
                    "CRYPTOCOM_REMOTE_SESSION_TTL_SECONDS "
                    "must be positive"
                )
        if (
            self.worker_cap <= 0
            or self.research_workers <= 0
            or self.feature_workers <= 0
            or self.autobalance_workers <= 0
            or self.oms_workers <= 0
        ):
            raise ValueError("worker pool values must be positive")
        if self.process_priority not in {
            "idle",
            "below_normal",
            "normal",
            "above_normal",
            "high",
        }:
            raise ValueError("invalid CRYPTOCOM_PROCESS_PRIORITY")
        if not 0 <= self.host_cpu_threshold <= 100:
            raise ValueError("host CPU threshold must be 0-100")
        if not 0 <= self.host_memory_threshold <= 100:
            raise ValueError("host memory threshold must be 0-100")
        if not 0 <= self.host_temp_threshold <= 100:
            raise ValueError("host temp threshold must be 0-100")
        if (
            self.research_concurrency_floor <= 0
            or self.research_concurrency_ceiling
            < self.research_concurrency_floor
        ):
            raise ValueError("invalid research concurrency bounds")
        if self.mirror_read_only and self.mode == "live_armed":
            raise ValueError(
                "mirror read-only mode cannot run live execution"
            )
        if self.mirror_read_only and (
            self.live_enabled or self.live_endpoint_verified
        ):
            raise ValueError(
                "mirror read-only mode cannot enable live gates"
            )
        if self.waitress_threads <= 0:
            raise ValueError(
                "CRYPTOCOM_WAITRESS_THREADS must be positive"
            )
        if self.paper_latency_seconds < 0:
            raise ValueError("CRYPTOCOM_PAPER_LATENCY_SECONDS cannot be negative")
        if not math.isfinite(self.paper_latency_seconds):
            raise ValueError(
                "CRYPTOCOM_PAPER_LATENCY_SECONDS must be finite"
            )
        if Decimal(self.max_position_concentration) > Decimal("1"):
            raise ValueError(
                "CRYPTOCOM_MAX_POSITION_CONCENTRATION cannot exceed 1"
            )
        if Decimal(self.daily_drawdown_cap) > Decimal("1"):
            raise ValueError(
                "CRYPTOCOM_DAILY_DRAWDOWN_CAP cannot exceed 1"
            )
        if Decimal(self.price_band_bps) > Decimal("10000"):
            raise ValueError(
                "CRYPTOCOM_PRICE_BAND_BPS cannot exceed 10000"
            )

    def startup_hash(self) -> str:
        payload = {
            "mode": self.mode,
            "live_enabled": self.live_enabled,
            "live_endpoint_verified": self.live_endpoint_verified,
            "cryptocom_pairs": list(self.cryptocom_pairs),
            "max_notional_per_order": self.max_notional_per_order,
            "max_open_orders": self.max_open_orders,
            "max_position_concentration":
                self.max_position_concentration,
            "price_band_bps": self.price_band_bps,
            "minimum_balance_buffer": self.minimum_balance_buffer,
            "max_order_rate_per_minute":
                self.max_order_rate_per_minute,
            "daily_drawdown_cap": self.daily_drawdown_cap,
            "consecutive_loss_lockout": self.consecutive_loss_lockout,
            "stale_data_seconds": self.stale_data_seconds,
            "research_enabled": self.research_enabled,
            "research_interval_seconds":
                self.research_interval_seconds,
            "research_stale_seconds": self.research_stale_seconds,
            "research_domains": list(self.research_domains),
            "research_sources": [
                {
                    "key": source.key,
                    "url": source.url,
                    "category": source.category,
                    "asset_class": source.asset_class,
                    "market_session": source.market_session,
                    "freshness_seconds": source.freshness_seconds,
                }
                for source in self.research_sources
            ],
            "profit_vault_enabled": self.profit_vault_enabled,
            "profit_vault_thresholds":
                list(self.profit_vault_thresholds),
            "profit_vault_skim_percentages":
                list(self.profit_vault_skim_percentages),
            "remote_auth_enabled": self.remote_auth_enabled,
            "remote_read_token_loaded": bool(self.remote_read_token),
            "remote_operator_token_loaded":
                bool(self.remote_operator_token),
            "worker_cap": self.worker_cap,
            "research_workers": self.research_workers,
            "feature_workers": self.feature_workers,
            "autobalance_workers": self.autobalance_workers,
            "oms_workers": self.oms_workers,
            "cpu_affinity": list(self.cpu_affinity),
            "process_priority": self.process_priority,
            "host_load_guard_enabled":
                self.host_load_guard_enabled,
            "mirror_read_only": self.mirror_read_only,
            "waitress_threads": self.waitress_threads,
        }
        encoded = json.dumps(payload, sort_keys=True).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def as_snapshot(self) -> dict[str, object]:
        return {
            "mode": self.mode,
            "live_enabled": self.live_enabled,
            "live_endpoint_verified": self.live_endpoint_verified,
            "cryptocom_pairs": list(self.cryptocom_pairs),
            "host": self.host,
            "port": self.port,
            "max_notional_per_order": self.max_notional_per_order,
            "max_open_orders": self.max_open_orders,
            "max_position_concentration":
                self.max_position_concentration,
            "price_band_bps": self.price_band_bps,
            "minimum_balance_buffer": self.minimum_balance_buffer,
            "max_order_rate_per_minute":
                self.max_order_rate_per_minute,
            "daily_drawdown_cap": self.daily_drawdown_cap,
            "consecutive_loss_lockout": self.consecutive_loss_lockout,
            "stale_data_seconds": self.stale_data_seconds,
            "research_enabled": self.research_enabled,
            "research_interval_seconds":
                self.research_interval_seconds,
            "research_stale_seconds": self.research_stale_seconds,
            "research_domains": list(self.research_domains),
            "research_sources": [
                {
                    "key": source.key,
                    "url": source.url,
                    "category": source.category,
                    "asset_class": source.asset_class,
                    "market_session": source.market_session,
                    "freshness_seconds": source.freshness_seconds,
                }
                for source in self.research_sources
            ],
            "profit_vault_enabled": self.profit_vault_enabled,
            "profit_vault_thresholds":
                list(self.profit_vault_thresholds),
            "profit_vault_skim_percentages":
                list(self.profit_vault_skim_percentages),
            "remote_auth_enabled": self.remote_auth_enabled,
            "remote_read_token_loaded": bool(self.remote_read_token),
            "remote_operator_token_loaded":
                bool(self.remote_operator_token),
            "worker_cap": self.worker_cap,
            "research_workers": self.research_workers,
            "feature_workers": self.feature_workers,
            "autobalance_workers": self.autobalance_workers,
            "oms_workers": self.oms_workers,
            "cpu_affinity": list(self.cpu_affinity),
            "process_priority": self.process_priority,
            "host_load_guard_enabled":
                self.host_load_guard_enabled,
            "mirror_read_only": self.mirror_read_only,
            "waitress_threads": self.waitress_threads,
            "startup_hash": self.startup_hash(),
        }


def ensure_port_available(host: str, port: int) -> None:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        probe.bind((host, port))
    except OSError as error:
        raise RuntimeError(
            f"CRYPTOCOM_HUB_PORT {port} is already in use on {host}"
        ) from error
    finally:
        probe.close()
