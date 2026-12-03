"""The native extension against tests/vectors/embedding_drift.json, which the
Rust and TypeScript suites also assert."""

import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[3] / "tests" / "vectors" / "embedding_drift_vectors.py"


def test_native_extension_matches_the_shared_vectors(capsys):
    spec = importlib.util.spec_from_file_location("embedding_drift_vectors", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.main([]) == 0, capsys.readouterr().out
