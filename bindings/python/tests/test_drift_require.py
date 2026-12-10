"""`drift check --require` with a cosine skipped for centred embeddings (needs the native kernel)."""

import argparse
import json
import random
import sys

from briefcase.cli import drift_commands
from briefcase.drift import baseline as bl


def _vector(text):
    r = random.Random(text)
    return [r.gauss(0, 1) for _ in range(8)]


def _records(prefix, n):
    return [{"decision_type": "llm.openai.chat", "decision_id": f"{prefix}{i}", "execution_time_ms": 100,
             "status": "ok", "outputs": {"content": f"{prefix} {i}"}} for i in range(n)]


def _cli(argv):
    parser = argparse.ArgumentParser(prog="briefcase-ai")
    drift_commands.register(parser.add_subparsers(dest="command"))
    args = parser.parse_args(argv)
    return args.func(args, None, None, None)


def test_require_glob_accepts_a_cosine_skipped_for_centred_embeddings(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("BRIEFCASE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(sys, "path", list(sys.path))  # the resolver adds the cwd; undo it afterwards
    (tmp_path / "centred_emb.py").write_text(
        "from test_drift_require import _vector\n\n"
        "def embed(texts):\n"
        "    return [_vector(t) for t in texts]\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(sys.modules, "centred_emb", None)  # records it absent, so teardown removes the import
    monkeypatch.delitem(sys.modules, "centred_emb")
    bl.save_profile(bl.build_profile(_records("base", 300), "centred",
                                     embed=lambda texts: [_vector(t) for t in texts]))
    window = tmp_path / "window.jsonl"
    window.write_text("".join(json.dumps(r) + "\n" for r in _records("window", 300)))
    args = ["drift", "check", "centred", "--from", str(window), "--embed", "centred_emb:embed"]
    assert _cli([*args, "--require", "output_embedding*"]) == 0, capsys.readouterr().err
    capsys.readouterr()
    assert _cli([*args, "--require", "output_embedding"]) == 1
    assert "sampling noise" in capsys.readouterr().err
    assert _cli([*args, "--require", "*_embedding"]) == 1  # a glob matching only the skipped signal
    assert "sampling noise" in capsys.readouterr().err
