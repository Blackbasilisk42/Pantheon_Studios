# Crypto.com Ops Hub

Offline-first, deterministic trading and diagnostics hub for Crypto.com.

**Live risk controls are disabled.** In LIVE_ARMED mode, orders bypass
reconciliation, trade-permission checks, order-size and exposure limits,
balance buffers, rate limits, loss lockouts, autobalancer caps, and vault
balance exclusions. Live strategy scoring records but ignores stale-data and
missing-research vetoes. This can put the entire account at risk. The live
order/fill lifecycle has not been verified against the real exchange.

This README is the durable project handoff. It records the mission,
architecture, current implementation, safety model, configuration, APIs,
verification status, known gaps, and the exact point to resume after a
disconnect.

## 1. Mission

Build a locally hosted automated trading and operations system for Crypto.com
that prioritizes:

- Capital preservation
- Deterministic behavior
- Auditability
- Restart recovery
- Strict local containment
- Offline review and backup

The system is based on the Pantheon Studios Flask workspace layout but does
not mutate the original Pantheon repository. Legacy Pantheon files are kept
under `_archive/` for provenance only.

## 2. Hard Architectural Boundaries

### Network isolation

- Flask binds only to `127.0.0.1`.
- `CRYPTOCOM_HOST` is rejected unless it is exactly `127.0.0.1`.
- No public ingress is supported.
- No cloud orchestration or external telemetry is used.
- Broker and market traffic is limited to the explicitly configured
  Crypto.com endpoint.

### Zero LLM dependency

- No LLM inference, prompt routing, Ollama, or cloud-model dependency exists
  in the signal, sizing, risk, or execution path.
- The runtime is deterministic Python/SQLite/Flask code.

### Default execution mode

- Startup defaults to `CRYPTOCOM_MODE=observe`.
- Live mode requires API credentials. The legacy `CRYPTOCOM_LIVE_ENABLED`
  and `CRYPTOCOM_ENDPOINT_VERIFIED` flags do not block live routing.
- Live orders require LIVE_ARMED mode and valid order fields; readiness
  diagnostics do not block submission.

### Three-state execution mode

- `OBSERVE` is the startup default and persisted fresh-database mode.
- `PAPER` uses live quotes with simulated fills and no exchange keys.
- `LIVE_ARMED` activation does not require the readiness checks to pass.
  Live orders can reach the exchange without the risk limits listed above.
- OBSERVE never calls order creation, cancellation, or modification methods.
- The mode transition is persisted in SQLite and audited in `audit_log`.
- `Drop Back to Observe Only` immediately blocks all order mutations.

### Workspace hygiene

- Runtime secrets belong in local `.env`.
- `.env`, `.env.*`, runtime databases, snapshots, logs, and Python artifacts
  are ignored by Git.
- `_archive/` contains legacy Pantheon provenance and is not imported by the
  Crypto.com runtime.

## 3. Current Delivery Status

The repository currently contains a working Phase 1/2 skeleton plus
substantial Phase 3 hardening.

### Implemented

- OBSERVE-default configuration
- Read-only Wallet, Deposits & Funds Overview
- Deposit address/network/history methods with fiat fallback
- In-memory thread-safe live activity buffer with `/api/live-activity`
- Research/reconciliation stage events with exact source URL/domain
- Live System & Research Monitor polls `/api/live-system-monitor` every five
  seconds and displays active tasks, source freshness, recorded errors,
  authentication failures, exchange retries, and recovery/update events.
  Research waits its configured interval, capped at 10 seconds, after each
  cycle; source requests can take additional time. The monitor does not
  initiate extra exchange checks or invent repairs or article searches.
