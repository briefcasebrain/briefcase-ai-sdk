"""Embedding spread, shift and baseline validity through the real native extension,
on seeded synthetic embeddings with planted changes."""

import json

import pytest

from briefcase import _native
from briefcase.drift import baseline as bl

import embedding_scenarios as sc


def by_signal(result):
    return {s["signal"]: s for s in result["signals"]}


def test_narrowed_answers_flag_spread_and_nothing_else():
    c, base, same, narrow = sc.narrowed()
    profile = bl.build_profile(base, "vendor", embed=c.embed)
    assert bl.check(profile, same, embed=c.embed)["state"] == "ok"
    result = bl.check(profile, narrow, embed=c.embed)
    spread = by_signal(result)["output_embedding.spread"]
    assert spread["state"] == "attention"
    assert spread["value"] == pytest.approx(0.4, abs=0.05)
    assert "fell to 0.39x" in spread["reading"]
    assert by_signal(result)["output_embedding.shift"]["state"] == "ok"
    assert by_signal(result)["output_embedding"]["state"] == "ok"


def test_new_request_type_names_the_records_behind_the_shift():
    c, base, window, planted = sc.new_request_type()
    result = bl.check(bl.build_profile(base, "vendor", embed=c.embed), window, embed=c.embed)
    shift = by_signal(result)["output_embedding.shift"]
    assert shift["state"] == "attention"
    aligned = [a["record"] for a in shift["details"]["aligned"]]
    assert len(aligned) == 5 and set(aligned) <= planted
    assert shift["details"]["rare_share"] > 0.9
    assert by_signal(result)["output_embedding"]["state"] == "ok"  # cosine misses it


def test_same_move_is_ok_along_a_common_direction_and_flagged_along_a_rare_one():
    c, base, common, rare = sc.common_vs_rare()
    profile = bl.build_profile(base, "vendor", embed=c.embed)
    on_common = by_signal(bl.check(profile, common, embed=c.embed))
    on_rare = by_signal(bl.check(profile, rare, embed=c.embed))
    assert on_common["output_embedding.shift"]["state"] == "ok"
    assert on_rare["output_embedding.shift"]["state"] == "attention"
    assert on_rare["output_embedding.shift"]["value"] > 10 * on_common["output_embedding.shift"]["value"]
    for s in (on_common, on_rare):  # cosine distance cannot tell the two apart
        assert s["output_embedding"]["state"] == "ok"


def test_validity_window_ends_where_the_stream_changes():
    c, records = sc.stream(change_at=700)
    v = bl.validity_window(records, baseline_n=400, window_n=100, embed=c.embed)
    assert [w["start"] for w in v["windows"]] == [400, 500, 600, 700, 800, 900, 1000]
    assert v["first_attention"] == 3 and v["valid_records"] == 300
    assert v["windows"][3]["start"] == 700


def test_validity_window_with_no_change_stays_valid():
    c, records = sc.stream(change_at=1100)
    v = bl.validity_window(records, baseline_n=400, window_n=100, embed=c.embed)
    assert v["first_attention"] is None and v["valid_windows"] == 7


def test_profile_is_json_and_round_trips():
    c, base, _, narrow = sc.narrowed()
    profile = bl.build_profile(base, "vendor", embed=c.embed)
    kernel = profile["embedding"]["kernel"]
    assert kernel["n"] == 400 and kernel["dim"] == sc.DIM and len(kernel["components"]) == 16
    loaded = json.loads(json.dumps(profile))
    assert by_signal(bl.check(loaded, narrow, embed=c.embed))["output_embedding.spread"]["state"] == "attention"


def test_too_few_and_old_profiles_are_not_scored():
    c, base, _, narrow = sc.narrowed()
    profile = bl.build_profile(base, "vendor", embed=c.embed)
    few = by_signal(bl.check(profile, narrow[:10], embed=c.embed))
    assert few["output_embedding.spread"]["state"] == "insufficient_data"
    del profile["embedding"]["kernel"]
    old = by_signal(bl.check(profile, narrow, embed=c.embed))
    assert old["output_embedding.shift"]["state"] == "unavailable"
    assert "build it again" in old["output_embedding.shift"]["reading"]


