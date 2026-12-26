from datetime import datetime, timedelta, timezone
from pathlib import Path
import argparse
import json
import secrets


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--path", required=True)
    parser.add_argument("--ttl-seconds", type=int, default=3600)
    parser.add_argument("--writer-id", default="tower")
    args = parser.parse_args()
    if args.ttl_seconds <= 0:
        parser.error("ttl-seconds must be positive")
    expires_at = datetime.now(timezone.utc) + timedelta(
        seconds=args.ttl_seconds
    )
    payload = {
        "authority": "tower",
        "writer_role": "single_writer",
        "writer_id": args.writer_id,
        "lease_id": secrets.token_hex(16),
        "expires_at": expires_at.isoformat(),
    }
    path = Path(args.path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    print(f"tower writer lease created: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
