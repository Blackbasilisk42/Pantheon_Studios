#!/usr/bin/env sh
set -eu

TOWER_HOST="${TOWER_HOST:?set TOWER_HOST}"
TOWER_REPO="${TOWER_REPO:?set TOWER_REPO}"
TERMUX_MIRROR="${TERMUX_MIRROR:?set TERMUX_MIRROR}"
LEASE_REMOTE="${LEASE_REMOTE:-$TOWER_REPO/data/tower_writer_lease.json}"
LEASE_LOCAL="$TERMUX_MIRROR/tower_writer_lease.json"

mkdir -p "$TERMUX_MIRROR/code" "$TERMUX_MIRROR/snapshots"
ssh "$TOWER_HOST" "test -f '$LEASE_REMOTE' && cat '$LEASE_REMOTE'" \
  > "$LEASE_LOCAL"
python3 scripts/verify_mirror_lease.py "$LEASE_LOCAL"

rsync -az --delete \
  --exclude '.env' \
  --exclude '.env.*' \
  --exclude 'data/' \
  --exclude 'snapshots/' \
  --exclude '__pycache__/' \
  --exclude '*.pyc' \
  "$TOWER_HOST:$TOWER_REPO/" "$TERMUX_MIRROR/code/"

rsync -az \
  "$TOWER_HOST:$TOWER_REPO/snapshots/" \
  "$TERMUX_MIRROR/snapshots/"

rsync -az \
  "$TOWER_HOST:$TOWER_REPO/.env.example" \
  "$TERMUX_MIRROR/.env.example"

cat > "$TERMUX_MIRROR/.env" <<'EOF'
CRYPTOCOM_MODE=paper
CRYPTOCOM_LIVE_ENABLED=false
CRYPTOCOM_ENDPOINT_VERIFIED=false
CRYPTOCOM_MIRROR_READ_ONLY=true
CRYPTOCOM_HOST=127.0.0.1
EOF

printf '%s\n' "mirror read-only" > "$TERMUX_MIRROR/MIRROR_READ_ONLY"
printf '%s\n' "Termux mirror sync complete: $TERMUX_MIRROR"
