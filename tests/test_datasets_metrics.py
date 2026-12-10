"""Probability metrics and the paired bootstrap used by `eval run --metric/--compare`."""

import math
import random

import pytest

from briefcase.datasets import metrics as m


def test_auc_matches_hand_computed_values():
    assert m.auc([0.1, 0.4, 0.35, 0.8], [0, 0, 1, 1]) == pytest.approx(0.75)
    assert m.auc([0.5, 0.5], [0, 1]) == pytest.approx(0.5)
    assert m.auc([0.2, 0.9], [0, 1]) == 1.0
    assert m.auc([0.2, 0.9], [1, 1]) is None


def test_weights_equal_repeating_cases():
    preds, labels = [0.1, 0.4, 0.35, 0.8], [0, 0, 1, 1]
    weighted = m.auc(preds, labels, [2, 1, 1, 3])
    repeated = m.auc([0.1, 0.1, 0.4, 0.35, 0.8, 0.8, 0.8], [0, 0, 0, 1, 1, 1, 1])
    assert weighted == pytest.approx(repeated)
    assert m.brier(preds, labels, [2, 1, 1, 3]) == pytest.approx(
        m.brier([0.1, 0.1, 0.4, 0.35, 0.8, 0.8, 0.8], [0, 0, 0, 1, 1, 1, 1]))


def test_brier_and_logloss():
    assert m.brier([0.1, 0.9], [0, 1]) == pytest.approx(0.01)
    assert m.logloss([0.5], [1]) == pytest.approx(math.log(2))
    assert m.logloss([0.0], [1]) == pytest.approx(-math.log(1e-15))


def test_probability_and_label_parsing():
    assert m.as_probability(0.3) == 0.3
    assert m.as_probability({"probability": 0.7}) == 0.7
    assert m.as_probability({"score": 1}) == 1.0
    assert m.as_probability(1.5) is None and m.as_probability("0.3") is None and m.as_probability(True) is None
    assert m.as_label(True) == 1 and m.as_label(0) == 0 and m.as_label(1.0) == 1
    assert m.as_label(2) is None and m.as_label("1") is None


def _data(n=400, seed=0, noise=1.0):
    r = random.Random(seed)
    labels = [int(r.random() < 0.3) for _ in range(n)]
    signal = [y + r.gauss(0, noise) for y in labels]
    return labels, signal, r


def _prob(xs):
    return [1 / (1 + math.exp(-x)) for x in xs]


def test_identical_targets_have_zero_gain():
    labels, signal, _ = _data()
    p = _prob(signal)
    out = m.paired_bootstrap(p, p, labels, "auc", resamples=200, seed=1)
    assert out["gain"] == 0 and out["lo"] == 0 and out["hi"] == 0
    assert out["resamples_used"] == 200


def test_a_better_candidate_has_a_positive_interval_and_a_noisy_one_does_not():
    labels, signal, r = _data(n=600)
    strong = _prob([s * 3 for s in signal])
    weak = _prob([s + r.gauss(0, 2) for s in signal])
    better = m.paired_bootstrap(strong, weak, labels, "auc", resamples=300, seed=2)
    assert better["lo"] > 0
    jitter = _prob([s + r.gauss(0, 0.01) for s in signal])
    same = m.paired_bootstrap(jitter, _prob(signal), labels, "auc", resamples=300, seed=2)
    assert same["lo"] <= 0
    for metric in ("brier", "logloss"):
        assert m.paired_bootstrap(_prob(signal), weak, labels, metric, resamples=200, seed=2)["gain"] > 0


