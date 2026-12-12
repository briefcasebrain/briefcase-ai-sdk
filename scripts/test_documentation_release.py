"""Offline checks for the SDK publication preflight."""

import ast
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class ReleaseTests(unittest.TestCase):
    def test_consumer_checks_survive_optimization(self):
        for script in ("check_consumers.py", "check_rust_readme.py"):
            source = (ROOT / "scripts" / script).read_text()
            self.assertFalse(any(isinstance(n, ast.Assert) for n in ast.walk(ast.parse(source))), script)

    def test_import_location(self):
        from check_consumers import check_import_location

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = root / "env"
            env.mkdir()
            module = env / "module.py"
            module.touch()
            alias = root / "alias"
            alias.symlink_to(env, target_is_directory=True)
            check_import_location(alias / module.name, env)
            other = root / "env-other"
            other.mkdir()
            outsider = other / module.name
            outsider.touch()
            with self.assertRaises(SystemExit):
                check_import_location(outsider, env)
            link = env / "outside.py"
            link.symlink_to(outsider)
            with self.assertRaises(SystemExit):
                check_import_location(link, env)

    def test_selected_revisions(self):
        version = json.loads((ROOT / "js/auto/package.json").read_text())["version"]
        sdk = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        artifacts = [f"briefcase-ai-{p}-{version}.tgz" for p in ("auto", "controls", "runtime", "native")]
        artifacts += [f"briefcase_ai-{version}-test.whl", f"briefcase-core-{version}.crate"]
        report = json.dumps(
            {
                "manifest": {
                    "commits": {"app": "a" * 40, "docs": "b" * 40, "sdk": sdk},
                    "version": version,
                    "artifacts": dict.fromkeys(artifacts, "0" * 64),
                },
                "result": "passed",
                "logs": dict.fromkeys(("app", "docs", "consumers", "reference"), "1" * 64),
            }
        )
        env = dict(
            os.environ,
            DOCUMENTATION_APP_SHA="a" * 40,
            DOCUMENTATION_DOCS_SHA="b" * 40,
            DOCUMENTATION_RELEASE=json.dumps(
                {"report": report, "report_sha256": hashlib.sha256(report.encode()).hexdigest()}
            ),
        )
        command = [sys.executable, "scripts/check_documentation_attestation.py"]
        subprocess.run(command, cwd=ROOT, env=env, check=True)
        for name in ("DOCUMENTATION_APP_SHA", "DOCUMENTATION_DOCS_SHA"):
            for wrong in ("", "c" * 40):
                result = subprocess.run(command, cwd=ROOT, env={**env, name: wrong}, capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(name, result.stderr)


if __name__ == "__main__":
    unittest.main()