- Withdrawal methods and routes explicitly disabled
- Hard-restricted `127.0.0.1` Flask host
- Local diagnostics page
- Health, state, reconciliation, logs, order, market, and operator APIs
- SQLite canonical store with WAL mode and foreign key enforcement
- Explicit schema migration table
- Immutable config snapshots
- Append-only audit and risk event tables
- Paper arm/disarm state
- Paper adapter with configurable slippage, fees, and latency
- Paper quote/tick/bar fixture ingestion
- Deterministic idempotent client order IDs
- Crypto.com public ticker/orderbook and signed private REST calls
- Request throttling, safe-read retries, and timeout
- Paper pre-trade risk checks and live order-field validation
- Reconciliation readiness diagnostics, reset on startup
- Partial/full fill application to local positions and PnL
- Reconciliation drift reporting on disagreement
- Cancel-all, paper flatten, and deterministic strategy loop controls;
  live flatten is disabled pending safe cancellation confirmation
- Credential, endpoint, reconciliation, and live-routing readiness panel
- Active allowlisted external research worker with SQLite cache
- Crypto, stock, macro, SEC, news, and social source freshness tracking
- Deterministic adaptive feature scoring and decision explainability
- Capped walk-forward weight evaluation with rollback on drawdown
- Explicit asset-class capability flags with fail-closed equity execution
- Deterministic aggressiveness autobalancer with persisted score/cap changes
- Manual conservative lock and reset-to-floor overrides
- Four separated SQLite-backed live printout streams
- HUD aggressiveness meter and source/severity stream filtering
- SQLite Profit Vault with tiered milestone skims
- Explicit Approve/Reject reinvestment decisions with audit logging
- Vaulted funds excluded from paper active trading sizing, but not live orders
- Optional token/session remote auth with read-only/operator scopes
- CSRF-protected operator actions and remote audit logging
- Configurable research, feature, autobalance, and OMS worker pools
- Host CPU/memory/temp load guard with research throttling
- Termux mirror scripts with single-writer lease verification
- SQLite backup snapshots
- JSON, JSONL, and CSV exports
- Periodic snapshot worker
- Focused unit tests for paper flow, live routing, invalid orders,
  unfunded sells, and reconciliation readiness

### Not yet completed

- Full live Crypto.com endpoint contract verification
- Real-exchange order, cancellation, and fill lifecycle verification
- Complete fill reconciliation and local balance/position drift comparison
- Full position/balance drift comparison against local canonical state
- Confirmed live cancellation and safe live flatten
- Daily realized/unrealized drawdown calculation
- Consecutive-loss state transitions
- Extended paper soak and crash/restart drills
- Live cutover sign-off

The live adapter is not considered production-ready; its live risk limits and
readiness gates are disabled despite incomplete exchange verification.

## 4. Runtime Architecture

```text
main.py / server.py
    -> cryptocom_ops_hub.Settings
    -> cryptocom_ops_hub.build_hub()
        -> Database
        -> PaperAdapter or CryptoComAdapter
        -> RiskEngine
        -> OMS
        -> SnapshotService
        -> Flask app
```

### Entry points

- `main.py`: application entry point. Loads settings, builds the hub, starts
  the snapshot worker, runs Flask, then stops the worker.
- `server.py`: compatibility entry point that calls `main.main()`.

### Core modules

- `cryptocom_ops_hub/config.py`
  - Loads environment settings.
  - Rejects invalid host, mode, numeric, and live-gating values.
  - Builds a deterministic startup hash.
- `cryptocom_ops_hub/db.py`
  - Initializes SQLite.
  - Applies schema and migration metadata.
  - Enforces WAL and foreign keys.
  - Provides transaction, audit, risk, and runtime-state helpers.
- `cryptocom_ops_hub/adapters.py`
  - Defines the broker adapter protocol.
  - Implements `PaperAdapter`.
  - Implements `CryptoComAdapter` with signing, timeout, and transport errors.
  - Implements read-only deposit address, network, deposit history, and
    optional fiat deposit-info methods.
  - Contains no withdrawal method or route.
- `cryptocom_ops_hub/research.py`
  - Runs the background external research worker.
  - Enforces domain allowlists and source freshness.
  - Caches source hashes and payloads in SQLite.
- `cryptocom_ops_hub/adaptive.py`
  - Computes deterministic exchange/external feature scores.
  - Logs signals and decision explainability.
  - Runs capped walk-forward evaluation and rollback.
