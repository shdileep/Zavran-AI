"""
Zavran AI — Encrypted Backup & Disaster Recovery CLI
---------------------------------------------------
Supports creating AES-256-GCM encrypted snapshots, verifying SHA-256 checksums,
listing snapshots, performing dry-run or staging/live SQLite restores, and
running retention expiration purges.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from backend.database import purge_expired_retention_records
from backend.services.audit_logger import log_audit_event
from backend.services.backup_recovery import (
    create_backup,
    list_backups,
    restore_backup,
    verify_backup,
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Zavran AI encrypted backup and disaster recovery utility."
    )
    parser.add_argument("--backup", action="store_true", help="Create a new encrypted backup snapshot.")
    parser.add_argument("--reason", default="cli_manual", help="Reason label recorded in backup metadata.")
    parser.add_argument("--actor", default="cli_operator", help="Operator ID recorded in audit logs.")
    parser.add_argument("--verify", metavar="BACKUP_ID", help="Verify checksum and decryption of a backup.")
    parser.add_argument("--restore", metavar="BACKUP_ID", help="Restore a verified backup snapshot.")
    parser.add_argument(
        "--target",
        metavar="SQLITE_PATH",
        default=None,
        help="Optional staging SQLite destination path for non-destructive restore testing.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Validate restore archive without writing DB.")
    parser.add_argument("--list", action="store_true", help="List available encrypted backup snapshots.")
    parser.add_argument(
        "--purge-retention",
        action="store_true",
        help="Purge records whose data retention window has expired.",
    )

    args = parser.parse_args()

    if args.backup:
        result = create_backup(reason=args.reason, created_by=args.actor)
        print(json.dumps(result, indent=2, default=str))
        return 0 if result.get("success", True) else 1

    if args.verify:
        result = verify_backup(args.verify)
        print(json.dumps(result, indent=2, default=str))
        return 0 if result.get("valid") else 1

    if args.restore:
        result = restore_backup(
            args.restore,
            target_sqlite_path=args.target,
            dry_run=args.dry_run,
            actor_user_id=args.actor,
        )
        print(json.dumps(result, indent=2, default=str))
        ok = bool(result.get("restored") or (args.dry_run and result.get("valid")))
        return 0 if ok else 1

    if args.list:
        print(json.dumps(list_backups(), indent=2, default=str))
        return 0

    if args.purge_retention:
        result = purge_expired_retention_records()
        log_audit_event(
            action="RETENTION_PURGED",
            actor_user_id=args.actor,
            actor_role="admin",
            resource_type="retention",
            metadata=result,
        )
        print(json.dumps(result, indent=2, default=str))
        return 0

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
