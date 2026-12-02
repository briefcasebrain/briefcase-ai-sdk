"""ExaminerBundle end-to-end: build, serialize, verify, tamper-detect."""

import json
from datetime import datetime, timezone, timedelta

import pytest

from briefcase.bitemporal import (
    BitemporalRecord,
    InMemoryBitemporalStore,
)
from briefcase.compliance import ExaminerBundle, BundleIntegrityError
from briefcase.routing import (
    AgentRouter,
    PolicyRegistry,
    PolicyRule,
    PolicyVersion,
)


UTC = timezone.utc


def _ts(days: int = 0) -> datetime:
    return datetime(2026, 4, 17, tzinfo=UTC) + timedelta(days=days)


def _build_scenario():
    """Set up an evidence store, a policy registry, and a decision."""
    # Evidence: OFAC status for two counterparties.
    evidence = InMemoryBitemporalStore()
    ofac_clean = BitemporalRecord.new(
        key="ofac:counterparty:cp-42",
        valid_time=_ts(0),
        value={"sanctioned": False},
        source="ofac",
        transaction_time=_ts(0),
    )
    evidence.append(ofac_clean)

    # A version-1 policy.
    reg = PolicyRegistry()
    reg.publish(
        PolicyVersion(
            policy_id="payout_router",
            version="1.0.0",
            rules=[
                PolicyRule(
                    rule_id="r1",
                    condition={"sanctioned": False, "jurisdiction": "US"},
                    choice="USDC",
                    rationale="US clean: route USDC",
                ),
            ],
            default_choice="human_review",
        ),
        valid_from=_ts(0),
        transaction_time=_ts(0),
    )

    router = AgentRouter(
        reg, use_case="cross_border_payout", policy_id="payout_router"
    )
    decision = router.route(
        {"sanctioned": False, "jurisdiction": "US"},
        evidence_refs=[ofac_clean.record_id],
        decided_at=_ts(1),
    )
    return evidence, reg, decision, ofac_clean


def test_bundle_build_includes_decision_policy_and_evidence():
    evidence, reg, decision, ofac_clean = _build_scenario()
    bundle = ExaminerBundle.build(decision, evidence, reg)
    assert bundle.decision["selected"] == "USDC"
    assert bundle.policy is not None
    assert bundle.policy["version"] == "1.0.0"
    assert len(bundle.evidence) == 1
    assert bundle.evidence[0]["record_id"] == ofac_clean.record_id
    assert bundle.content_hash.startswith("sha256:")


def test_bundle_verify_roundtrips_cleanly():
    evidence, reg, decision, _ = _build_scenario()
    bundle = ExaminerBundle.build(decision, evidence, reg)

    payload = bundle.to_json()
    revived = ExaminerBundle.from_json(payload)
    revived.verify()  # does not raise


def test_bundle_detects_tamper():
    evidence, reg, decision, _ = _build_scenario()
    bundle = ExaminerBundle.build(decision, evidence, reg)

    tampered = json.loads(bundle.to_json())
    # Flip the selected choice; hash must stop matching.
    tampered["decision"]["selected"] = "USDT"
    tampered_bundle = ExaminerBundle.from_dict(tampered)
    with pytest.raises(BundleIntegrityError):
        tampered_bundle.verify()


def test_bundle_missing_evidence_raises():
    evidence, reg, decision, _ = _build_scenario()
    # Decision references a record not in the store.
    decision.evidence_refs.append("not-in-store")
    with pytest.raises(BundleIntegrityError):
        ExaminerBundle.build(decision, evidence, reg)


def test_bundle_reflects_policy_asof_decision():
    """Examiner-replay: bundle built later uses the policy that was in effect
    on the decision date, not whatever the registry currently holds."""
    evidence, reg, decision, _ = _build_scenario()

    # Publish a v2 policy long after the decision.
    reg.publish(
        PolicyVersion(
            policy_id="payout_router",
            version="2.0.0",
            rules=[PolicyRule(rule_id="r1", condition={}, choice="USDT")],
            default_choice=None,
        ),
        valid_from=_ts(100),
        transaction_time=_ts(100),
    )

    # Decision was made at decision.decided_at; bundle must reconstruct
    # the v1 policy, not v2.
    bundle = ExaminerBundle.build(decision, evidence, reg)
    assert bundle.policy["version"] == "1.0.0"


def test_bundle_skips_policy_published_early_but_not_yet_effective():
    """A version published before the decision but effective after it is not the policy in force."""
    evidence, reg, decision, _ = _build_scenario()
    reg.publish(
        PolicyVersion(
            policy_id="payout_router",
            version="2.0.0",
            rules=[PolicyRule(rule_id="r1", condition={}, choice="USDT")],
            default_choice=None,
        ),
        valid_from=_ts(30),
        transaction_time=_ts(0) + timedelta(hours=1),
    )
    bundle = ExaminerBundle.build(decision, evidence, reg)
    assert bundle.policy["version"] == "1.0.0"


def test_bundle_matches_router_on_transaction_clamp_replay():
    """Route and bundle pick the same version when only a publication cutoff is given."""
    evidence, reg, _, ofac_clean = _build_scenario()
    reg.publish(
        PolicyVersion(
            policy_id="payout_router",
            version="2.0.0",
            rules=[PolicyRule(rule_id="r1", condition={}, choice="USDT")],
            default_choice=None,
        ),
        valid_from=_ts(30),
        transaction_time=_ts(2),
    )
    router = AgentRouter(reg, use_case="cross_border_payout", policy_id="payout_router")
    decision = router.route(
        {"sanctioned": False, "jurisdiction": "US"},
        evidence_refs=[ofac_clean.record_id],
        as_of_transaction_time=_ts(5),
    )
    assert decision.policy_version == "1.0.0"
    bundle = ExaminerBundle.build(decision, evidence, reg)
    assert bundle.policy["version"] == decision.policy_version


