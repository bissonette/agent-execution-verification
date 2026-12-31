"""Verify a local execution snapshot and emit a redacted CI report."""

import argparse
import json
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, NoReturn

from ._suite import Suite
from .api import verify_execution
from .history import verify_refund_history
from .inputs import load_policy
from .models import InputError
from .opentelemetry import read_otlp_dispatches
from .providers import read_provider_events
from .refunds import read_refund_ledger


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        # argparse's default diagnostics can echo arbitrary command-line values.
        raise InputError("INVALID_ARGUMENTS", "See agent-reconcile verify --help.")


@dataclass(frozen=True, slots=True)
class _Options:
    source: Path
    policy: Path | None
    otlp: Path | None
    output: Path | None
    provider_events: Path | None = None
    refund_ledger: Path | None = None
    refund_history: Path | None = None
    refund_totals: Path | None = None


@dataclass(frozen=True, slots=True)
class _SuiteOptions:
    directory: Path
    junit: Path | None


def _arguments(argv: list[str] | None) -> _Options | _SuiteOptions:
    parser = _Parser(prog="agent-reconcile", allow_abbrev=False)
    commands = parser.add_subparsers(required=True, dest="command")
    verify = commands.add_parser(
        "verify", help="Check one action snapshot.", allow_abbrev=False
    )
    verify.add_argument("--input", type=Path, action="append", required=True, help="JSON snapshot")
    verify.add_argument("--policy", type=Path, action="append", help="External JSON or YAML policy")
    verify.add_argument(
        "--otlp", type=Path, action="append",
        help="One OTLP JSON trace request. Omit attempts from the snapshot.",
    )
    external = verify.add_mutually_exclusive_group()
    external.add_argument(
        "--provider-events", type=Path, action="append",
        help="SES or GitHub events JSON. Supply provider_context instead of effects.",
    )
    external.add_argument(
        "--refund-ledger", type=Path, action="append",
        help="Stripe or YooKassa list export. Supply provider_context instead of effects.",
    )
    external.add_argument(
        "--refund-history", type=Path, action="append", metavar="FILE",
        help="Ordered refund ledger reads. Omit effects, effect coverage and provider_context.",
    )
    verify.add_argument(
        "--refund-totals", type=Path, action="append", metavar="FILE",
        help="Independent totals per currency at the last read. Requires --refund-history.",
    )
    verify.add_argument("--report", type=Path, action="append", help="JSON report file")
    suite = commands.add_parser(
        "suite", help="Check a directory of independent snapshots.", allow_abbrev=False
    )
    suite.add_argument(
        "--input", type=Path, action="append", required=True,
        help="Directory of self-contained JSON snapshots, sorted by filename",
    )
    suite.add_argument("--junit", type=Path, action="append", help="Write redacted JUnit XML")
    args = parser.parse_args(argv)
    if any(isinstance(v, list) and len(v) > 1 for v in vars(args).values()):
        parser.error("Each option can only be supplied once.")
    if args.command == "suite":
        return _SuiteOptions(args.input[0], args.junit[0] if args.junit else None)
    if args.refund_totals and not args.refund_history:
        parser.error("--refund-totals requires --refund-history.")
    return _Options(
        source=args.input[0],
        policy=args.policy[0] if args.policy else None,
        otlp=args.otlp[0] if args.otlp else None,
        output=args.report[0] if args.report else None,
        provider_events=args.provider_events[0] if args.provider_events else None,
        refund_ledger=args.refund_ledger[0] if args.refund_ledger else None,
        refund_history=args.refund_history[0] if args.refund_history else None,
        refund_totals=args.refund_totals[0] if args.refund_totals else None,
    )


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise InputError("DUPLICATE_KEY", "Duplicate JSON object key.")
        result[key] = value
    return result


def _reject_constant(_value: str) -> NoReturn:
    raise InputError("INVALID_JSON", "Non-finite numbers are not JSON values.")


def _load_object(source: Path) -> dict[str, Any]:
    try:
        snapshot: object = json.loads(
            source.read_text(encoding="utf-8"),
            object_pairs_hook=_unique_keys,
            parse_constant=_reject_constant,
        )
    except InputError:
        raise
    except (ValueError, RecursionError) as exc:
        raise InputError("INVALID_JSON", "Expected a UTF-8 JSON document.") from exc

    if not isinstance(snapshot, dict):
        raise InputError("INVALID_INPUT", "Expected one JSON object.")
    return snapshot


def _load_snapshot(options: _Options) -> dict[str, Any]:
    snapshot = _load_object(options.source)
    policy = options.policy
    if ("policy" in snapshot) == (policy is not None):
        raise InputError("POLICY_SOURCE", "Supply exactly one policy.")
    if policy is not None:
        snapshot["policy"] = str(policy)
    elif not isinstance(snapshot["policy"], dict):
        # An untrusted snapshot cannot select a local file to read.
        raise InputError("INVALID_POLICY", "An inline policy must be an object.")
    required = {"scope", "coverage", "approvals", "policy"}
    if options.refund_history is not None:
        # Reject even false/null effect claims before OTLP fills in coverage defaults.
        coverage = snapshot.get("coverage")
        allowed = {"approvals_until", "attempts_until", "clocks_comparable"}
        if not isinstance(coverage, dict) or set(coverage) - allowed:
            raise InputError("INVALID_INPUT", "Only history reads can supply effect coverage.")
    elif options.provider_events is not None or options.refund_ledger is not None:
        required.add("provider_context")
    else:
        required.add("effects")
    if options.otlp is None:
        required.add("attempts")
    elif "expected_attempt_ids" in snapshot:
        required.add("expected_attempt_ids")
        if not isinstance(snapshot["expected_attempt_ids"], list):
            raise InputError("INVALID_MANIFEST", "Expected a gateway manifest array.")
    if set(snapshot) != required:
        raise InputError("INVALID_INPUT", "Unexpected or missing snapshot fields.")
    return snapshot