- `cryptocom_ops_hub/autobalancer.py`
  - Runs the bounded aggressiveness state machine outside Flask requests.
  - Maps score to order, position, exposure, and order-type caps for paper.
  - Persists every change and trigger reason.
- `cryptocom_ops_hub/streams.py`
  - Stores researching, findings, application, and diagnostics print lines.
  - Supports pause/resume and source/severity filtering.
- `cryptocom_ops_hub/vault.py`
  - Computes tiered profit skims and persists pending milestones.
  - Excludes locked vault funds from paper sizing, but not live orders.
  - Requires explicit operator approval or rejection.
- `cryptocom_ops_hub/auth.py`
  - Provides optional token/session auth, role scopes, CSRF checks, and audit.
- `cryptocom_ops_hub/workers.py`
  - Provides thread-pool workers, process affinity/priority controls,
    and host-load throttling.
- `cryptocom_ops_hub/risk.py`
  - Performs paper risk checks and live order-field validation.
  - Records risk rejection events.
- `cryptocom_ops_hub/oms.py`
  - Generates deterministic client order IDs.
  - Handles idempotency and order persistence.
  - Records fills/executions.
  - Runs reconciliation.
  - Builds operator state.
- `cryptocom_ops_hub/app.py`
  - Creates Flask routes.
  - Builds observe/paper/live adapters.
  - Registers database, OMS, and snapshot objects on the Flask app.
- `cryptocom_ops_hub/snapshots.py`
  - Creates SQLite backups.
  - Exports JSON state, JSONL ledgers, and CSV ledgers.
  - Runs the periodic snapshot worker.
- `cryptocom_ops_hub/templates/diagnostics.html`
  - Local-only diagnostics UI.

## 5. Data and Persistence

The canonical database is:

```text
data/cryptocom_ops.db
```

The path is configurable with `CRYPTOCOM_DB_PATH`.

### SQLite behavior

- WAL journal mode
- Foreign keys enabled
- 30-second busy timeout
- `BEGIN IMMEDIATE` transactions
- Explicit `schema_migrations` table
- Current schema version: `2`

### Required tables and current schema

- `schema_migrations`: migration version/checksum
- `config_snapshots`: immutable startup configuration records
- `market_bars`: OHLCV bars with gap/staleness markers
- `ticks`: tick price/volume series with source hashes
- `signals`: deterministic strategy outputs and input hashes
- `orders`: client/exchange IDs, side, type, quantity, price, status, timestamps
- `fills`: paper/live fill details
- `executions`: execution details and adapter payload
- `positions`: per-asset inventory and PnL fields
- `balances`: available/held balances and reconciliation timestamps
- `reconciliation`: reconciliation status and drift payload
- `risk_events`: append-only risk and gate events
- `audit_log`: append-only operator/system actions
- `runtime_state`: paper arm state and reconciliation readiness
- `research_sources`: source configuration, freshness, status, and hashes
- `research_cache`: timestamped external payload cache
- `adaptive_weights`: before/after walk-forward weights and rollback state
- `decision_explainability`: exchange/external inputs, vetoes, and confidence
- `autobalancer_state`: persisted aggressiveness score and manual lock
- `autobalancer_changes`: before/after score, caps, and trigger reason
- `stream_events`: separated SQLite-backed live printout events
- `profit_vault_state`: locked, pending, and approved-reinvested balances
- `profit_vault_events`: milestone skim, approval, rejection, and audit metadata
- `stream_events`: separated SQLite-backed live printout events

### Append-only and immutable behavior

SQLite triggers reject updates and deletes for:

- `config_snapshots`
- `audit_log`
- `risk_events`

### Reconciliation readiness

The `reconciliation_ready` runtime key is persisted in SQLite.

- A fresh database starts with readiness `0`.
- Each hub startup resets readiness to `0`, even for an existing database.
- Reconciliation sets readiness `0` before attempting a check.
- A clean reconciliation sets readiness `1`.
- Any detected drift or failed check leaves readiness `0`.
- A live order submission or cancellation request clears readiness.
- Live order submission requires LIVE_ARMED, but does not require readiness
  to be `1`.

Reconciliation is diagnostic only and does not halt live routing.

