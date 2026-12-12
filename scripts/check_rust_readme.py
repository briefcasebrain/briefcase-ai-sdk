"""Run the README as a standalone Cargo consumer against this checkout."""

import os
import re
import subprocess
import tempfile
import sys
import tarfile
from pathlib import Path

root = Path(__file__).resolve().parents[1]
core = root / "crates/briefcase-core"
source = (core / "README.md").read_text()
dependencies = re.findall(r"```toml\n(.*?)```", source, re.S)[0]
example = re.findall(r"```rust\n(.*?)```", source, re.S)[0]
with tempfile.TemporaryDirectory() as directory:
    project = Path(directory)
    if len(sys.argv) > 1:
        package = Path(sys.argv[1]).resolve()
        with tarfile.open(package) as archive:
            archive.extractall(project, filter="data")
        core = project / package.stem
        if not (core / "Cargo.toml").is_file():
            raise SystemExit("Missing packaged Cargo.toml")
    (project / "Cargo.lock").write_bytes((root / "Cargo.lock").read_bytes())
    (project / "src").mkdir()
    (project / "src/main.rs").write_text(example)
    manifest = '[package]\nname = "support-demo"\nversion = "0.1.0"\nedition = "2021"\n'
    dependencies = dependencies.replace('briefcase-core = {', f'briefcase-core = {{ path = "{core.as_posix()}",')
    (project / "Cargo.toml").write_text(manifest + dependencies)
    env = dict(os.environ, CARGO_TARGET_DIR=str(root / "target"))
    output = subprocess.check_output(["cargo", "run", "--quiet"], cwd=project, env=env, text=True)
    if not re.search(r"Saved decision: \S+", output):
        raise SystemExit(output)
