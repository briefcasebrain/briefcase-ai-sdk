"""Run six quickstarts against explicit local packages from a new directory."""

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

root = Path(__file__).resolve().parents[1]
packages = Path(sys.argv[1]).resolve()
version = json.loads((root / "js/auto/package.json").read_text())["version"]
env = {k: v for k, v in os.environ.items() if not k.startswith(("BRIEFCASE_", "OTEL_", "OPENAI_", "PYTHONPATH",
                                                               "NODE_PATH", "NODE_OPTIONS"))}


def block(folder, language):
    text = (root / folder / "README.md").read_text()
    match = re.search(r"```" + language + r"\n(.*?)```", text, re.S)
    assert match, folder
    return match[1]


def run(*args, **options):
    return subprocess.run(args, env=env, cwd=work, text=True, capture_output=True, timeout=240, **options)


def checked(*args):
    result = run(*args)
    if result.returncode:
        raise SystemExit(result.stderr or result.stdout)
    return result.stdout.strip()


with tempfile.TemporaryDirectory() as tmp:
    work = Path(tmp)
    wheel, = packages.glob(f"briefcase_ai-{version}-*.whl")
    checked(sys.executable, "-m", "venv", "env")
    python = work / "env/bin/python"
    checked(python, "-m", "pip", "install", "--no-index", str(wheel))
    assert str(work.resolve()) in checked(python, "-I", "-c", "import briefcase; print(briefcase.__file__)")
    assert checked(python, "-I", "-c", block(".", "python")) == "ticket-classification"
    print("Python wheel passed")
    npm = [packages / f"briefcase-ai-{p}-{version}.tgz" for p in ("auto", "runtime", "controls", "native")]
    checked("npm", "install", "--ignore-scripts", "--no-audit", "--no-fund", *npm, "openai@7.62.0")
    for package in ("auto", "runtime", "controls", "native"):
        manifest = work / "node_modules/@briefcase-ai" / package / "package.json"
        data = json.loads(manifest.read_text())
        assert data["version"] == version and data["name"] == "@briefcase-ai/" + package
        if package == "runtime":
            for subpath in data["exports"]:
                checked("node", "-e", f'await import("@briefcase-ai/runtime{subpath[1:]}")')
            assert "ERR_PACKAGE_PATH_NOT_EXPORTED" in run("node", "-e", 'await import("@briefcase-ai/runtime")').stderr
    assert checked("node", "--input-type=module", "-e", block("js/runtime", "js")) == "true"
    print("Runtime subpaths passed")
    script = work / "demo.mjs"
    script.write_text(block("js/auto", "js"))
    assert not run("node", script).stderr.strip()
    preload = ["node", "--import", "@briefcase-ai/auto/register", script]
    captured = run(*preload)
    assert captured.returncode == 0 and captured.stdout.strip() == "Covered.", captured.stderr
    record = json.loads(captured.stderr)
    assert record["inputs"] == record["outputs"] == {}
    env["BRIEFCASE_EXPORTER"] = "runs.jsonl"
    checked(*preload)
    del env["BRIEFCASE_EXPORTER"]
    assert json.loads((work / "runs.jsonl").read_text())["token_usage"]["total_tokens"] == 16
    print("Node preload passed")
    assert checked("node", "--input-type=module", "-e", block("js/controls", "ts")) == "billing 0\nquota_exhausted"
    print("Controls passed")
    assert checked("node", "--input-type=module", "-e", block("bindings/node", "js")) == "nova-pro\nunknown model"
    print("Native pricing passed")
    checked(sys.executable, root / "scripts/check_rust_readme.py", packages / f"briefcase-core-{version}.crate")
    print("Packaged Rust consumer passed")