## 6. Broker Adapter Contract

Both adapters implement the same conceptual interface:

- `get_quote(pair)`
- `submit_order(order)`
- `cancel_order(exchange_order_id)`
- `query_order(exchange_order_id)`
- `open_orders()`
- `balances()`
- `positions()`
- `clock_timestamp()`

### PaperAdapter

- Stores quote fixtures in memory.
- Simulates fill price from configurable slippage.
- Applies configurable fees.
- Supports configurable latency.
- Updates paper balances and positions.
- Produces deterministic `paper-{client_order_id}` exchange IDs.
- Injected quote/tick/bar data is available only in paper mode.

Paper orders require:

1. Explicit paper arm action.
2. A quote, tick, or bar fixture.
3. Passing all pre-trade risk checks.

### CryptoComAdapter

- Requires API key and secret.
- Uses Crypto.com HMAC-SHA256 request signing.
- Applies request timeout.
- Does not block subsequent requests after repeated failures.
- Returns explicit adapter errors rather than silently degrading.

Public ticker and order-book requests and authenticated balance, position,
open-order, and trade-history reads have been exercised without placing orders.
The account returned no open orders or trades during the latest checks, so
nonempty real order and fill payloads remain unverified. Controlled mocks test
the documented order-detail and trade formats, pagination, and recovery.
Create and cancel acknowledgements are treated as pending, not completed.

No documented Crypto.com server-time endpoint or read-only trade-permission
check has been identified. The dashboard reports these as unverified, but
they do not block live activation; do not treat successful read access as proof
that a key can trade. Live flatten is also disabled. Passing mock tests does
not establish live trading readiness.

## 7. OMS and Idempotency

The OMS creates a deterministic client order ID:

```text
cryptocom-{uuid5("cryptocom:<mode>:<idempotency_key>")[:24]}
```

Behavior:

- Reusing an idempotency key with the same order returns the existing order.
- Reusing a key with a different order returns an idempotency conflict.
- The order is persisted before broker submission.
- An uncertain live submission remains pending, clears reconciliation
  readiness, and records a risk event; reconciliation can look it up by
  client order ID rather than submit it again.
- Pending orders count against the open-order limit.
- Recovered fill and position updates commit together, and repeated fills
  are not applied twice.
- Filled paper orders create both `fills` and `executions` records.
- Audit events record accepted submission status.

Partial-fill recovery checks the recovered quantity against the exchange's
reported cumulative quantity. Complete live balance/position drift handling,
reference-price/slippage accounting, and crash recovery still require
verification before live use.

## 8. Risk and Safety Gates

### Current pre-trade checks

- Valid buy/sell side
- Valid market/limit order type
- Valid base/quote pair
- Positive, finite quantity

The following checks apply to paper orders, not live orders:

- Paper arm state
- Positive, finite notional
- Maximum notional per order
- Price-band/deviation guard
- Minimum USD balance buffer for buy orders
- Available base inventory for sell orders
- Maximum open orders
- Per-minute order rate
- Projected position concentration
- Quote freshness/staleness
- Session guard state

### Paper session guards

- `drawdown_trip` risk event blocks new paper orders.
- Consecutive-loss risk event count blocks new orders after the configured
  lockout threshold.

### Required but incomplete controls

- Confirming asynchronous live cancellations
- Safe live flatten after cancellation confirmation
- Daily realized/unrealized drawdown calculation
- Consecutive-loss state transitions
- Explicit stale feed/disconnection block tied to reconciliation health
- Reconciliation drift halt policy

## 9. Flask Diagnostics and Control Surface

The diagnostics page is served at:

```text
http://127.0.0.1:5080/
```

The page shows health, state, reconciliation, audit/risk logs, and operator
actions.

### Trade & Research Insights

The dashboard refreshes recorded trade evaluations and research every five
seconds. It shows the latest recorded signal per pair, its signed score,
components, weights, vetoes, and, for newly recorded evaluations, the research
inputs actually used. Expand a source to see its current status, scoring role,
and a preview of its latest cached data. Current research can differ from what
an earlier evaluation used; older evaluations may lack source-level details.

