"""
Operator CLI for artifact store verification, malformed DB inspection, and explicit cleanup (RB-05 / RB-06 / CP-01.6E).

Read-only audit usage (never modifies leases or blobs):
  python -m app.persistence.audit --deep
  python -m app.persistence.audit --list-malformed-rows

Explicit cleanup / recovery usage (run ONLY after operator verification):
  python -m app.persistence.audit --prune
  python -m app.persistence.audit --recover-lease <lease_id> --confirm-owner-dead
"""
from __future__ import annotations

import argparse
import json
import sys

from app.persistence import artifacts, db


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit and explicitly maintain content-addressed SAR PNG artifacts.")
    parser.add_argument("--deep", action="store_true", help="Verify full SHA-256 hashes of every stored blob (read-only).")
    parser.add_argument(
        "--list-malformed-rows",
        action="store_true",
        help="List investigation IDs with malformed `data_json` or artifact metadata.",
    )
    parser.add_argument(
        "--prune",
        action="store_true",
        help="Explicitly run retention pruning and unlocked dead orphan cleanup (modifies disk state).",
    )
    parser.add_argument(
        "--recover-lease",
        default=None,
        help="Explicitly recover an abandoned lease ID after confirming owner PID is dead.",
    )
    parser.add_argument(
        "--confirm-owner-dead",
        action="store_true",
        help="Required confirmation for --recover-lease after verifying owning OS PID has exited.",
    )
    parser.add_argument("--artifacts-dir", default=None, help="Override configured ARTIFACTS_DIR.")
    args = parser.parse_args(argv)

    if args.recover_lease:
        rec = artifacts.recover_abandoned_lease(
            args.recover_lease,
            args.artifacts_dir,
            confirm_owner_dead=bool(args.confirm_owner_dead),
        )
        out: dict = {"recovered_lease": rec}
        if args.prune:
            out["prune"] = artifacts.prune_artifacts(args.artifacts_dir, deep_verify=bool(args.deep))
        else:
            out["audit"] = artifacts.audit_artifacts(args.artifacts_dir, deep=bool(args.deep))
        print(json.dumps(out, indent=2, default=str))
        return 0

    if args.prune:
        out = {
            "prune": artifacts.prune_artifacts(args.artifacts_dir, deep_verify=bool(args.deep)),
        }
        status_key = "prune"
    else:
        out = {
            "audit": artifacts.audit_artifacts(args.artifacts_dir, deep=bool(args.deep)),
        }
        status_key = "audit"
    if args.list_malformed_rows:
        out["malformed_rows"] = db.find_malformed_investigation_rows()
    print(json.dumps(out, indent=2, default=str))
    audit_res = out[status_key]
    status = audit_res.get("status")
    has_malformed = bool(out.get("malformed_rows"))
    if audit_res.get("retention_blocked") or status == "ABORTED_REFERENCE_LOOKUP_FAILED":
        return 2
    if status != "OK" or has_malformed:
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
