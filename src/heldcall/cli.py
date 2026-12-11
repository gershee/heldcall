from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Callable

from heldcall.codes import normalize_code
from heldcall.errors import UnknownCode
from heldcall.gate import Gate
from heldcall.store import JsonDirStore, SqliteStore, Store


def _open_store(path: str) -> Store:
    lower = path.lower()
    if lower == ":memory:" or lower.endswith((".db", ".sqlite", ".sqlite3")):
        return SqliteStore(path)
    return JsonDirStore(path)


def _format_duration(seconds: float) -> str:
    total = int(abs(seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m{total % 60:02d}s"
    hours = total // 3600
    minutes = (total % 3600) // 60
    return f"{hours}h{minutes:02d}m"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="heldcall",
        description="Inspect, approve, or deny held tool calls in a heldcall store.",
    )
    parser.add_argument(
        "--store",
        required=True,
        help="Path to a JSON directory store or SQLite database (.db/.sqlite/.sqlite3).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    list_cmd = sub.add_parser("list", help="List pending (or all) calls in the store.")
    list_cmd.add_argument("--all", action="store_true", help="Include non-pending calls.")

    show_cmd = sub.add_parser("show", help="Show the full JSON record for a code.")
    show_cmd.add_argument("code", help="Hold code to inspect.")

    approve_cmd = sub.add_parser(
        "approve",
        help="Mark a pending call as approved for execution by the agent process.",
    )
    approve_cmd.add_argument("code", help="Hold code to approve.")

    deny_cmd = sub.add_parser("deny", help="Deny a pending call.")
    deny_cmd.add_argument("code", help="Hold code to deny.")
    deny_cmd.add_argument("--reason", default="", help="Optional reason for denial.")

    return parser


def main(
    argv: list[str] | None = None,
    *,
    clock: Callable[[], float] = time.time,
) -> int:
    """Entry point for the ``heldcall`` CLI."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    store = _open_store(args.store)
    gate = Gate(store=store, notifier=None, clock=clock)

    if args.command == "list":
        calls = store.list() if args.all else gate.pending()
        if not calls:
            print("No calls found." if args.all else "No pending calls.")
            return 0
        now = clock()
        for item in calls:
            age = _format_duration(max(0.0, now - item.created_at))
            if item.expires_at is None:
                expires = "never"
            elif now >= item.expires_at:
                expires = "expired"
            else:
                expires = f"in {_format_duration(item.expires_at - now)}"
            if args.all:
                print(
                    f"{item.code}\t{item.status.value}\t{item.tool}\tage={age}\texpires={expires}"
                )
            else:
                print(f"{item.code}\t{item.tool}\tage={age}\texpires={expires}")
        return 0

    if args.command == "show":
        normalized = normalize_code(args.code)
        call = store.get(normalized) if normalized is not None else None
        if call is None:
            call = store.get(args.code)
        if call is None:
            print(f"Error: unknown code: {args.code}", file=sys.stderr)
            return 1
        print(json.dumps(call.to_dict(), indent=2, sort_keys=True))
        return 0

    if args.command == "approve":
        try:
            res = gate.mark_approved(args.code)
        except UnknownCode as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        if not res.ok:
            print(
                f"Cannot approve {res.code}: {res.reason or res.status.value}",
                file=sys.stderr,
            )
            return 1
        print(f"Approved {res.code}. The agent process will execute it on its next run_approved().")
        return 0

    if args.command == "deny":
        try:
            res = gate.deny(args.code, reason=args.reason)
        except UnknownCode as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        if not res.ok:
            print(
                f"Cannot deny {res.code}: {res.reason or res.status.value}",
                file=sys.stderr,
            )
            return 1
        suffix = f" ({res.reason})" if res.reason else ""
        print(f"Denied {res.code}{suffix}.")
        return 0

    return 1  # pragma: no cover