These are recorded signals, not pending orders or a promise to trade. The
strategy loop runs one configured pair at a time and may be stopped or hold.
The section does not initiate scoring, research, or orders.

### Read APIs

- `GET /api/health`
- `GET /api/ping`
- `GET /api/live-activity?limit=100`
- `GET /api/state`
- `GET /api/recon`
- `GET /api/logs?limit=100`
- `GET /api/readiness`
- `GET /api/auth/session`
- `GET /api/strategy`
- `GET /api/research`
- `GET /api/research?latest=true` (latest cached sample per source)
- `GET /api/explainability`
- `GET /api/adaptive`
- `GET /api/capabilities`
- `GET /api/autobalance`
- `GET /api/streams`
- `GET /api/vault`
- `GET /api/funds?currency=BTC&network=BTC`
- `GET /api/workers`
- `GET /api/auth/session`

### Market APIs

- `POST /api/market/quote`
- `POST /api/market/tick`
- `POST /api/market/bar`

### Order API

- `POST /api/orders`

Required JSON fields:

```json
{
  "pair": "BTC_USD",
  "side": "buy",
  "order_type": "market",
  "qty": "0.001",
  "idempotency_key": "unique-key"
}
```

Optional:

```json
{
  "limit_price": "50000"
}
```

### Operator actions

- `POST /api/actions/arm-paper`
- `POST /api/actions/disarm-paper`
- `POST /api/actions/snapshot`
- `POST /api/actions/cancel-all`
- `POST /api/actions/flatten`
- `POST /api/actions/start-strategy`
- `POST /api/actions/stop-strategy`
- `POST /api/actions/run-walk-forward`
- `POST /api/actions/activate-live`
- `POST /api/actions/drop-observe`
- `POST /api/actions/lock-conservative`
- `POST /api/actions/reset-autobalance`
- `POST /api/actions/pause-stream`
- `POST /api/actions/resume-stream`
- `POST /api/actions/approve-vault`
- `POST /api/actions/reject-vault`
- `POST /api/auth/session`
- `POST /api/auth/logout`

All mutation requests require JSON.

The other action routes currently accept a reason as required by the common
route contract.

### API error behavior

- Invalid JSON/object shape: HTTP 400
- Missing fields: HTTP 400
- Unknown action: HTTP 404
- Risk, idempotency, adapter, and live-gate rejection: HTTP 409
- Reconciliation adapter failure: HTTP 503

## 10. Configuration

Copy `.env.example` to `.env` for local use.

```powershell
Copy-Item .env.example .env
```

### Core configuration

```dotenv
CRYPTOCOM_MODE=observe
CRYPTOCOM_HOST=127.0.0.1
CRYPTOCOM_HUB_PORT=5080
CRYPTOCOM_WAITRESS_THREADS=8
CRYPTOCOM_DB_PATH=data/cryptocom_ops.db
CRYPTOCOM_SNAPSHOT_DIR=snapshots
```

### Live gates

