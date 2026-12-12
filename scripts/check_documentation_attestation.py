"""Check the release maintainer's repository variable against this checkout."""

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

proof = json.loads(os.environ.get("DOCUMENTATION_RELEASE") or "{}")
head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
report = proof.get("report", "")
if not report or hashlib.sha256(report.encode()).hexdigest() != proof.get("report_sha256"):
    raise SystemExit("Missing documentation report or incorrect digest. Check DOCUMENTATION_RELEASE.")
data = json.loads(report)
manifest = data["manifest"]
version = json.loads(Path("js/auto/package.json").read_text())["version"]
if data["result"] != "passed" or manifest["commits"]["sdk"] != head or manifest["version"] != version:
    raise SystemExit("Documentation report does not match this SDK checkout.")
# The expected private revisions come from the release selection, never the report.
for name in ("app", "docs"):
    variable = f"DOCUMENTATION_{name.upper()}_SHA"
    revision = os.environ.get(variable, "")
    if not re.fullmatch(r"[0-9a-f]{40}", revision) or revision != manifest["commits"].get(name):
        raise SystemExit(f"Missing or mismatched release revision: {variable}")
artifacts = manifest["artifacts"]
logs = data["logs"]
expected = {f"briefcase-ai-{name}-{version}.tgz" for name in ("auto", "controls", "runtime", "native")}
expected.add(f"briefcase-core-{version}.crate")
wheels = [name for name in artifacts if name.startswith(f"briefcase_ai-{version}-") and name.endswith(".whl")]
if len(wheels) != 1 or set(artifacts) != expected.union(wheels):
    raise SystemExit("Incomplete documentation candidate.")
if set(logs) != {"app", "docs", "consumers", "reference"}:
    raise SystemExit("Incomplete documentation checks.")
for digest in [*artifacts.values(), *logs.values()]:
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise SystemExit("Invalid evidence digest.")
