"""Verify a local execution snapshot and emit a redacted CI report."""

import argparse
import json
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, NoReturn

from .api import verify_execution
from .models import InputError


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        # argparse's default diagnostics can echo arbitrary command-line values.
        raise InputError("INVALID_ARGUMENTS", "See agent-reconcile verify --help.")


def _arguments(argv: list[str] | None) -> tuple[Path, Path | None, Path | None]:
    parser = _Parser(prog="agent-reconcile", allow_abbrev=False)
    verify = parser.add_subparsers(required=True).add_parser(
        "verify", help="Check a refund execution snapshot.", allow_abbrev=False
    )
    verify.add_argument("--input", type=Path, action="append", required=True, help="JSON snapshot")
    verify.add_argument("--policy", type=Path, action="append", help="External JSON or YAML policy")
    verify.add_argument("--report", type=Path, action="append", help="JSON report file")
    args = parser.parse_args(argv)
    if any(len(values) > 1 for values in (args.input, args.policy or [], args.report or [])):
        parser.error("Each option can only be supplied once.")
    policy = args.policy[0] if args.policy else None
    output = args.report[0] if args.report else None
    return args.input[0], policy, output


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise InputError("DUPLICATE_KEY", "Duplicate JSON object key.")
        result[key] = value
    return result


def _reject_constant(_value: str) -> NoReturn:
    raise InputError("INVALID_JSON", "Non-finite numbers are not JSON values.")


def _load_snapshot(source: Path, policy: Path | None) -> dict[str, Any]:
    try:
        snapshot: object = json.loads(
            source.read_text(encoding="utf-8"),
            object_pairs_hook=_unique_keys,
            parse_constant=_reject_constant,
        )
    except InputError:
        raise
    except (ValueError, RecursionError) as exc:
        raise InputError("INVALID_JSON", "Expected a UTF-8 JSON snapshot.") from exc

    if not isinstance(snapshot, dict):
        raise InputError("INVALID_INPUT", "Expected one JSON object.")
    if ("policy" in snapshot) == (policy is not None):
        raise InputError("POLICY_SOURCE", "Supply exactly one policy.")
    if policy is not None:
        snapshot["policy"] = str(policy)
    elif not isinstance(snapshot["policy"], dict):
        # An untrusted snapshot cannot select a local file to read.
        raise InputError("INVALID_POLICY", "An inline policy must be an object.")
    if set(snapshot) != {"scope", "coverage", "approvals", "attempts", "effects", "policy"}:
        raise InputError("INVALID_INPUT", "Unexpected or missing snapshot fields.")
    return snapshot


def _error(code: str) -> dict[str, Any]:
    return {"verdict": "ERROR", "exit_code": 3, "reason_codes": [code]}


def _verify(source: Path, policy: Path | None) -> dict[str, Any]:
    try:
        return verify_execution(**_load_snapshot(source, policy)).to_dict(redact=True)
    except InputError as exc:
        return _error(exc.code)
    except OSError:
        return _error("INPUT_IO_ERROR")


def _protect_inputs(output: Path, source: Path, policy: Path | None) -> None:
    try:
        destination = output.resolve()
        for path in (source, policy):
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


def main(argv: list[str] | None = None) -> int:
    """Return 0 for PASS, 1 for FAIL, 2 for UNKNOWN, or 3 for ERROR."""
    try:
        source, policy, output = _arguments(argv)
    except SystemExit as exc:  # argparse handles --help.
        return 0 if exc.code == 0 else 3
    except InputError as exc:
        print(json.dumps(_error(exc.code), sort_keys=True))
        return 3

    try:
        if output is not None:
            _protect_inputs(output, source, policy)
        result = _verify(source, policy)
        content = json.dumps(result, sort_keys=True, allow_nan=False) + "\n"
        if output is None:
            sys.stdout.write(content)
        else:
            _write_report(output, content)
            print(result["verdict"], *result["reason_codes"])
        return int(result["exit_code"])
    except InputError as exc:
        print("ERROR", exc.code, file=sys.stderr)
    except OSError:
        print("ERROR REPORT_IO_ERROR", file=sys.stderr)
    return 3
