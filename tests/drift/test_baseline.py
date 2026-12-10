"""Baseline profiles: no content, signals, small-n refusal, and the CLI gate."""

import argparse
import json
import math
import random
import sys

import pytest

from briefcase.cli import drift_commands
from briefcase.drift import baseline as bl

SECRET = "SECRET-OUTPUT-4b1e"


def rec(i, latency, label, *, model="gpt-a", status="ok", finish="stop", tokens=5,
        hour=0, prompt=SECRET):
    return {
        "decision_type": "llm.openai.chat", "decision_id": f"d{i}",
        "execution_time_ms": latency, "status": status,
        "token_usage": {"prompt_tokens": 100, "completion_tokens": tokens, "total_tokens": 100 + tokens},
        "inputs": {"messages": [{"role": "user", "content": prompt}]},
        "outputs": {"content": label}, "finish_reason": finish,
        "model_parameters": {"provider": "openai", "model_name": model},
        "started_at": f"2026-11-{1 + hour // 24:02d}T{hour % 24:02d}:{i % 60:02d}:00+00:00",
    }


def baseline_records(n=200, seed=0):
    r = random.Random(seed)
    return [rec(i, r.gauss(1200, 100), r.choice(["positive", "negative", "neutral"]), hour=i % 48)
            for i in range(n)]


def drifted_records(n=120, seed=1):
    r = random.Random(seed)
    return [rec(i, r.gauss(2900, 300), r.choice(["positive", "negative", "unsure"]),
                model=r.choice(["gpt-a", "gpt-b"]),
                status="error" if r.random() < 0.15 else "ok", hour=i % 48) for i in range(n)]