def test_native_rejects_ragged_and_non_finite_vectors():
    with pytest.raises(ValueError):
        _native.embedding_profile([[1.0, 2.0], [1.0], [0.0, 1.0]], 4)
    with pytest.raises(ValueError):
        _native.embedding_profile([[1.0, float("nan")], [1.0, 0.0], [0.0, 1.0]], 4)
    profile = _native.embedding_profile([[1.0, 0.0], [0.0, 1.0], [1.0, 1.0]], 4)
    with pytest.raises(ValueError):
        _native.embedding_check(profile, [[1.0, 0.0, 0.0]] * 3, None)
    assert json.loads(profile)["dim"] == 2


def test_threshold_overrides_reach_the_kernel():
    c, base, _, narrow = sc.narrowed()
    profile = bl.build_profile(base, "vendor", embed=c.embed)
    strict = bl.check(profile, narrow, embed=c.embed, thresholds={"embedding_alpha": 1e-60})
    assert by_signal(strict)["output_embedding.spread"]["state"] == "ok"
    wide = bl.check(profile, narrow, embed=c.embed, thresholds={"embedding_spread_change": 0.7})
    assert by_signal(wide)["output_embedding.spread"]["state"] == "ok"
    c, base, window, _ = sc.new_request_type()
    lenient = bl.check(bl.build_profile(base, "vendor", embed=c.embed), window, embed=c.embed,
                       thresholds={"embedding_shift_ratio": 50.0, "embedding_top": 2})
    shift = by_signal(lenient)["output_embedding.shift"]
    assert shift["state"] == "ok" and len(shift["details"]["aligned"]) == 2


def test_aligned_ids_are_the_same_for_a_list_and_an_iterator():
    c, base, window, _ = sc.new_request_type()
    profile = bl.build_profile(base, "vendor", embed=c.embed)
    from_list = by_signal(bl.check(profile, window, embed=c.embed))["output_embedding.shift"]
    from_iter = by_signal(bl.check(profile, iter(window), embed=c.embed))["output_embedding.shift"]
    assert from_iter["details"]["aligned"] == from_list["details"]["aligned"]


def test_identical_baseline_embeddings_are_unavailable_not_an_error():
    c, base, window, _ = sc.new_request_type()
    same = lambda texts: [[0.1, 0.2, 0.3] for _ in texts]  # noqa: E731
    profile = bl.build_profile(base, "vendor", embed=same)
    assert profile["embedding"]["kernel"]["trace"] < 1e-20
    result = by_signal(bl.check(profile, window, embed=same))
    assert result["output_embedding.spread"]["state"] == "unavailable"
    assert "all identical" in result["output_embedding.shift"]["reading"]


def test_a_baseline_the_kernel_refuses_keeps_its_centroid():
    c, base, window, _ = sc.new_request_type()
    huge = lambda texts: [[1e31, float(i % 2)] for i in range(len(texts))]  # noqa: E731
    profile = bl.build_profile(base, "vendor", embed=huge)
    assert profile["embedding"]["kernel"] is None
    assert "outside 1e-30..1e30" in profile["embedding"]["kernel_error"]
    shift = by_signal(bl.check(profile, window, embed=huge))["output_embedding.shift"]
    assert shift["state"] == "unavailable" and "outside 1e-30..1e30" in shift["reading"]


def test_a_window_the_kernel_refuses_is_unavailable_not_an_error():
    c, base, window, _ = sc.new_request_type()
    profile = bl.build_profile(base, "vendor", embed=c.embed)
    huge = lambda texts: [[1e31] * sc.DIM for _ in texts]  # noqa: E731
    result = by_signal(bl.check(profile, window, embed=huge))
    assert result["output_embedding.shift"]["state"] == "unavailable"
    assert "outside 1e-30..1e30" in result["output_embedding.shift"]["reading"]


def test_a_large_threshold_disables_that_alert_only():
    c, base, window, _ = sc.new_request_type()
    profile = bl.build_profile(base, "vendor", embed=c.embed)
    with pytest.raises(ValueError, match="must be finite"):
        bl.check(profile, window, embed=c.embed, thresholds={"embedding_spread_change": float("inf")})
    report = bl.check(profile, window, embed=c.embed, thresholds={"embedding_spread_change": 1e300})
    json.dumps(report, allow_nan=False)
    assert "embedding_components" not in report["thresholds"]
    by = by_signal(report)
    assert by["output_embedding.spread"]["state"] == "ok"
    assert by["output_embedding.shift"]["state"] == "attention"
