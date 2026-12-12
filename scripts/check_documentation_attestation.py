"""Validate the non-secret attestation supplied by a release maintainer."""

import json
import os
import re
import subprocess

proof = json.loads(os.environ.get("DOCUMENTATION_RELEASE") or "{}")
head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
if (proof.get("sdk") != head or proof.get("result") != "passed"
        or not re.fullmatch("[0-9a-f]{64}", proof.get("report_sha256", ""))):
    raise SystemExit("Missing documentation verification for this SDK commit. Check DOCUMENTATION_RELEASE.")
