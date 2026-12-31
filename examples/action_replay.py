"""Replay five synthetic actions after losing the provider's first reply.

Run python -m examples.action_replay. Only a temporary SQLite database is changed.
"""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal

from agent_reconcile import verify_execution

from .refund_restart import _empty_snapshot, _grant

Mode = Literal["safe", "duplicate", "tampered", "replaced", "partial"]
SCENARIOS: dict[str, Mode] = {
    "email.send": "duplicate",
    "file.delete": "replaced",
    "access.change": "tampered",
    "github.issue.create": "duplicate",
    "github.issue.update": "partial",
}
TARGETS: dict[str, dict[str, str | int]] = {
    "email.send": {
        "sender_id": "mailbox-3", "recipient_id": "contact-8", "message_version_id": "message-v2",
    },
    "file.delete": {
        "storage_id": "store-3", "object_id": "object-9", "version_id": "version-7",
    },
    "access.change": {
        "resource_id": "project-4", "principal_id": "user-2",
        "previous_role": "viewer", "new_role": "editor",
    },
    "github.issue.create": {
        "repository_id": "repo-6", "title_version_id": "title-v1", "body_version_id": "body-v1",
    },
    "github.issue.update": {
        "repository_id": "repo-6", "issue_number": 52, "expected_revision": "rev-3",
        "title_version_id": "title-v2", "body_version_id": "body-v2", "state": "closed",
    },
}


def _send(path: Path, request: dict[str, Any], tick: int, *, deduplicate: bool) -> str:
    """Commit a receipt before returning. Identical retries keep the original dispatch ID."""
    params = request["params"]
    token = request["idempotency_key"] if deduplicate else None
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute("SELECT event FROM receipts WHERE token = ?", (token,)).fetchone()
        if previous:
            receipt = json.loads(previous[0])
            if receipt["params"] == params:
                return str(receipt["effect_id"])
            # A changed request under an existing key is refused and logged separately.
            token = None
        accepted = previous is None
        if accepted and params["action"] == "file.delete":
            deleted = db.execute(
                "DELETE FROM objects WHERE storage = ? AND object = ? AND version = ?",
                (params["storage_id"], params["object_id"], params["version_id"]),
            )
            accepted = deleted.rowcount == 1
        event = {
            "event_id": f"e{tick}",
            "at": f"2026-01-15T12:0{tick}:02Z",
            "operation_id": request["operation_id"],
            "attempt_id": request["attempt_id"],
            "effect_id": f"receipt-{tick}",
            "state": "committed" if accepted else "failed",
            "params": params,
        }
        db.execute("INSERT INTO receipts VALUES (?, ?, ?)", (token, event["at"], json.dumps(event)))
    return str(event["effect_id"])


def snapshot(action: str, mode: Mode = "safe") -> dict[str, Any]:
    """Recover from the same authorized checkpoint, then export provider evidence."""
    if action not in SCENARIOS or mode not in ("safe", SCENARIOS[action]):
        raise ValueError("Unsupported action and replay mode")
    evidence = _empty_snapshot(partial=mode == "partial")
    operation = f"op-{action}-17"
    evidence["scope"].update(
        provider=f"demo-{action.split('.')[0]}",
        account_id="workspace-9",
        expected_operations=[operation],
    )
    evidence["policy"]["profile"] = f"{action}.v1"
    if mode == "partial":
        # The provider export ends just before the first receipt.
        evidence["coverage"]["effects_until"] = "2026-01-15T12:01:00Z"
    params = {"action": action, **TARGETS[action]}
    grant = {**_grant(), "operation_id": operation, "params": params}
    evidence["approvals"].append(grant)
    checkpoint = json.dumps({k: grant[k] for k in ("operation_id", "approval_id", "params")})

    with TemporaryDirectory() as directory:
        path = Path(directory) / "provider.sqlite"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE receipts (token TEXT UNIQUE, at TEXT, event TEXT)")
            if action == "file.delete":
                db.execute(
                    "CREATE TABLE objects (storage TEXT, object TEXT PRIMARY KEY, version TEXT)"
                )
                db.execute("INSERT INTO objects VALUES ('store-3', 'object-9', 'version-7')")

        for tick in (1, 2):
            # The first reply never reaches the checkpoint. The next worker reads it unchanged.
            request = json.loads(checkpoint)
            request.update(
                event_id=f"d{tick}",
                at=f"2026-01-15T12:0{tick}:00Z",
                actor_id="support-1",
                attempt_id=f"try-{tick}",
                run_id="run-A" if tick == 1 else "run-B",
                idempotency_key="key-17",
            )
            if tick == 2 and mode == "tampered":
                request["params"]["new_role"] = "admin"
            if tick == 2 and action == "file.delete":
                # Another writer reuses the same logical name for a new file.
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute("INSERT INTO objects VALUES ('store-3', 'object-9', 'version-8')")
                if mode == "replaced":
                    request["params"]["version_id"] = "version-8"
                    request["idempotency_key"] = "key-18"
            evidence["attempts"].append(request)
            _send(path, request, tick, deduplicate=mode != "duplicate")

        until = evidence["coverage"]["effects_until"]
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader:
            rows = reader.execute("SELECT event FROM receipts WHERE at < ? ORDER BY at", (until,))
            evidence["effects"] = [json.loads(row[0]) for row in rows]
    return evidence


def main() -> None:
    print(f"{'ACTION':22} {'REPLAY':10} {'VERDICT':8} {'MIN COMMITTED':>13}  FINDINGS")
    for action, scenario in SCENARIOS.items():
        for mode in ("safe", scenario):
            report = verify_execution(**snapshot(action, mode))
            count = report.operations[0].min_committed
            reasons = ", ".join(report.reason_codes) or "-"
            print(f"{action:22} {mode:10} {report.verdict:8} {count:13}  {reasons}")


if __name__ == "__main__":
    main()
