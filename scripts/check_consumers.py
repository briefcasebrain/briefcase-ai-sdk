"""Run six quickstarts against explicit local packages from a new directory."""

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

root = Path(__file__).resolve().parents[1]
version = json.loads((root / "js/auto/package.json").read_text())["version"]
env = {
    k: v
    for k, v in os.environ.items()
    if not k.startswith(("BRIEFCASE_", "OTEL_", "OPENAI_", "PYTHONPATH", "NODE_PATH", "NODE_OPTIONS"))
}


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def block(folder, language):
    text = (root / folder / "README.md").read_text()
    match = re.search(r"```" + language + r"\n(.*?)```", text, re.S)
    require(match, f"Missing {language} example in {folder}")
    return match[1]


def run(*args, **options):
    return subprocess.run(args, env=env, cwd=work, text=True, capture_output=True, timeout=240, **options)


def checked(*args):
    result = run(*args)
    if result.returncode:
        raise SystemExit(result.stderr or result.stdout)
    return result.stdout.strip()


def check_import_location(module_file, environment):
    require(
        Path(environment).resolve(strict=True) in Path(module_file).resolve(strict=True).parents,
        "Python imported outside the isolated environment",
    )


if __name__ == "__main__":
    packages = Path(sys.argv[1]).resolve()
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        (wheel,) = packages.glob(f"briefcase_ai-{version}-*.whl")
        checked(sys.executable, "-m", "venv", "env")
        python = work / "env/bin/python"
        checked(python, "-m", "pip", "install", "--no-index", str(wheel))
        imported = checked(python, "-I", "-c", "import briefcase; print(briefcase.__file__)")
        check_import_location(imported, work / "env")
        require(
            checked(python, "-I", "-c", block(".", "python")) == "ticket-classification", "Unexpected Python result"
        )
        budget = checked(
            python,
            "-I",
            "-c",
            "from briefcase.cost import CostCalculator; print(CostCalculator().check_budget(5, 10).alert_message)",
        )
        require(budget == "Budget is 50% used - ok", "Incorrect packaged budget percentage")
        print("Python wheel passed")
        npm = [packages / f"briefcase-ai-{p}-{version}.tgz" for p in ("auto", "runtime", "controls", "native")]
        checked("npm", "install", "--ignore-scripts", "--no-audit", "--no-fund", *npm, "openai@7.62.0")
        for package in ("auto", "runtime", "controls", "native"):
            manifest = work / "node_modules/@briefcase-ai" / package / "package.json"
            data = json.loads(manifest.read_text())
            require(
                data["version"] == version and data["name"] == "@briefcase-ai/" + package,
                "Incorrect npm package identity",
            )
            if package == "runtime":
                for subpath in data["exports"]:
                    checked("node", "-e", f'await import("@briefcase-ai/runtime{subpath[1:]}")')
                require(
                    "ERR_PACKAGE_PATH_NOT_EXPORTED"
                    in run("node", "-e", 'await import("@briefcase-ai/runtime")').stderr,
                    "Runtime root unexpectedly resolved",
                )
        require(
            checked("node", "--input-type=module", "-e", block("js/runtime", "js")) == "true",
            "Unexpected runtime result",
        )
        print("Runtime subpaths passed")
        script = work / "demo.mjs"
        script.write_text(block("js/auto", "js"))
        plain = run("node", script)
        require(
            plain.returncode == 0 and plain.stdout.strip() == "Covered." and not plain.stderr.strip(),
            "Unexpected output without preload",
        )
        preload = ["node", "--import", "@briefcase-ai/auto/register", script]
        captured = run(*preload)
        require(captured.returncode == 0 and captured.stdout.strip() == "Covered.", "Preload example failed")
        record = json.loads(captured.stderr)
        require(record["inputs"] == record["outputs"] == {}, "Preload captured content")
        env["BRIEFCASE_EXPORTER"] = "runs.jsonl"
        checked(*preload)
        del env["BRIEFCASE_EXPORTER"]
        require(
            json.loads((work / "runs.jsonl").read_text())["token_usage"]["total_tokens"] == 16, "Incorrect token count"
        )
        checked(
            "node",
            "--input-type=module",
            "-e",
            """
    import assert from "node:assert/strict";
    import { HttpExporter } from "@briefcase-ai/auto";
    let calls = 0;
    const exporter = new HttpExporter("https://example.test/v1/decisions", {
      backoffBaseMs: 0,
      fetch: async () => {
        calls++;
        return {status: 200, headers: new Headers(), text() { throw Error("read error"); }};
      }
    });
    assert.equal(await exporter.exportBatch([{}], false), "sent");
    assert.equal(calls, 1);
    """,
        )
        print("Node preload passed")
        require(
            checked("node", "--input-type=module", "-e", block("js/controls", "ts")) == "billing 0\nquota_exhausted",
            "Unexpected controls result",
        )
        print("Controls passed")
        require(
            checked("node", "--input-type=module", "-e", block("bindings/node", "js")) == "nova-pro\nunknown model",
            "Unexpected native pricing result",
        )
        print("Native pricing passed")
        checked(sys.executable, root / "scripts/check_rust_readme.py", packages / f"briefcase-core-{version}.crate")
        print("Packaged Rust consumer passed")
