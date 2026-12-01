"""Print the offline record guide and check one selected JSONL file for a decision ID."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from briefcase.cli import _ux

GROUP = "start"
ORDER = 25
_TABLE = Path(__file__).with_name("record_guidance_v1.json")


class _SessionError(Exception):
    pass


def register(sub) -> None:
    parser = sub.add_parser(
        "record-help",
        help="Find an existing decision using evidence from the original run.",
    )

    def private_syntax_error(_message: str) -> None:
        parser.exit(2, "Invalid record-help arguments. See record-help --help.\n")

    parser.error = private_syntax_error
    parser.add_argument("--verify-jsonl", metavar="FILE", action="append",
                        help="Check a local JSONL file for the original decision ID. Enter the ID at the hidden prompt "
                             "or send it as one line on stdin.")
    parser.add_argument("--static", action="store_true", help="Print the complete offline guide.")
    parser.set_defaults(func=cmd_record_help)


def cmd_record_help(args, store, engine, stack) -> int:
    table = json.loads(_TABLE.read_text(encoding="utf-8"))
    try:
        if args.verify_jsonl:
            return _verify_local_file(table, args)
    except _SessionError as error:
        print(str(error), file=sys.stderr)
        return 2
    print(table["guide"])
    return 0


def _verify_local_file(table, args):
    from briefcase.cli._record_file import verify

    if len(args.verify_jsonl) != 1 or args.static:
        raise _SessionError("Invalid record-help arguments. See record-help --help.")
    spec = table["localFileCheck"]
    limit = spec["limits"]["lineBytes"]
    original_id = ""
    try:
        if sys.stdin.isatty():
            if getattr(args, "no_input", False) or _ux._truthy(os.environ.get(_ux.ENV_NO_INPUT)):
                raise ValueError
            import getpass
            import warnings

            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                original_id = getpass.getpass("Original decision ID (input hidden): ")
        else:
            stream = getattr(sys.stdin, "buffer", sys.stdin)
            raw = stream.readline(limit + 3)
            line = raw.decode("utf-8") if isinstance(raw, bytes) else raw
            if line.endswith("\n"):
                line = line[:-1].removesuffix("\r")
            if not stream.read(1):
                original_id = line
        if not original_id or len(original_id.encode("utf-8")) > limit:
            raise ValueError
    except (EOFError, OSError, UnicodeError, ValueError, Warning):
        disabled = getattr(args, "no_input", False) or _ux._truthy(os.environ.get(_ux.ENV_NO_INPUT))
        print(spec["actions"]["file_check_no_input" if disabled else "file_check_no_id"])
        return 1
    result = verify(args.verify_jsonl[0], original_id, spec["limits"])
    print(spec["actions"][result])
    return int(result == "file_check_incomplete")
