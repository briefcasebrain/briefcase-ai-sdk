"""Exercise the actual first Python block, including the displayed output."""

import re
import subprocess
import sys
from pathlib import Path


def test_readme_quickstart():
    root = Path(__file__).resolve().parents[1]
    source = (root / "README.md").read_text()
    code = re.findall(r"```python\n(.*?)```", source, re.S)[0]
    assert subprocess.check_output(
        [sys.executable, "-c", code], cwd=root, text=True, timeout=30,
    ).strip() == "ticket-classification"