def test_bundle_refuses_policy_version_other_than_the_decisions():
    """A backdated publication would make the bundle show a policy the decision did not use."""
    evidence, reg, decision, _ = _build_scenario()
    reg.publish(
        PolicyVersion(
            policy_id="payout_router",
            version="1.1.0",
            rules=[PolicyRule(rule_id="r1", condition={}, choice="USDT")],
            default_choice=None,
        ),
        valid_from=_ts(0) + timedelta(hours=1),
        transaction_time=_ts(0) + timedelta(hours=1),
    )
    with pytest.raises(BundleIntegrityError, match="1.1.0"):
        ExaminerBundle.build(decision, evidence, reg)


def test_bundle_refuses_when_no_policy_is_in_effect_at_the_decision():
    """The decision names a version, but none was in effect then: do not seal policy=None."""
    evidence, reg, decision, _ = _build_scenario()
    empty = PolicyRegistry()
    with pytest.raises(BundleIntegrityError, match="no policy"):
        ExaminerBundle.build(decision, evidence, empty)


def test_bundle_to_json_accepts_evidence_with_mixed_type_keys():
    bundle = ExaminerBundle({}, None, [{"value": {1: "a", "b": 2}}])
    revived = ExaminerBundle.from_json(bundle.to_json())
    assert revived.evidence == [{"value": {"1": "a", "b": 2}}]


def test_bundle_with_int_keys_verifies_after_a_json_round_trip():
    evidence, reg, decision, _ = _build_scenario()
    scores = BitemporalRecord.new(
        key="scores", valid_time=_ts(0), value={2: "low", 10: "high"},
        source="model", transaction_time=_ts(0),
    )
    evidence.append(scores)
    decision.evidence_refs.append(scores.record_id)
    bundle = ExaminerBundle.build(decision, evidence, reg)
    bundle.verify()
    ExaminerBundle.from_json(bundle.to_json()).verify()


def test_bundle_hash_of_string_keyed_content_is_unchanged():
    import hashlib

    from briefcase.integrity.canonical import canonical_json_compat

    evidence, reg, decision, ofac_clean = _build_scenario()
    bundle = ExaminerBundle.build(decision, evidence, reg)
    payload = {
        "schema_version": "1",
        "decision": decision.to_dict(),
        "policy": reg.get("payout_router", as_of_transaction_time=decision.decided_at,
                          as_of_valid_time=decision.decided_at).to_dict(),
        "evidence": [ofac_clean.to_dict()],
        "as_of_transaction_time": decision.decided_at.isoformat(),
    }
    expected = "sha256:" + hashlib.sha256(canonical_json_compat(payload).encode()).hexdigest()
    assert bundle.content_hash == expected


def test_bundle_keeps_its_content_as_built_and_verifies_after_export():
    from collections import OrderedDict, namedtuple

    Point = namedtuple("Point", "x y")
    evidence, reg, decision, _ = _build_scenario()
    value = OrderedDict([("p", Point({1: "a"}, (2, 3))),
                         ("s", {1: 0, chr(0xD800) + chr(0xDC00): 1, chr(0xE000): 2})])
    odd = BitemporalRecord.new(key="odd", valid_time=_ts(0), value=value,
                               source="model", transaction_time=_ts(0))
    evidence.append(odd)
    decision.evidence_refs.append(odd.record_id)
    bundle = ExaminerBundle.build(decision, evidence, reg)
    kept = next(e for e in bundle.evidence if e["record_id"] == odd.record_id)["value"]
    assert type(kept) is OrderedDict and kept == value
    assert isinstance(kept["p"], Point) and 1 in kept["p"].x
    bundle.verify()
    ExaminerBundle.from_json(bundle.to_json()).verify()


def test_hash_helper_agrees_and_duplicate_json_members_are_refused():
    from briefcase.compliance.bundle import examiner_content_hash

    evidence, reg, decision, _ = _build_scenario()
    scores = BitemporalRecord.new(key="scores", valid_time=_ts(0), value={2: "low", 10: "high"},
                                  source="model", transaction_time=_ts(0))
    evidence.append(scores)
    decision.evidence_refs.append(scores.record_id)
    bundle = ExaminerBundle.build(decision, evidence, reg)
    assert examiner_content_hash(bundle.to_dict()) == bundle.content_hash

    bundle.evidence[0]["value"] = {float("nan"): 1, float("nan"): 2}
    with pytest.raises(ValueError, match="two members"):
        bundle.verify()


def test_format_2_bundle_with_a_line_separator_in_a_string_verifies(tmp_path):
    from briefcase.compliance import verify_bundle

    evidence, reg, decision, _ = _build_scenario()
    note = BitemporalRecord.new(key="note", valid_time=_ts(0), value={"text": "a b"},
                                source="analyst", transaction_time=_ts(0))
    evidence.append(note)
    decision.evidence_refs.append(note.record_id)
    path = tmp_path / "b.zip"
    ExaminerBundle.build(decision, evidence, reg).to_bundle(path)
    report = verify_bundle(path)
    assert report.intact, report.problems


def test_empty_evidence_replaced_by_none_fails_verify():
    evidence, reg, decision, _ = _build_scenario()
    decision.evidence_refs.clear()
    bundle = ExaminerBundle.build(decision, evidence, reg)
    assert bundle.evidence == []
    bundle.evidence = None
    with pytest.raises(BundleIntegrityError):
        bundle.verify()