```dotenv
CRYPTOCOM_LIVE_ENABLED=false
CRYPTOCOM_ENDPOINT_VERIFIED=false
CRYPTOCOM_BASE_URL=https://exchange-api.crypto.com
CRYPTOCOM_API_KEY=
CRYPTOCOM_API_SECRET=
CRYPTOCOM_PAIRS=BTC_USD
CRYPTOCOM_RESEARCH_ENABLED=true
CRYPTOCOM_RESEARCH_INTERVAL_SECONDS=10
CRYPTOCOM_RESEARCH_STALE_SECONDS=1800
CRYPTOCOM_RESEARCH_TIMEOUT_SECONDS=8
CRYPTOCOM_RESEARCH_DOMAINS=api.coingecko.com,query1.finance.yahoo.com,feeds.finance.yahoo.com,www.ecb.europa.eu,www.sec.gov,www.reddit.com
CRYPTOCOM_PROFIT_VAULT_ENABLED=true
CRYPTOCOM_PROFIT_VAULT_INTERVAL_SECONDS=60
CRYPTOCOM_PROFIT_VAULT_THRESHOLDS=100,250,500
CRYPTOCOM_PROFIT_VAULT_SKIM_PERCENTAGES=0.10,0.15,0.20

# Optional private remote control
CRYPTOCOM_REMOTE_AUTH_ENABLED=false
CRYPTOCOM_REMOTE_READ_TOKEN=
CRYPTOCOM_REMOTE_OPERATOR_TOKEN=
CRYPTOCOM_REMOTE_SESSION_SECRET=
CRYPTOCOM_REMOTE_SESSION_TTL_SECONDS=28800

# Ryzen-aware worker pools and host load guard
CRYPTOCOM_WORKER_CAP=4
CRYPTOCOM_RESEARCH_WORKERS=2
CRYPTOCOM_FEATURE_WORKERS=1
CRYPTOCOM_AUTOBALANCE_WORKERS=1
CRYPTOCOM_OMS_WORKERS=1
CRYPTOCOM_CPU_AFFINITY=
CRYPTOCOM_PROCESS_PRIORITY=normal
CRYPTOCOM_HOST_LOAD_GUARD_ENABLED=true
CRYPTOCOM_HOST_CPU_THRESHOLD=85
CRYPTOCOM_HOST_MEMORY_THRESHOLD=85
CRYPTOCOM_HOST_TEMP_THRESHOLD=90
CRYPTOCOM_RESEARCH_CONCURRENCY_FLOOR=1
CRYPTOCOM_RESEARCH_CONCURRENCY_CEILING=4

# Termux mirror mode (never live)
CRYPTOCOM_MIRROR_READ_ONLY=false

```

The base URL is validated as HTTPS on `api.crypto.com` or
`exchange-api.crypto.com`.
Credentials are never included in startup snapshots or config payloads.
Live activation requires credentials and a non-mirror instance. Connectivity,
trade permission, research freshness, reconciliation, and risk limits do not
block live activation or submission.

### Reloading the local dashboard

Restart the hub from this workspace after confirming it is in OBSERVE mode,
then open `http://127.0.0.1:5080/` and use Ctrl+F5 to bypass the browser cache.
Restarting clears reconciliation readiness; it does not delete the database,
credentials, audit records, or account history. Do not delete these files to
refresh the site.

### Risk limits

These settings apply to paper orders; they do not limit live orders.

```dotenv
CRYPTOCOM_MAX_NOTIONAL_PER_ORDER=100
CRYPTOCOM_MAX_OPEN_ORDERS=3
CRYPTOCOM_MAX_POSITION_CONCENTRATION=0.50
CRYPTOCOM_PRICE_BAND_BPS=100
CRYPTOCOM_MINIMUM_BALANCE_BUFFER=10
CRYPTOCOM_MAX_ORDER_RATE_PER_MINUTE=10
CRYPTOCOM_DAILY_DRAWDOWN_CAP=0.05
CRYPTOCOM_CONSECUTIVE_LOSS_LOCKOUT=3
CRYPTOCOM_STALE_DATA_SECONDS=30
```

Configuration validation rejects:

- Non-finite numeric values
- Non-positive required limits
- Invalid host
- Invalid mode
- Missing live credentials and invalid mirror-mode combinations
- Position concentration above `1`
- Daily drawdown cap above `1`
- Price band above `10000` bps
- Negative or non-finite paper latency

### Paper simulation

```dotenv
CRYPTOCOM_PAPER_SLIPPAGE_BPS=5
CRYPTOCOM_PAPER_LATENCY_SECONDS=0
CRYPTOCOM_PAPER_FEE_BPS=10
```

## 11. Snapshots and Offline Review

`python server.py` starts the periodic snapshot worker.

Each `run_once()` creates:

- SQLite backup
- JSON state export
- JSONL audit ledger
- JSONL risk ledger
- Orders CSV
- Fills CSV
- Positions CSV
- Balances CSV

Snapshot output defaults to:

```text
snapshots/
```

The current snapshot service writes a new timestamped set for every run.

## 12. Start and Verification

### Create environment

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### Start the hub

```powershell
python server.py
```

Open:

```text
http://127.0.0.1:5080/
```

