param(
    [Parameter(Mandatory=$true)][string]$TowerHost,
    [Parameter(Mandatory=$true)][string]$TowerRepo,
    [Parameter(Mandatory=$true)][string]$TermuxMirror,
    [string]$LeaseRemote = "$TowerRepo/data/tower_writer_lease.json"
)

$ErrorActionPreference = "Stop"
New-Item -ItemType Directory -Force -Path `
    "$TermuxMirror/code", "$TermuxMirror/snapshots" | Out-Null

$leaseLocal = Join-Path $TermuxMirror "tower_writer_lease.json"
ssh $TowerHost "test -f '$LeaseRemote' && cat '$LeaseRemote'" |
    Set-Content -Encoding utf8 $leaseLocal
python scripts/verify_mirror_lease.py $leaseLocal
if ($LASTEXITCODE -ne 0) {
    throw "Mirror writer lease verification failed."
}

scp -r "${TowerHost}:${TowerRepo}/cryptocom_ops_hub" `
    "$TermuxMirror/code/"
scp -r "${TowerHost}:${TowerRepo}/scripts" `
    "$TermuxMirror/code/"
scp -r "${TowerHost}:${TowerRepo}/tests" `
    "$TermuxMirror/code/"
scp "${TowerHost}:${TowerRepo}/main.py" `
    "${TowerHost}:${TowerRepo}/server.py" `
    "${TowerHost}:${TowerRepo}/requirements.txt" `
    "${TowerHost}:${TowerRepo}/README.md" `
    "$TermuxMirror/code/"
scp "${TowerHost}:${TowerRepo}/.env.example" `
    "$TermuxMirror/.env.example"
scp "${TowerHost}:${TowerRepo}/snapshots/*.db" `
    "$TermuxMirror/snapshots/"

@"
CRYPTOCOM_MODE=paper
CRYPTOCOM_LIVE_ENABLED=false
CRYPTOCOM_ENDPOINT_VERIFIED=false
CRYPTOCOM_MIRROR_READ_ONLY=true
CRYPTOCOM_HOST=127.0.0.1
"@ | Set-Content -Encoding utf8 "$TermuxMirror/.env"
"mirror read-only" | Set-Content -Encoding utf8 `
    "$TermuxMirror/MIRROR_READ_ONLY"

Write-Host "Termux mirror sync complete: $TermuxMirror"