def _error(code: str) -> dict[str, Any]:
    return {"verdict": "ERROR", "exit_code": 3, "reason_codes": [code]}


def _verify(options: _Options) -> dict[str, Any]:
    try:
        snapshot = _load_snapshot(options)
        details: dict[str, Any] = {}
        external = options.provider_events or options.refund_ledger
        if options.otlp is not None or external is not None or options.refund_history is not None:
            snapshot["policy"] = load_policy(snapshot["policy"])
        if options.otlp is not None:
            batch = read_otlp_dispatches(
                _load_object(options.otlp),
                scope=snapshot["scope"],
                policy=snapshot["policy"],
                coverage=snapshot["coverage"],
                expected_attempt_ids=snapshot.pop("expected_attempt_ids", None),
            )
            snapshot.update(attempts=batch.attempts, coverage=batch.coverage)
            details["telemetry"] = {
                "gaps": list(batch.gaps),
                "missing_count": len(batch.missing_attempt_ids),
                "unexpected_count": len(batch.unexpected_attempt_ids),
            }
        if options.refund_history is not None:
            totals = _load_object(options.refund_totals) if options.refund_totals else None
            report = verify_refund_history(
                _load_object(options.refund_history), control_totals=totals, **snapshot
            )
            return {**report.to_dict(redact=True), **details}
        if external is not None:
            document = _load_object(external)
            settings = {
                "scope": snapshot["scope"],
                "policy": snapshot["policy"],
                "coverage": snapshot["coverage"],
                "context": snapshot.pop("provider_context"),
            }
            if options.refund_ledger is not None:
                export = read_refund_ledger(document, **settings)
            else:
                if set(document) != {"events"} or not isinstance(document["events"], list):
                    raise InputError("INVALID_PROVIDER_EVENT", "Expected one events array")
                export = read_provider_events(document["events"], **settings)
            snapshot.update(effects=export.effects, coverage=export.coverage)
            details["provider"] = {
                "gaps": list(export.gaps),
                "missing_count": len(export.missing_event_ids),
                "unexpected_count": len(export.unexpected_event_ids),
            }
        return {**verify_execution(**snapshot).to_dict(redact=True), **details}
    except InputError as exc:
        return _error(exc.code)
    except OSError:
        return _error("INPUT_IO_ERROR")


def _protect_inputs(output: Path, sources: Iterable[Path | None]) -> None:
    try:
        destination = output.resolve()
        for path in sources:
            if path is None:
                continue
            if destination == path.resolve() or (
                output.exists() and path.exists() and output.samefile(path)
            ):
                raise InputError("REPORT_IS_INPUT", "The report must not overwrite an input.")
    except RuntimeError as exc:  # pathlib before 3.13 raises this for symlink loops.
        raise InputError("REPORT_IO_ERROR", "Could not resolve a path.") from exc


def _write_report(output: Path, content: str) -> None:
    # Replace atomically so a reader never sees a partial report.
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(
            "w", dir=output.parent, encoding="utf-8", delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(content)
        temporary.replace(output)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _run_suite(options: _SuiteOptions) -> int:
    try:
        sources = sorted(
            (p for p in options.directory.iterdir() if p.suffix.lower() == ".json"),
            key=lambda p: p.name,
        )
        if any(p.is_symlink() or not p.is_file() for p in sources):
            raise InputError("INVALID_SUITE_INPUT", "Only regular snapshot files are supported")
    except OSError as exc:
        raise InputError("INPUT_IO_ERROR", "Could not read the snapshot directory") from exc
    if options.junit is not None:
        _protect_inputs(options.junit, sources)
        if options.junit.suffix.lower() == ".json":
            raise InputError("INVALID_REPORT_PATH", "JUnit output cannot be a JSON test input")
    suite = Suite.from_reports(_verify(_Options(p, None, None, None)) for p in sources)
    if options.junit is not None:
        _write_report(options.junit, suite.junit())
    print(json.dumps(suite.summary(), sort_keys=True))
    return suite.exit_code


def main(argv: list[str] | None = None) -> int:
    """Return 0 for PASS, 1 for FAIL, 2 for UNKNOWN, or 3 for ERROR."""
    try:
        options = _arguments(argv)
    except SystemExit as exc:  # argparse handles --help.
        return 0 if exc.code == 0 else 3
    except InputError as exc:
        print(json.dumps(_error(exc.code), sort_keys=True))
        return 3

    try:
        if isinstance(options, _SuiteOptions):
            return _run_suite(options)
        output = options.output
        if output is not None:
            _protect_inputs(
                output, (
                    options.source, options.policy, options.otlp,
                    options.provider_events, options.refund_ledger, options.refund_history,
                    options.refund_totals,
                )
            )
        result = _verify(options)
        content = json.dumps(result, sort_keys=True, allow_nan=False) + "\n"
        if output is None:
            sys.stdout.write(content)
        else:
            _write_report(output, content)
            print(result["verdict"], *result["reason_codes"])
        return int(result["exit_code"])
    except InputError as exc:
        code = exc.code
    except OSError:
        code = "REPORT_IO_ERROR"
    if isinstance(options, _SuiteOptions):
        print(json.dumps({**_error(code), "junit_written": False}, sort_keys=True))
    print("ERROR", code, file=sys.stderr)
    return 3