### Run tests

```powershell
python -m unittest discover -s tests -v
```

### Compile sources

```powershell
python -m compileall -q cryptocom_ops_hub main.py server.py
```

### Current verification result

The isolated Crypto.com test suite covers:

- OBSERVE startup and live gate failure
- Paper order flow and idempotency
- Invalid numeric/order inputs
- Unfunded sell rejection
- Reconciliation readiness reset on failure and restart
- Controlled mock-server HMAC-SHA256 auth signing
- Timeout handling
- Recovery after repeated exchange request failures
- Reconciliation drift detection
- Idempotent retry submission
- Mock order acknowledgements, orderbook, and paginated trade recovery
- Partial-fill application, atomic recovery, and duplicate replay
- Pending cancel-all acknowledgements and blocked live flatten
- Strategy-loop execution under risk limits
- Dashboard control endpoints and readiness handshake
- External research worker/cache and freshness
- Adaptive scoring and explainability logging
- Walk-forward weights and rollback
- Unsupported live equity execution fail closed handshake
- Local `.env` plug-and-play loading handshake
- Gradual autobalancer ramp, profit-decline step-down, and floor lock
- Stale-data dampening and stream separation/filtering
- Rolling-drawdown snapback to conservative floor
- Profit-vault skim math and vault-excluded active sizing
- Explicit Approve/Reject reinvestment transitions
- Remote auth role/CSRF/confirmation enforcement
- Worker pool and host-load guard behavior
- Termux mirror lease and read-only gate
- OBSERVE mutation blocking with live quotes/scoring
- Live routing with unverified trade permission and reconciliation
- LIVE_ARMED activation and explicit transition
- Dedicated 5080 port default and occupied-port guard
- Waitress thread configuration and `/api/ping`
- Remote token-auth CSRF mutation protection
- Deposit address/network/history sync and fiat fallback
- Live activity buffer cap, ordering, API, research, and reconciliation events
- Zero withdrawal route/method exposure

## 13. Project File Map

```text
Workspace root/
|-- README.md
|-- main.py
|-- server.py
|-- requirements.txt
|-- .env.example
|-- .gitignore
|-- cryptocom_ops_hub/
|   |-- __init__.py
|   |-- config.py
|   |-- db.py
|   |-- adapters.py
|   |-- oms.py
|   |-- risk.py
|   |-- app.py
|   |-- snapshots.py
|   `-- templates/
|       `-- diagnostics.html
|-- tests/
|   `-- test_cryptocom_ops_hub.py
`-- _archive/
    `-- legacy Pantheon provenance files
```

Runtime directories that are intentionally ignored:

```text
.env
data/
snapshots/
logs/
.venv/
```

## 14. Repository and Worktree Notes

The repository root is the current workspace directory.

The Git repository is reported as:

```text
blackbasilisk42/Pantheon_Studios
```

The current worktree contains many unrelated legacy deletions from the
original Pantheon layout, plus untracked Crypto.com files. Those unrelated changes
must not be reverted or deleted without explicit approval.

The Crypto.com runtime files are under `cryptocom_ops_hub/` and
`tests/test_cryptocom_ops_hub.py`.

## 15. Resume Point After a Disconnect

Resume from the next incomplete item in this order:

1. Establish a trustworthy exchange-clock check and a verifiable trade-key
   permission process without inventing successful results.
2. Verify nonempty order and trade responses and asynchronous order/cancel
   behavior against the real service or an authorized exchange sandbox.
3. Finish balance/position drift and reference-price/slippage accounting.
4. Implement confirmed live cancellation and safe live flatten.
5. Complete daily drawdown, loss lockout, and crash/restart drills.
6. Run an extended paper soak.
7. Only after explicit sign-off, perform minimal-capital live verification.

These checks remain recommended before live trading but are not enforced
by the live-order path.

## 16. Dedicated Port, Waitress, and Private Remote Access

The hub uses `CRYPTOCOM_HUB_PORT=5080` by default and remains bound to
`127.0.0.1`. Startup checks the port before building the app and exits with a
clear error when it is already in use.

Production serving uses Waitress with `CRYPTOCOM_WAITRESS_THREADS=8`.
The default thread count keeps mobile/UI polling separate from OMS and
research worker pools.

Start the service:

```powershell
python server.py
```

Or launch the auto-restarting Windows service wrapper:

```powershell
.\scripts\start_hub_service.ps1
```

The wrapper restarts after a crash with exponential backoff and records
service start, exit, uptime, and restart events in the Diagnostics stream.

### Private remote access

The Flask host remains `127.0.0.1`. Do not expose it with a public firewall
port. For remote phone/laptop control, use one of:

- Tailscale or WireGuard to reach the tower's loopback-bound service.
- An SSH tunnel:

```powershell
ssh -N -L 5080:127.0.0.1:5080 tower-host
```

Then open `http://127.0.0.1:5080/` on the laptop or phone browser.

