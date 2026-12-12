"""Inspect the installed wheel, including native classes. Run outside the SDK import path."""

import importlib
import inspect
import json
import re
import sys
from pathlib import Path

MODULES = (
    "briefcase auto bitemporal compliance controls correlation cost drift events exporters "
    "external guardrails integrity mcp otel rag replay routing sanitize storage validation "
    "integrations.evals integrations.gym integrations.vcs"
).split()


def describe(value):
    try:
        signature = str(inspect.signature(value)) if callable(value) else ""
    except (TypeError, ValueError):
        signature = getattr(value, "__text_signature__", "") or ""
    signature = re.sub(r"<object object at 0x[0-9a-fA-F]+>", "<from environment>", signature)
    signature = re.sub(r" at 0x[0-9a-fA-F]+>", ">", signature)
    summary = (inspect.getdoc(value) or "").split("\n\n")[0] if callable(value) else ""
    return signature, re.sub(r" at 0x[0-9a-fA-F]+>", ">", " ".join(summary.split()))


def inventory():
    for suffix in MODULES:
        name = suffix if suffix == "briefcase" else "briefcase." + suffix
        module = importlib.import_module(name)
        page = suffix.split(".")[-1]
        exports = getattr(module, "__all__", None)
        if exports is None:
            exports = [k for k, v in vars(module).items() if not k.startswith("_") and
                       (suffix != "auto" or getattr(v, "__module__", None) == name)]
        for key in sorted(exports):
            value = getattr(module, key)
            entries = [(key, value, "class" if inspect.isclass(value) else "function" if callable(value) else "value")]
            if inspect.isclass(value):
                for member in sorted(vars(value)):
                    if member.startswith("_"):
                        continue
                    child = getattr(value, member)
                    if callable(child) and not inspect.isclass(child):
                        entries.append((f"{key}.{member}", child, "method"))
            for symbol, obj, kind in entries:
                signature, summary = describe(obj)
                if symbol == "GatewayConfig.clock" and not summary:
                    summary = "Clock callback used by the gateway. Defaults to the current UTC time."
                try:
                    source = inspect.getsourcefile(obj)
                    line = inspect.getsourcelines(obj)[1]
                except (OSError, TypeError):
                    source, line = None, None
                location = ("briefcase/" + source.rsplit("/briefcase/", 1)[1] + f"#{line}"
                            if source and "/briefcase/" in source else name + "." + symbol)
                yield dict(package="briefcase-ai", entry=name, symbol=symbol, kind=kind, location=location,
                           signature=signature, summary=summary, url=f"/api/python/{page}/",
                           example=f"python/{page}", status="documented" if summary else "signature-only")


if __name__ == "__main__":
    rows = list(inventory())
    Path(sys.argv[1]).write_text(json.dumps(rows, sort_keys=True, ensure_ascii=False, indent=2) + "\n")
    print(f"Python: {len(rows)} entries in {len(MODULES)} modules")