@pytest.fixture(autouse=True)
def home(monkeypatch, tmp_path):
    monkeypatch.setenv("BRIEFCASE_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


def test_profile_holds_no_content():
    records = baseline_records()
    for r in records:
        r["outputs"]["content"] = r["outputs"]["content"] + " " + SECRET
    profile = bl.build_profile(records, "p", embed=lambda texts: [[1.0, 0.0] for _ in texts])
    blob = json.dumps(profile)
    assert SECRET not in blob
    for word in ("positive", "negative", "neutral"):
        assert word not in blob
    assert profile["embedding"]["centroid"] == [1.0, 0.0]


def test_categorical_labels_are_hashed():
    profile = bl.build_profile(baseline_records(), "p")
    cats = profile["categories"]
    assert len(cats["counts"]) == 3
    assert bl.label_hash("Positive.") in cats["counts"]  # normalized before hashing
    assert "positive" not in json.dumps(cats)


def test_same_distribution_is_ok_and_drift_is_flagged():
    profile = bl.build_profile(baseline_records(400, seed=0), "p")
    same = bl.check(profile, baseline_records(150, seed=7))
    assert same["state"] == "ok", same["attention"]

    result = bl.check(profile, drifted_records())
    flagged = set(result["attention"])
    assert {"latency_ms.psi", "latency_ms.ks", "error.rate", "model_mix",
            "output_categories"} <= flagged
    latency = next(s for s in result["signals"] if s["signal"] == "latency_ms.psi")
    assert latency["reading"].startswith("p95 latency rose from 1.")
    assert " s to 3." in latency["reading"] or " s to 2." in latency["reading"]
    assert latency["n_baseline"] == 400 and latency["n_window"] == 120
    assert latency["threshold"] == bl.DEFAULT_THRESHOLDS["psi"]
    error = next(s for s in result["signals"] if s["signal"] == "error.rate")
    assert "two-proportion z" in error["reading"]
    mix = next(s for s in result["signals"] if s["signal"] == "model_mix")
    assert mix["details"]["new_models"] == ["gpt-b"]


def test_small_samples_are_refused_not_scored():
    profile = bl.build_profile(baseline_records(200), "p")
    result = bl.check(profile, drifted_records(12))
    assert result["state"] == "insufficient_data"
    scored = [s for s in result["signals"] if s["state"] in ("ok", "attention")]
    assert scored == []
    psi = next(s for s in result["signals"] if s["signal"] == "latency_ms.psi")
    assert "needs at least 30" in psi["reading"] and "12 in the window" in psi["reading"]
    lowered = bl.check(profile, drifted_records(12), thresholds={"min_n": 10})
    assert lowered["state"] == "attention"


def test_lexical_signal_and_embed_hook():
    rng = random.Random(3)
    words = "the cat sat on a mat while dogs ran in the park".split()
    base = [rec(i, 100, " ".join(rng.choice(words) for _ in range(12))) for i in range(120)]
    other = "invoice total amount due payment received thank you account".split()
    window = [rec(i, 100, " ".join(rng.choice(other) for _ in range(12))) for i in range(60)]

    def embed(texts):
        return [[1.0, 0.0] if "cat" in t or "the" in t else [0.0, 1.0] for t in texts]

    profile = bl.build_profile(base, "p", embed=embed)
    assert profile["categories"] is None  # free text, not labels
    result = bl.check(profile, window, embed=embed)
    by = {s["signal"]: s for s in result["signals"]}
    assert by["output_lexical"]["state"] == "attention"
    assert by["output_embedding"]["state"] == "attention"
    assert bl.check(profile, base[:60], embed=embed)["state"] == "ok"
    assert {s["signal"]: s for s in bl.check(profile, window)["signals"]}[
        "output_embedding"]["state"] == "unavailable"


def test_select_records_where_time_and_last(tmp_path):
    path = tmp_path / "runs.jsonl"
    records = [rec(i, 100, "x", model="gpt-a" if i % 2 else "gpt-b", hour=i) for i in range(10)]
    path.write_text("".join(json.dumps(r) + "\n" for r in records) + "garbage\n")
    assert len(bl.select_records(path)) == 10
    assert len(bl.select_records(path, where={"model_parameters.model_name": "gpt-a"})) == 5
    assert len(bl.select_records(path, where={"model_parameters.model_name": "gpt-*"})) == 10
    assert [r["decision_id"] for r in bl.select_records(path, last=3)] == ["d7", "d8", "d9"]
    assert len(bl.select_records(path, since="2026-11-01T05:00:00Z")) == 5
    assert len(bl.select_records(path, since="2026-11-01T05:00:00Z",
                                 until="2026-11-01T06:30:00Z")) == 2


def test_profile_storage_round_trip(home):
    profile = bl.build_profile(baseline_records(40), "prod")
    path = bl.save_profile(profile)
    assert path == home / "baselines" / "prod.json"
    assert (path.stat().st_mode & 0o777) == 0o600
    assert bl.load_profile("prod")["n"] == 40
    assert [p["name"] for p in bl.list_profiles()] == ["prod"]
    with pytest.raises(ValueError):
        bl.profile_path("../evil")


# -- CLI ---------------------------------------------------------------------

def cli(argv):
    parser = argparse.ArgumentParser(prog="briefcase-ai")
    sub = parser.add_subparsers(dest="command")
    drift_commands.register(sub)
    args = parser.parse_args(argv)
    return args.func(args, None, None, None)


def write(path, records):
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    return str(path)


def test_cli_gate_exit_codes(tmp_path, capsys):
    base = write(tmp_path / "base.jsonl", baseline_records(300))
    same = write(tmp_path / "same.jsonl", baseline_records(150, seed=9))
    drifted = write(tmp_path / "drift.jsonl", drifted_records())
    small = write(tmp_path / "small.jsonl", drifted_records(10))

    assert drift_commands.GROUP == "review"
    assert drift_commands.status()["state"] == "off"
    assert cli(["drift", "baseline", "save", "prod", "--from", base]) == 0
    out = capsys.readouterr().out
    assert "Saved baseline 'prod': 300 records" in out and "Next: briefcase-ai drift check" in out

    assert cli(["drift", "check", "prod", "--from", same, "--fail-on", "attention"]) == 0
    assert cli(["drift", "check", "prod", "--from", drifted, "--fail-on", "attention"]) == 1
    out = capsys.readouterr().out
    assert "ATTENTION" in out and "p95 latency rose" in out
    assert drift_commands.status()["state"] == "attention"
    assert cli(["drift", "check", "prod", "--from", drifted]) == 0  # default: report only

    assert cli(["drift", "check", "prod", "--from", small, "--fail-on", "attention"]) == 0
    assert "Nothing was scored" in capsys.readouterr().out
    assert cli(["drift", "check", "prod", "--from", small, "--fail-on", "insufficient"]) == 1
    capsys.readouterr()

    assert cli(["drift", "check", "prod", "--from", drifted, "--json",
                "--threshold", "psi=100", "--threshold", "ks=1", "--threshold", "rate_alpha=0",
                "--threshold", "model_mix_jsd=1", "--threshold", "model_new_share=1",
                "--threshold", "category_jsd=1", "--threshold", "lexical_jsd=1",
                "--fail-on", "attention"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["thresholds"]["psi"] == 100


def test_cli_require_fails_when_a_required_signal_was_not_scored(tmp_path, capsys):
    base = [rec(i, 100, f"answer {i}") for i in range(60)]
    bl.save_profile(bl.build_profile(base, "emb", embed=lambda t: [[1.0, float(i % 3)] for i in range(len(t))]))
    window = write(tmp_path / "window.jsonl", base[:40])
    # Without --embed the embedding signals are unavailable, and the run still passes.
    assert cli(["drift", "check", "emb", "--from", window, "--fail-on", "insufficient"]) == 0
    capsys.readouterr()
    assert cli(["drift", "check", "emb", "--from", window, "--require", "output_embedding*"]) == 1
    err = capsys.readouterr().err
    assert "output_embedding.shift" in err and "not scored" in err
    assert cli(["drift", "check", "emb", "--from", window, "--json", "--require", "latency_ms.psi"]) == 0
    capsys.readouterr()
    assert cli(["drift", "check", "emb", "--from", window, "--require", "no_such_signal"]) == 1
    assert "no_such_signal" in capsys.readouterr().err


def test_cli_errors_and_listing(tmp_path, capsys):
    assert cli(["drift", "check", "missing", "--from", "x"]) == 1
    assert "drift baseline save missing" in capsys.readouterr().err
    assert cli(["drift", "baselines"]) == 0
    assert "No baselines" in capsys.readouterr().out
    base = write(tmp_path / "base.jsonl", baseline_records(50))
    assert cli(["drift", "baseline", "save", "bad/name", "--from", base]) == 1
    assert cli(["drift", "baseline", "save", "p2", "--from", base, "--where",
                "model_parameters.model_name=nothing"]) == 1
    assert cli(["drift", "baseline", "save", "p2", "--from", base, "--json"]) == 0
    capsys.readouterr()
    assert cli(["drift", "check", "p2", "--from", base, "--threshold", "nope=1"]) == 1
    assert "unknown threshold" in capsys.readouterr().err
    assert cli(["drift", "check", "p2", "--from", base, "--threshold", "embedding_alpha=nan"]) == 1
    assert "drift check --help" in capsys.readouterr().err
    assert cli(["drift", "baselines", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [b["name"] for b in listed["baselines"]] == ["p2"]
    saved = (tmp_path / "home" / "baselines" / "p2.json").read_text()
    assert str(tmp_path) not in saved  # host path dropped: basename only


def test_embedding_spread_and_shift_unavailable_without_native_extension():
    rng = random.Random(5)
    base = [rec(i, 100, f"answer {i}") for i in range(60)]

    def embed(texts):
        return [[1.0 + rng.random(), rng.random()] for _ in texts]

    profile = bl.build_profile(base, "p", embed=embed)
    assert profile["embedding"]["kernel"] is None  # _native is mocked under tests/
    by = {s["signal"]: s for s in bl.check(profile, base[:40], embed=embed)["signals"]}
    for name in ("output_embedding.spread", "output_embedding.shift"):
        assert by[name]["state"] == "unavailable"
        assert "without the native extension" in by[name]["reading"]


def test_cli_validity_reports_the_first_window_needing_attention(tmp_path, capsys):
    records = baseline_records(600) + drifted_records(200)
    for i, r in enumerate(records):
        r["started_at"] = f"2026-11-{1 + i // 1440:02d}T{(i // 60) % 24:02d}:{i % 60:02d}:00+00:00"
    path = write(tmp_path / "stream.jsonl", list(reversed(records)))  # sorted by start time
    assert cli(["drift", "validity", "--from", path, "--baseline-n", "300",
                "--window-n", "100", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert [w["start"] for w in result["windows"]] == [300, 400, 500, 600, 700]
    assert [w["state"] for w in result["windows"]][:3] == ["ok", "ok", "ok"]
    assert result["first_attention"] == 3 and result["valid_records"] == 300
    undated = write(tmp_path / "undated.jsonl", [
        {k: v for k, v in r.items() if k not in ("started_at", "ended_at")} for r in baseline_records(60)])
    assert cli(["drift", "validity", "--from", undated, "--baseline-n", "30", "--window-n", "30"]) == 0
    assert "records 30-59" in capsys.readouterr().out
    assert cli(["drift", "validity", "--from", path, "--baseline-n", "300", "--window-n", "100"]) == 0
    out = capsys.readouterr().out
    assert "Valid for 300 records; window 3 is the first" in out
    assert "read that window with briefcase-ai drift check" in out
    assert cli(["drift", "validity", "--from", path, "--baseline-n", "790", "--window-n", "100"]) == 1
    assert "needs at least 890 records" in capsys.readouterr().err
    assert cli(["drift", "validity", "--from", path, "--baseline-n", "300", "--window-n", "100",
                "--threshold", "nope=1"]) == 1


def test_validity_counts_only_scored_windows_and_reports_order(tmp_path, capsys):
    records = baseline_records(50)
    v = bl.validity_window(records, baseline_n=30, window_n=10)
    assert [w["state"] for w in v["windows"]] == ["insufficient_data", "insufficient_data"]
    assert v["valid_windows"] == 0 and v["unscored_windows"] == 2 and v["valid_records"] == 0
    assert v["ordered_by"] == "time"
    del records[7]["started_at"]
    assert bl.validity_window(records, baseline_n=30, window_n=10)["ordered_by"] == "given_order"
    path = write(tmp_path / "few.jsonl", records)
    assert cli(["drift", "validity", "--from", path, "--baseline-n", "30", "--window-n", "10"]) == 0
    out = capsys.readouterr().out
    assert "No window could be scored: use --window-n of at least 30" in out
    assert "windows follow the order selected" in out
    assert cli(["drift", "validity", "--from", path, "--baseline-n", "10", "--window-n", "10"]) == 0
    assert "use --baseline-n and --window-n of at least 30" in capsys.readouterr().out


def test_embed_hook_must_return_one_vector_per_text():
    base = [rec(i, 100, f"answer {i}") for i in range(40)]
    with pytest.raises(ValueError, match="returned 39 vectors for 40 texts"):
        bl.build_profile(base, "p", embed=lambda texts: [[1.0, 0.0]] * (len(texts) - 1))


def test_embed_hook_must_return_vectors_of_one_length():
    base = [rec(i, 100, f"answer {i}") for i in range(40)]
    with pytest.raises(ValueError, match="vectors of different lengths"):
        bl.build_profile(base, "p", embed=lambda texts: [[1.0, 0.0]] * (len(texts) - 1) + [[1.0]])


def test_window_embeddings_of_another_dimension_are_unavailable():
    base = [rec(i, 100, f"answer {i}") for i in range(40)]
    profile = bl.build_profile(base, "p", embed=lambda texts: [[1.0, float(i % 3)] for i, _ in enumerate(texts)])
    result = bl.check(profile, base, embed=lambda texts: [[1.0, 0.0, 2.0] for _ in texts])
    by = {s["signal"]: s for s in result["signals"]}
    for name in ("output_embedding", "output_embedding.spread", "output_embedding.shift"):
        assert by[name]["state"] == "unavailable"
        assert "3 dimensions, the baseline has 2" in by[name]["reading"]


def test_embed_hook_must_return_finite_values():
    base = [rec(i, 100, f"answer {i}") for i in range(40)]
    with pytest.raises(ValueError, match="non-finite"):
        bl.build_profile(base, "p", embed=lambda texts: [[float("nan")] for _ in texts])


def test_a_baseline_with_embeddings_checked_without_embed_lists_every_embedding_signal():
    base = [rec(i, 100, f"answer {i}") for i in range(40)]
    profile = bl.build_profile(base, "p", embed=lambda texts: [[1.0, float(i % 3)] for i, _ in enumerate(texts)])
    by = {s["signal"]: s for s in bl.check(profile, base)["signals"]}
    for name in ("output_embedding", "output_embedding.spread", "output_embedding.shift"):
        assert by[name]["state"] == "unavailable"
        assert "pass embed=" in by[name]["reading"]


def test_invalid_embedding_thresholds_raise():
    base = [rec(i, 100, f"answer {i}") for i in range(40)]
    profile = bl.build_profile(base, "p", embed=lambda texts: [[1.0, float(i % 3)] for i, _ in enumerate(texts)])
    for bad in ({"embedding_top": -1}, {"embedding_top": 1.5}, {"embedding_alpha": 0},
                {"embedding_shift_ratio": -1}, {"embedding_components": 0},
                {"embedding_distance": -0.1}, {"embedding_distance": -(10 ** 400)},
                {"embedding_spread_change": False},
                {"embedding_shift_ratio": float("inf")}):
        with pytest.raises(ValueError, match=next(iter(bad))):
            bl.check(profile, base, embed=lambda texts: [[1.0, 0.0] for _ in texts], thresholds=bad)
    with pytest.raises(ValueError, match="embedding_components"):
        bl.build_profile(base, "p", embed=lambda texts: [[1.0, 0.0]] * len(texts), embedding_components=1.5)
    np = pytest.importorskip("numpy")
    for bad in ({"embedding_top": np.bool_(True)}, {"embedding_alpha": np.str_("0.25")}):
        with pytest.raises(ValueError, match=next(iter(bad))):
            bl.check(profile, base, embed=lambda texts: [[1.0, 0.0] for _ in texts], thresholds=bad)
    report = bl.check(profile, base, embed=lambda texts: [[1.0, 0.0] for _ in texts],
                      thresholds={"embedding_alpha": np.float32(0.05)})
    assert report["thresholds"]["embedding_alpha"] == pytest.approx(0.05)


def test_cosine_does_not_depend_on_record_order():
    s = 1e-9
    quad = [[1.0, s], [s, 1.0], [-1.0, -s], [-s, -1.0]]
    base = [rec(i, 100, f"answer {i}") for i in range(40)]
    vecs = {f"answer {i}": quad[i % 4] for i in range(40)}
    profile = bl.build_profile(base, "p", embed=lambda texts: [vecs[t] for t in texts])
    profile["embedding"].pop("centroid_snr")  # exercise the cosine itself, not the noise guard
    rotated = base[2:] + base[:2]
    by = {x["signal"]: x for x in bl.check(profile, rotated, embed=lambda texts: [vecs[t] for t in texts])["signals"]}
    assert by["output_embedding"]["state"] == "unavailable"
    assert by["output_embedding"]["reading"] == "embedding centroids could not be compared"


def test_a_window_without_output_text_lists_every_embedding_signal():
    base = [rec(i, 100, f"answer {i}") for i in range(40)]
    profile = bl.build_profile(base, "p", embed=lambda texts: [[1.0, float(i % 3)] for i, _ in enumerate(texts)])
    by = {s["signal"]: s for s in bl.check(profile, [{}] * 30, embed=lambda t: [[1.0, 0.0]] * len(t))["signals"]}
    for name in ("output_embedding", "output_embedding.spread", "output_embedding.shift"):
        assert by[name]["state"] == "unavailable"
        assert "no output text" in by[name]["reading"]


def test_huge_embedding_values_do_not_overflow_the_cosine():
    base = [rec(i, 100, f"answer {i}") for i in range(30)]
    profile = bl.build_profile(base, "p", embed=lambda texts: [[1.0 + i % 2, 1.0] for i, _ in enumerate(texts)])
    by = {s["signal"]: s for s in bl.check(profile, base, embed=lambda t: [[1e308, 0.0]] * len(t))["signals"]}
    expected = 1 - 1.5 / math.hypot(1.5, 1.0)
    assert by["output_embedding"]["value"] == pytest.approx(expected, rel=1e-9)


def test_exactly_cancelling_centroids_are_not_compared():
    base = [rec(i, 100, f"answer {i}") for i in range(30)]
    vecs = [[1.0], [2.0], [-3.0]]
    profile = bl.build_profile(base, "p", embed=lambda texts: [vecs[i % 3] for i in range(len(texts))])
    profile["embedding"].pop("centroid_snr")  # exercise the cosine itself, not the noise guard
    window = [rec(i, 100, f"answer {i}") for i in range(45)]
    by = {s["signal"]: s for s in bl.check(
        profile, window, embed=lambda texts: [vecs[i % 3] for i in range(len(texts))])["signals"]}
    assert by["output_embedding"]["state"] == "unavailable"
    assert by["output_embedding"]["reading"] == "embedding centroids could not be compared"


def test_largest_float_embeddings_do_not_raise():
    base = [rec(i, 100, f"answer {i}") for i in range(30)]
    profile = bl.build_profile(base, "p", embed=lambda texts: [[1.0 + i % 2] for i in range(len(texts))])
    by = {s["signal"]: s for s in bl.check(
        profile, base, embed=lambda texts: [[sys.float_info.max]] * len(texts))["signals"]}
    assert by["output_embedding"]["value"] == pytest.approx(0.0, abs=1e-12)


def test_build_profile_checks_components_without_output_text():
    with pytest.raises(ValueError, match="embedding_components"):
        bl.build_profile([{}] * 30, "p", embed=lambda t: [[1.0]] * len(t), embedding_components=1.5)


def test_cosine_edge_inputs():
    from briefcase.drift import _stats
    assert _stats.cosine([1.0, float("nan")], [1.0, 2.0]) is None
    assert _stats.cosine([1.0, 14.0], [1.0, 14.0]) == 1.0
    assert _stats.cosine([2.0, 9.0], [4.0, 18.0]) == 1.0
    assert _stats.cosine([1.0, 10.0], [-1.0, -10.0]) == -1.0
    np = pytest.importorskip("numpy")
    assert _stats.cosine(np.array([1.0, 2.0]), np.array([1.0, 2.0])) == pytest.approx(1.0)


def test_check_accepts_an_iterator_of_records():
    base = baseline_records(200)
    profile = bl.build_profile(base, "p")
    assert bl.check(profile, iter(baseline_records(120, seed=9)))["n_window"] == 120


def test_cli_save_says_where_patterns_are_stored(tmp_path, capsys):
    path = write(tmp_path / "base.jsonl", baseline_records(60))
    assert cli(["drift", "baseline", "save", "w", "--from", path,
                "--where", "model_parameters.model_name=gpt-a"]) == 0
    assert "plus the --where patterns as typed" in capsys.readouterr().out
    assert cli(["drift", "baseline", "save", "x", "--from", path]) == 0
    assert "--where" not in capsys.readouterr().out.split("content")[1].split("\n")[0]


def _gauss_records(n, dims, seed, mean=None):
    r = random.Random(seed)
    mean = mean or [0.0] * dims
    vecs = {f"row {seed}-{i}": [m + r.gauss(0, 1) for m in mean] for i in range(n)}
    return [rec(i, 100, t) for i, t in enumerate(vecs)], vecs


def test_centred_embeddings_do_not_raise_a_cosine_alarm():
    base, bv = _gauss_records(300, 8, seed=21)
    window, wv = _gauss_records(300, 8, seed=22)
    vecs = {**bv, **wv}

    def embed(texts):
        return [vecs[t] for t in texts]

    profile = bl.build_profile(base, "p", embed=embed)
    by = {s["signal"]: s for s in bl.check(profile, window, embed=embed)["signals"]}
    cosine = by["output_embedding"]
    assert cosine["state"] == "unavailable"
    assert "sampling noise" in cosine["reading"]


def test_an_offset_centroid_still_raises_the_cosine_alarm():
    base, bv = _gauss_records(300, 8, seed=23, mean=[3.0] + [0.0] * 7)
    window, wv = _gauss_records(300, 8, seed=24, mean=[0.0, 3.0] + [0.0] * 6)
    vecs = {**bv, **wv}
    profile = bl.build_profile(base, "p", embed=lambda texts: [vecs[t] for t in texts])
    by = {s["signal"]: s for s in bl.check(profile, window, embed=lambda texts: [vecs[t] for t in texts])["signals"]}
    assert by["output_embedding"]["state"] == "attention"


def test_a_profile_without_the_centroid_noise_field_keeps_the_old_reading():
    base, bv = _gauss_records(300, 8, seed=21)
    window, wv = _gauss_records(300, 8, seed=22)
    vecs = {**bv, **wv}
    profile = bl.build_profile(base, "p", embed=lambda texts: [vecs[t] for t in texts])
    profile["embedding"].pop("centroid_snr", None)
    by = {s["signal"]: s for s in bl.check(profile, window, embed=lambda texts: [vecs[t] for t in texts])["signals"]}
    assert by["output_embedding"]["state"] == "attention"


def test_centroid_snr_threshold_is_validated():
    base, bv = _gauss_records(40, 2, seed=25)
    profile = bl.build_profile(base, "p", embed=lambda texts: [bv[t] for t in texts])
    with pytest.raises(ValueError, match="embedding_centroid_snr"):
        bl.check(profile, base, embed=lambda texts: [bv[t] for t in texts],
                 thresholds={"embedding_centroid_snr": -1})


def test_one_centred_side_is_enough_to_skip_the_cosine():
    base, bv = _gauss_records(300, 8, seed=26, mean=[3.0] + [0.0] * 7)
    window, wv = _gauss_records(300, 8, seed=27)
    vecs = {**bv, **wv}
    profile = bl.build_profile(base, "p", embed=lambda texts: [vecs[t] for t in texts])
    assert profile["embedding"]["centroid_snr"] > 4
    by = {s["signal"]: s for s in bl.check(profile, window, embed=lambda texts: [vecs[t] for t in texts])["signals"]}
    assert by["output_embedding"]["state"] == "unavailable"


def test_a_single_vector_counts_as_within_noise():
    assert bl._centroid_snr([[1.0, 2.0]], [1.0, 2.0]) == 0.0


def test_a_single_zero_vector_counts_as_within_noise():
    assert bl._centroid_snr([[0.0, 0.0]], [0.0, 0.0]) == 0.0
