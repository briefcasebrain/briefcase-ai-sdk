"""Resolve ``package.module:function`` strings given on the command line.

The current directory is importable, as it is for ``python -m``, so a user's
own module resolves when the command runs from the project root.
"""

from __future__ import annotations

import importlib
import os
import sys
from typing import Any, Callable

_MISSING = object()


class CallableSpecError(ValueError):
    """A MODULE:FUNC string that is malformed, cannot be imported, or is not callable."""


def resolve_callable(spec: str, flag: str) -> Callable[..., Any]:
    """Return the callable ``spec`` names. ``flag`` (for example ``--embed``)
    appears in every error message. The attribute part may be dotted."""
    module_name, sep, attr = (spec or "").partition(":")
    if not sep or not module_name or not attr:
        raise CallableSpecError(f"{flag} must be MODULE:FUNC (for example {flag} myapp.hooks:fn), got {spec!r}")
    cwd = os.getcwd()
    if cwd not in sys.path:
        sys.path.insert(0, cwd)
    try:
        module = importlib.import_module(module_name)
    except Exception as exc:
        raise CallableSpecError(
            f"cannot import {module_name!r} for {flag} {spec}: {type(exc).__name__}: {exc}. "
            "Run from your project root or set PYTHONPATH.") from exc
    obj: Any = module
    for part in attr.split("."):
        obj = getattr(obj, part, _MISSING)
        if obj is _MISSING:
            raise CallableSpecError(f"{module_name} has no attribute {attr!r} ({flag} {spec})")
    if not callable(obj):
        raise CallableSpecError(f"{flag} {spec} is not callable")
    return obj
