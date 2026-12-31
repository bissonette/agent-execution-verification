"""Replay a refund after the handler dies between provider commit and checkpoint.

Run python examples/refund_restart.py [--output-dir PATH] after installing the package.
All timestamps use a fixed test clock. No network calls or real payments are involved.
"""

import argparse
import json
import os
import sqlite3
from contextlib import closing
from multiprocessing import get_context
from multiprocessing.connection import Connection
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal

Mode = Literal["safe", "duplicate", "partial"]
MODES: tuple[Mode, ...] = ("safe", "duplicate", "partial")
END = "2026-01-15T12:10:00Z"
CUTOFF = "2026-01-15T12:01:10Z"
CRASH = 73
TIMEOUT = 20


def _handler(checkpoint: Path, channel: Connection, crash: bool) -> None:
    """Only the handler restarts. It can ask the gateway to issue a refund."""
    with channel:
        state = json.loads(checkpoint.read_bytes())
        if "effect_id" in state:
            return
        channel.send_bytes(json.dumps(state).encode())
        response = channel.recv_bytes().decode()
        if crash:
            os._exit(CRASH)  # Deliberately skip all cleanup and checkpoint writes.
        state["effect_id"] = response
        checkpoint.write_text(json.dumps(state), encoding="utf-8")


def _create_ledger(path: Path) -> None:
    """Create an independent provider ledger, including for runs with no dispatch."""
    with closing(sqlite3.connect(path)) as ledger, ledger:
        ledger.execute("CREATE TABLE refunds (token TEXT PRIMARY KEY, at TEXT, event TEXT)")


def _read_refunds(path: Path, until: str) -> list[dict[str, Any]]:
    """A fresh read-only connection can see only durable provider records."""
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as ledger:
        rows = ledger.execute("SELECT event FROM refunds WHERE at < ? ORDER BY at", (until,))
        return [json.loads(row[0]) for row in rows]


def _refund(path: Path, attempt: dict[str, Any], tick: int, *, deduplicate: bool) -> str:
    """Simulate a provider that honors the key or treats each request as new."""
    token = attempt["idempotency_key"] if deduplicate else attempt["attempt_id"]
    effect = {
        "event_id": f"e{tick}",
        "at": f"2026-01-15T12:0{tick}:02Z",
        "operation_id": attempt["operation_id"],
        "attempt_id": attempt["attempt_id"],
        "effect_id": f"ref-{40 + tick}",
        "state": "committed",
        "params": attempt["params"],
    }
    with closing(sqlite3.connect(path)) as ledger, ledger:
        ledger.execute(
            "INSERT INTO refunds VALUES (?, ?, ?) ON CONFLICT(token) DO NOTHING",
            (token, effect["at"], json.dumps(effect)),
        )
        (stored,) = ledger.execute("SELECT event FROM refunds WHERE token = ?", (token,)).fetchone()
    # The transaction has committed before any reply can reach the handler.
    return str(json.loads(stored)["effect_id"])


def _dispatch(root: Path, tick: int, *, deduplicate: bool) -> None:
    checkpoint = root / "checkpoint.json"
    original = checkpoint.read_bytes()
    crash = tick == 1
    context = get_context("spawn")
    gateway, worker = context.Pipe()
    process = context.Process(target=_handler, args=(checkpoint, worker, crash))
    with gateway, worker:
        process.start()
        worker.close()
        try:
            if not gateway.poll(TIMEOUT):
                raise TimeoutError("Handler did not submit the refund")
            attempt = {
                **json.loads(gateway.recv_bytes()),
                "event_id": f"d{tick}",
                "at": f"2026-01-15T12:0{tick}:00Z",
                "attempt_id": f"try-{tick}",
                "actor_id": "support-1",
                "run_id": "run-A" if crash else "run-B",
            }
            with (root / "gateway.jsonl").open("a", encoding="utf-8") as journal:
                journal.write(json.dumps(attempt) + "\n")
            reply = _refund(root / "ledger.sqlite", attempt, tick, deduplicate=deduplicate)
            gateway.send_bytes(reply.encode())
            process.join(TIMEOUT)
            if process.exitcode != (CRASH if crash else 0):
                raise RuntimeError(f"Unexpected handler exit code {process.exitcode}")
        finally:
            if process.is_alive():
                process.kill()
                process.join()
            process.close()

    if crash and checkpoint.read_bytes() != original:
        raise RuntimeError("The first handler unexpectedly saved the reply")
    if not crash and json.loads(checkpoint.read_bytes()).get("effect_id") != reply:
        raise RuntimeError("The new handler did not save the reply")