When `CRYPTOCOM_REMOTE_AUTH_ENABLED=true`, quick checks use a read-only token
and high-risk actions use an operator token plus session CSRF. Operator actions
require `confirmation=CONFIRM` and are recorded in `audit_log`.

Termux mirror sync:

```sh
TOWER_HOST=tower-host \
TOWER_REPO=/path/to/current-workspace \
TERMUX_MIRROR=/data/data/com.termux/files/home/cryptocom-mirror \
sh scripts/sync_termux_mirror.sh
```

PowerShell counterpart:

```powershell
.\scripts\sync_termux_mirror.ps1 `
  -TowerHost tower-host `
  -TowerRepo /path/to/current-workspace `
  -TermuxMirror C:\termux-mirror
```

The sync verifies a tower-issued writer lease before copying sanitized
snapshots/config/code. The mirror writes `CRYPTOCOM_MIRROR_READ_ONLY=true`;
live mode is rejected by configuration validation. The mirror is offline
inspection/recovery only and never becomes a second order executor.

Never expose `5080` through raw router port forwarding. Use Tailscale,
WireGuard, or an SSH tunnel so the Flask listener remains loopback-only.

Create/renew the tower lease:

```powershell
python scripts/create_tower_lease.py `
  --path data/tower_writer_lease.json `
  --ttl-seconds 3600
```

## 17. Phase Plan

### Phase 1: Workspace and skeleton

- Completed:
  - Crypto.com workspace layout
  - Pinned dependencies
  - OBSERVE-default config
  - 127.0.0.1 Flask shell
  - Health/state endpoints

### Phase 2: Data, paper engine, and ledger

- Completed:
  - SQLite schema
  - Paper adapter
  - Fixture replay via quote/tick/bar APIs
  - Simulated fills
  - Basic reconciliation
  - Snapshot/export logic

### Phase 3: Risk gates and ops hub

- Mostly completed:
  - Pre-trade checks
  - Diagnostics UI
  - Append-only audit trail
  - Persisted reconciliation diagnostics
- Remaining:
  - Complete reconciliation state updates
  - Cancel-all and flatten controls
  - Daily drawdown and loss-lockout transitions

### Phase 4: Drills and controlled cutover

- Not yet completed:
  - Disconnect/timeout drills
  - Duplicate-order retry drills
  - Crash/restart recovery
  - Extended paper soak
  - Minimal-capital live verification

## 18. Collaboration and Change Rules

- Make one concrete deliverable or file per step.
- State exact paths before edits.
- Do not run unrelated destructive commands.
- Do not revert unrelated worktree changes.
- Keep AI/Copilot usage targeted to explicit scoped edits.
- Preserve the existing project style and helpers.
- Validate every change with the smallest relevant test command.
- Do not silently default invalid input or failure.
- Restore and verify live-order safeguards before production use.
- Never add an LLM dependency to the trading path.

## 19. Quick Handoff Summary

The project has a working local OBSERVE-mode Flask hub, SQLite persistence,
paper simulation, basic reconciliation, risk checks,
snapshot/export support, and focused tests.

Live orders are not blocked by readiness checks or risk caps. Exchange-clock
and trade-permission verification, reconciliation, and recovery remain
incomplete. Mock tests do not prove a working live lifecycle.
