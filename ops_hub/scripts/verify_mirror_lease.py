from datetime import datetime, timezone
from pathlib import Path
import json
import sys


def verify_lease(path: Path) -> dict[str, object]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload.get("authority") != "tower":
        raise ValueError("lease authority must be tower")
    if payload.get("writer_role") != "single_writer":
        raise ValueError("lease must grant single_writer")
    expires_at = datetime.fromisoformat(
        str(payload.get("expires_at", "")).replace("Z", "+00:00")
    )
    if expires_at <= datetime.now(timezone.utc):
        raise ValueError("writer lease is expired")
    if not payload.get("lease_id"):
        raise ValueError("lease_id is required")
    return payload


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: verify_mirror_lease.py <lease.json>", file=sys.stderr)
        return 2
    try:
        lease = verify_lease(Path(sys.argv[1]))
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(f"mirror lease rejected: {error}", file=sys.stderr)
        return 1
    print(
        "mirror lease valid "
        f"lease_id={lease['lease_id']} "
        f"expires_at={lease['expires_at']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
