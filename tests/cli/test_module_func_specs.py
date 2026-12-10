"""MODULE:FUNC flags import user code from the current directory, as `eval run --target` does."""

import json
import sys

import pytest

from tests.drift.test_baseline import cli as drift_cli, rec, write
from tests.replay.test_replay_cli import cli as replay_cli
from tests.replay.test_replay_records import chat_record


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A project directory holding user code, as the cwd, and not on sys.path."""
    (tmp_path / "userhooks_mf.py").write_text(
        "def embed(texts):\n"
        "    return [[1.0, float(len(t) % 3)] for t in texts]\n"
        "def score(expected, actual):\n"
        "    return 1.0\n"
        "NOT_CALLABLE = 3\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", [p for p in sys.path if p not in ("", ".", str(tmp_path))])
    monkeypatch.delitem(sys.modules, "userhooks_mf", raising=False)
    return tmp_path


def test_drift_embed_imports_from_the_current_directory(project, capsys):
    source = write(project / "runs.jsonl", [rec(i, 100, f"answer {i}") for i in range(40)])
    assert drift_cli(["drift", "baseline", "save", "mf", "--from", source,
                      "--embed", "userhooks_mf:embed"]) == 0, capsys.readouterr().err


def test_replay_scorer_imports_from_the_current_directory(project, capsys):
    runs = project / "runs.jsonl"
    runs.write_text("".join(json.dumps(r) + "\n" for r in [chat_record(0), chat_record(1)]))
    assert replay_cli(["replay", "run", str(runs), "--executor", "cassette",
                       "--scorer", "userhooks_mf:score"]) == 0, capsys.readouterr().err


@pytest.mark.parametrize("spec, message", [
    ("userhooks_mf", "MODULE:FUNC"),
    ("userhooks_mf:missing", "has no attribute"),
    ("userhooks_mf:NOT_CALLABLE", "not callable"),
    ("no_such_module_mf:fn", "Run from your project root"),
])
def test_bad_specs_name_the_problem(project, capsys, spec, message):
    source = write(project / "runs.jsonl", [rec(i, 100, f"answer {i}") for i in range(40)])
    assert drift_cli(["drift", "baseline", "save", "mf", "--from", source, "--embed", spec]) != 0
    assert message in capsys.readouterr().err