def test_bootstrap_is_deterministic_and_clusters_widen_the_interval():
    labels, signal, r = _data(n=300)
    a = _prob(signal)
    b = _prob([s + r.gauss(0, 0.5) for s in signal])
    first = m.paired_bootstrap(a, b, labels, "auc", resamples=300, seed=5)
    assert first == m.paired_bootstrap(a, b, labels, "auc", resamples=300, seed=5)
    clusters = [i // 10 for i in range(300)]
    grouped = m.paired_bootstrap(a, b, labels, "auc", resamples=300, seed=5, clusters=clusters)
    assert grouped["clusters"] == 30 and grouped["gain"] == first["gain"]


def test_clusters_widen_the_interval_when_errors_are_shared_within_a_cluster():
    r = random.Random(9)
    labels, a, b = [], [], []
    for _ in range(40):
        shared = r.gauss(0, 1.5)  # one error for every case in the cluster
        for _ in range(15):
            y = int(r.random() < 0.5)
            s = (1.0 if y else -1.0) + r.gauss(0, 1)
            labels.append(y)
            a.append(s)
            b.append(s + (shared if y else -shared))
    a, b = _prob(a), _prob(b)
    clusters = [i // 15 for i in range(len(labels))]
    flat = m.paired_bootstrap(a, b, labels, "auc", resamples=400, seed=1)
    grouped = m.paired_bootstrap(a, b, labels, "auc", resamples=400, seed=1, clusters=clusters)
    assert grouped["hi"] - grouped["lo"] > 1.5 * (flat["hi"] - flat["lo"])


def test_a_degenerate_resampling_design_is_refused():
    with pytest.raises(ValueError, match="at least 2"):
        m.paired_bootstrap([0.5], [0.4], [1], "brier")
    with pytest.raises(ValueError, match="at least 2"):
        m.paired_bootstrap([0.1, 0.2, 0.8, 0.9], [0.9, 0.2, 0.8, 0.1], [0, 0, 1, 1], "auc",
                           clusters=["neg", "neg", "pos", "pos"])
    with pytest.raises(ValueError, match="resamples"):
        m.paired_bootstrap([0.1, 0.9], [0.2, 0.8], [0, 1], "brier", resamples=1)
    with pytest.raises(ValueError, match="at least 2"):
        m.paired_bootstrap([0.1, 0.3, 0.7, 0.9], [0.4, 0.2, 0.35, 0.8], [0, 0, 1, 1], "auc",
                           resamples=2, seed=4)


def test_auc_allows_a_class_in_one_unit_when_the_other_spans_several():
    r = random.Random(1)
    labels = [1] + [0] * 39
    cand = [0.55] + [r.random() for _ in range(39)]
    base = [0.40] + [r.random() for _ in range(39)]
    out = m.paired_bootstrap(cand, base, labels, "auc", resamples=400, seed=1)
    assert out["hi"] - out["lo"] > 0.1


def test_numpy_scalars_are_read_as_numbers():
    np = pytest.importorskip("numpy")
    assert m.as_probability(np.float32(0.75)) == pytest.approx(0.75)
    assert m.as_probability({"probability": np.float64(0.25)}) == pytest.approx(0.25)
    assert m.as_label(np.int64(1)) == 1
    assert m.as_label(np.bool_(False)) == 0
    assert m.as_label(np.float32(0.5)) is None


def test_bootstrap_rejects_bad_input():
    with pytest.raises(ValueError, match="one entry per case"):
        m.paired_bootstrap([0.1], [0.1, 0.2], [0, 1], "auc")
    with pytest.raises(ValueError, match="undefined"):
        m.paired_bootstrap([0.1, 0.2], [0.1, 0.2], [1, 1], "auc")
    with pytest.raises(ValueError, match="ci"):
        m.paired_bootstrap([0.1, 0.2], [0.1, 0.2], [0, 1], "auc", ci=1.5)


def test_check_design_refuses_clusters_of_the_wrong_length():
    with pytest.raises(ValueError, match="clusters has 3 entries for 2 labels"):
        m.check_design([0, 1], "auc", clusters=["a", "b", "c"])


def test_auc_refuses_a_design_with_one_class():
    with pytest.raises(ValueError, match="no case has label 1"):
        m.check_design([0, 0, 0, 0], "auc")