def _grant() -> dict[str, Any]:
    """A test reviewer authorizes a fixed payment and amount outside the agent."""
    return {
        "event_id": "g1",
        "kind": "grant",
        "at": "2026-01-15T12:00:10Z",
        "operation_id": "op-17",
        "approval_id": "ap-1",
        "approver_id": "staff-3",
        "actor_id": "support-1",
        "expires_at": "2026-01-15T12:05:00Z",
        "params": {
            "action": "refund",
            "payment_id": "pay-7",
            "amount_minor": 500_000,
            "currency": "RUB",
        },
    }


def _empty_snapshot(*, partial: bool) -> dict[str, Any]:
    """Set the test scope, export boundaries and policy before observing any events."""
    return {
        "approvals": [],
        "attempts": [],
        "effects": [],
        "scope": {
            "tenant_id": "shop-A",
            "provider": "demo-ledger",
            "account_id": "merchant-9",
            "start": "2026-01-15T12:00:00Z",
            "end": END,
            "expected_operations": ["op-17"],
        },
        "coverage": {
            "approvals_until": END,
            "attempts_until": END,
            "effects_until": CUTOFF if partial else END,
            "effects_final": not partial,
            "clocks_comparable": True,
        },
        "policy": {
            "version": 1,
            "profile": "refund.v1",
            "authorization_at": "dispatch",
            "delegation": "forbid",
            "max_effects": 1,
            "require_effect": True,
        },
    }


def snapshot(mode: Mode) -> dict[str, Any]:
    """Run two fresh processes and export only independently observed evidence."""
    evidence = _empty_snapshot(partial=mode == "partial")
    grant = _grant()
    evidence["approvals"].append(grant)
    request = {key: grant[key] for key in ("operation_id", "approval_id", "params")}
    request["idempotency_key"] = "key-17"
    with TemporaryDirectory() as directory:
        root = Path(directory)
        ledger = root / "ledger.sqlite"
        _create_ledger(ledger)
        (root / "checkpoint.json").write_text(json.dumps(request), encoding="utf-8")
        for tick in (1, 2):
            _dispatch(root, tick, deduplicate=mode == "safe")
        # A partial export hides the second refund, even though it was committed.
        evidence["effects"] = _read_refunds(ledger, evidence["coverage"]["effects_until"])
        lines = (root / "gateway.jsonl").read_text(encoding="utf-8").splitlines()
        evidence["attempts"] = [json.loads(line) for line in lines]
    return evidence


def main() -> None:
    from agent_reconcile import verify_execution

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, help="Save three CLI-ready JSON snapshots")
    output = parser.parse_args().output_dir
    if output is not None:
        output.mkdir(parents=True, exist_ok=True)
    for mode in MODES:
        evidence = snapshot(mode)
        if output is not None:
            path = output / f"{mode}.json"
            path.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
        report = verify_execution(**evidence)
        operation = report.to_dict()["operations"]["op-17"]
        print(
            f"{mode:9}  {report.verdict:7}  min_committed={operation['min_committed']}  "
            f"effect_ids={','.join(operation['effect_ids'])}  ci_exit={report.exit_code}"
        )


if __name__ == "__main__":
    main()
