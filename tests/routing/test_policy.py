"""Tests for versioned routing policies."""

from datetime import datetime, timedelta, timezone, tzinfo

import pytest

from briefcase.routing import (
    AgentRouter,
    AgentRoutingDecision,
    PolicyRegistry,
    PolicyRule,
    PolicyVersion,
)


UTC = timezone.utc


def _ts(days: int = 0) -> datetime:
    return datetime(2026, 4, 17, tzinfo=UTC) + timedelta(days=days)


def _v1() -> PolicyVersion:
    return PolicyVersion(
        policy_id="stablecoin_router",
        version="1.0.0",
        rules=[
            PolicyRule(
                rule_id="r1",
                condition={"jurisdiction": "US"},
                choice="USDC",
                rationale="US regulatory alignment",
            ),
            PolicyRule(
                rule_id="r2",
                condition={"jurisdiction": {"in": ["LATAM", "SEA"]}},
                choice="USDT",
                rationale="EM liquidity",
            ),
        ],
        default_choice="USDC",
    )


def _v2() -> PolicyVersion:
    # Regulatory shift — LATAM now routes USDC.
    return PolicyVersion(
        policy_id="stablecoin_router",
        version="2.0.0",
        rules=[
            PolicyRule(
                rule_id="r1",
                condition={"jurisdiction": {"in": ["US", "LATAM"]}},
                choice="USDC",
                rationale="Compliant issuer across both corridors",
            ),
            PolicyRule(
                rule_id="r2",
                condition={"jurisdiction": "SEA"},
                choice="USDT",
                rationale="SEA still needs USDT liquidity",
            ),
        ],
        default_choice="USDC",
    )


# --------------------------------------------------------------------------
# Rule evaluation
# --------------------------------------------------------------------------

def test_rule_equality_match():
    r = PolicyRule(rule_id="r", condition={"jurisdiction": "US"}, choice="USDC")
    assert r.matches({"jurisdiction": "US"})
    assert not r.matches({"jurisdiction": "EU"})


def test_rule_in_operator():
    r = PolicyRule(
        rule_id="r",
        condition={"jurisdiction": {"in": ["US", "EU"]}},
        choice="USDC",
    )
    assert r.matches({"jurisdiction": "US"})
    assert not r.matches({"jurisdiction": "LATAM"})


def test_rule_ne_operator():
    r = PolicyRule(
        rule_id="r", condition={"tier": {"ne": "blocked"}}, choice="proceed"
    )
    assert r.matches({"tier": "ok"})
    assert not r.matches({"tier": "blocked"})


def test_rule_unknown_operator_is_loud():
    r = PolicyRule(
        rule_id="r", condition={"x": {"wat": 1}}, choice="c"
    )
    with pytest.raises(KeyError):
        r.matches({"x": 1})


def test_policy_version_first_match_wins():
    p = _v1()
    result = p.select({"jurisdiction": "US"})
    assert result.choice == "USDC"
    assert result.matched_rule_id == "r1"
    assert result.policy_version == "1.0.0"


def test_policy_version_default_when_no_match():
    p = _v1()
    result = p.select({"jurisdiction": "EU"})
    assert result.choice == "USDC"  # default
    assert result.matched_rule_id is None
    assert result.rationale == "default_choice"


def test_policy_version_no_match_no_default():
    p = PolicyVersion(
        policy_id="p", version="1", rules=[], default_choice=None,
    )
    result = p.select({"x": 1})
    assert result.choice is None
    assert result.rationale == "no_match"


# --------------------------------------------------------------------------
# Registry versioning
# --------------------------------------------------------------------------

def test_registry_get_latest_after_publish():
    reg = PolicyRegistry()
    reg.publish(_v1(), valid_from=_ts(0), transaction_time=_ts(0))
    loaded = reg.get("stablecoin_router")
    assert loaded is not None
    assert loaded.version == "1.0.0"


def test_registry_as_of_returns_historical_version():
    """The core replay primitive for policy governance."""
    reg = PolicyRegistry()
    reg.publish(_v1(), valid_from=_ts(0), transaction_time=_ts(0))
    reg.publish(_v2(), valid_from=_ts(30), transaction_time=_ts(30))

    # As-of day 10: v1 is in effect.
    loaded = reg.get("stablecoin_router", as_of_transaction_time=_ts(10))
    assert loaded.version == "1.0.0"

    # As-of day 60: v2 is in effect.
    loaded = reg.get("stablecoin_router", as_of_transaction_time=_ts(60))
    assert loaded.version == "2.0.0"


def test_registry_history_returns_all_versions():
    reg = PolicyRegistry()
    reg.publish(_v1(), valid_from=_ts(0))
    reg.publish(_v2(), valid_from=_ts(30))
    hist = reg.history("stablecoin_router")
    assert [v.version for v in hist] == ["1.0.0", "2.0.0"]


def test_registry_returns_none_for_unknown_policy():
    reg = PolicyRegistry()
    assert reg.get("missing") is None


# --------------------------------------------------------------------------
# Agent router — end-to-end replay
# --------------------------------------------------------------------------

def test_agent_router_replays_historical_rule():
    """The Bridge replay scenario: on April 17, why did the agent pick USDT for LATAM?

    Answer must be "rule r2 of policy v1.0.0 fired". Under v2.0.0 (published
    later) the same context would have picked USDC — reading the current
    policy would be wrong.
    """
    reg = PolicyRegistry()
    reg.publish(_v1(), valid_from=_ts(0), transaction_time=_ts(0))
    reg.publish(_v2(), valid_from=_ts(30), transaction_time=_ts(30))

    router = AgentRouter(
        reg,
        use_case="cross_border_payout",
        policy_id="stablecoin_router",
    )

    # At decision time (day 5), v1 was in effect — LATAM routes USDT.
    decision_historical = router.route(
        {"jurisdiction": "LATAM"},
        as_of_transaction_time=_ts(5),
    )
    assert decision_historical.selected == "USDT"
    assert decision_historical.matched_rule_id == "r2"
    assert decision_historical.policy_version == "1.0.0"

    # Without the clamp, the current (v2) policy says LATAM routes USDC.
    decision_current = router.route({"jurisdiction": "LATAM"})
    assert decision_current.selected == "USDC"
    assert decision_current.policy_version == "2.0.0"

    # That divergence is exactly what examiners need to see reproduced.
    assert decision_historical.selected != decision_current.selected


def test_agent_routing_decision_carries_evidence_refs():
    reg = PolicyRegistry()
    reg.publish(_v1(), valid_from=_ts(0))
    router = AgentRouter(
        reg, use_case="x", policy_id="stablecoin_router"
    )
    d = router.route({"jurisdiction": "US"}, evidence_refs=["rec-1", "rec-2"])
    assert d.evidence_refs == ["rec-1", "rec-2"]


def test_agent_router_raises_when_policy_not_visible_at_clamp():
    reg = PolicyRegistry()
    reg.publish(_v1(), valid_from=_ts(100), transaction_time=_ts(100))
    router = AgentRouter(reg, use_case="x", policy_id="stablecoin_router")
    with pytest.raises(LookupError):
        # Clamp before the policy was published.
        router.route({"jurisdiction": "US"}, as_of_transaction_time=_ts(10))


def test_agent_routing_decision_serialises():
    d = AgentRoutingDecision(
        decision_id="d1",
        use_case="x",
        context={"jurisdiction": "US"},
        candidates=["USDC", "USDT"],
        selected="USDC",
        policy_id="p",
        policy_version="1.0.0",
        matched_rule_id="r1",
    )
    dd = d.to_dict()
    assert dd["decision_id"] == "d1"
    assert dd["selected"] == "USDC"
    # decided_at is serialized as ISO-8601 string.
    assert isinstance(dd["decided_at"], str)


def test_agent_router_pins_decided_at_when_given():
    reg = PolicyRegistry()
    reg.publish(_v1(), valid_from=_ts(0), transaction_time=_ts(0))
    router = AgentRouter(reg, use_case="x", policy_id="stablecoin_router")
    d = router.route({"jurisdiction": "US"}, decided_at=_ts(1))
    assert d.decided_at == _ts(1)


def test_agent_router_defaults_decided_at_to_now():
    reg = PolicyRegistry()
    reg.publish(_v1(), valid_from=_ts(0))
    router = AgentRouter(reg, use_case="x", policy_id="stablecoin_router")
    before = datetime.now(UTC)
    d = router.route({"jurisdiction": "US"})
    after = datetime.now(UTC)
    assert before <= d.decided_at <= after


def test_agent_router_skips_version_not_yet_effective_at_decision():
    """v2 is published on day 1 but takes effect on day 30. A day-5 decision uses v1."""
    reg = PolicyRegistry()
    reg.publish(_v1(), valid_from=_ts(0), transaction_time=_ts(0))
    reg.publish(_v2(), valid_from=_ts(30), transaction_time=_ts(1))
    router = AgentRouter(reg, use_case="x", policy_id="stablecoin_router")

    d = router.route({"jurisdiction": "LATAM"}, decided_at=_ts(5))
    assert d.policy_version == "1.0.0"
    assert d.selected == "USDT"

    later = router.route({"jurisdiction": "LATAM"}, decided_at=_ts(31))
    assert later.policy_version == "2.0.0"
    assert later.selected == "USDC"


def test_agent_router_raises_when_only_version_is_not_yet_effective():
    reg = PolicyRegistry()
    reg.publish(_v1(), valid_from=_ts(10), transaction_time=_ts(0))
    router = AgentRouter(reg, use_case="x", policy_id="stablecoin_router")
    with pytest.raises(LookupError):
        router.route({"jurisdiction": "US"}, decided_at=_ts(5))


def test_agent_router_records_transaction_clamp_as_decision_time():
    reg = PolicyRegistry()
    reg.publish(_v1(), valid_from=_ts(0), transaction_time=_ts(0))
    router = AgentRouter(reg, use_case="x", policy_id="stablecoin_router")
    d = router.route({"jurisdiction": "US"}, as_of_transaction_time=_ts(5))
    assert d.decided_at == _ts(5)


def test_agent_router_rejects_naive_decided_at():
    reg = PolicyRegistry()
    reg.publish(_v1(), valid_from=_ts(0), transaction_time=_ts(0))
    router = AgentRouter(reg, use_case="x", policy_id="stablecoin_router")
    with pytest.raises(ValueError, match="timezone-aware"):
        router.route({"jurisdiction": "US"}, decided_at=datetime(2026, 4, 20))


def test_agent_router_rejects_naive_transaction_cutoff():
    reg = PolicyRegistry()
    reg.publish(_v1(), valid_from=_ts(0), transaction_time=_ts(0))
    router = AgentRouter(reg, use_case="x", policy_id="stablecoin_router")
    with pytest.raises(ValueError, match="timezone-aware"):
        router.route({"jurisdiction": "US"}, as_of_transaction_time=datetime(2026, 4, 20))


def test_agent_router_rejects_tzinfo_without_offset():
    class NoOffset(tzinfo):
        def utcoffset(self, dt):
            return None

    reg = PolicyRegistry()
    reg.publish(_v1(), valid_from=_ts(0), transaction_time=_ts(0))
    router = AgentRouter(reg, use_case="x", policy_id="stablecoin_router")
    with pytest.raises(ValueError, match="timezone-aware"):
        router.route({"jurisdiction": "US"}, decided_at=datetime(2026, 4, 20, tzinfo=NoOffset()))


def test_agent_router_ignores_version_published_after_decided_at():
    """A day-5 decision cannot use a version published on day 10."""
    reg = PolicyRegistry()
    reg.publish(_v1(), valid_from=_ts(0), transaction_time=_ts(0))
    reg.publish(_v2(), valid_from=_ts(0), transaction_time=_ts(10))
    router = AgentRouter(reg, use_case="x", policy_id="stablecoin_router")
    d = router.route({"jurisdiction": "LATAM"}, decided_at=_ts(5))
    assert d.policy_version == "1.0.0"


def test_agent_router_orders_repeated_local_hour_by_utc():
    """01:30 in New York occurs twice on 1 Nov 2026; the first is 05:30 UTC."""
    class NewYorkFallBack(tzinfo):
        """UTC-4 before the 1 Nov 2026 repeat of 01:00-02:00, UTC-5 for the repeat (fold=1)."""

        def utcoffset(self, dt):
            return timedelta(hours=-5 if dt.fold else -4)

        def dst(self, dt):
            return timedelta(0)

    ny = NewYorkFallBack()
    first = datetime(2026, 11, 1, 1, 30, fold=0, tzinfo=ny)
    second = datetime(2026, 11, 1, 1, 30, fold=1, tzinfo=ny)
    reg = PolicyRegistry()
    reg.publish(_v1(), valid_from=_ts(0), transaction_time=_ts(0))
    reg.publish(_v2(), valid_from=second, transaction_time=_ts(0))
    router = AgentRouter(reg, use_case="x", policy_id="stablecoin_router")
    d = router.route({"jurisdiction": "LATAM"}, decided_at=first)
    assert d.policy_version == "1.0.0"


def test_agent_router_ignores_future_dated_publication_by_default():
    reg = PolicyRegistry()
    reg.publish(_v1(), valid_from=_ts(0), transaction_time=_ts(0))
    reg.publish(
        _v2(),
        valid_from=_ts(0),
        transaction_time=datetime.now(UTC) + timedelta(days=1),
    )
    router = AgentRouter(reg, use_case="x", policy_id="stablecoin_router")
    d = router.route({"jurisdiction": "LATAM"})
    assert d.policy_version == "1.0.0"


def test_registry_keeps_an_empty_store_it_was_given():
    from briefcase.bitemporal import InMemoryBitemporalStore
    from briefcase.bitemporal.backends import SqliteBitemporalBackend

    def check(store):
        reg = PolicyRegistry(store)
        assert reg.store is store
        reg.publish(_v1(), valid_from=_ts(0), transaction_time=_ts(0))
        assert len(store) == 1

    check(InMemoryBitemporalStore())
    with SqliteBitemporalBackend(":memory:", wal=False) as store:
        check(store)


def test_publish_refuses_a_version_label_already_published():
    reg = PolicyRegistry()
    reg.publish(_v1(), valid_from=_ts(0), transaction_time=_ts(0))
    changed = PolicyVersion(
        policy_id="stablecoin_router",
        version="1.0.0",
        rules=[PolicyRule(rule_id="r1", condition={}, choice="USDT")],
        default_choice=None,
    )
    for policy in (changed, _v1()):
        with pytest.raises(ValueError, match="1.0.0"):
            reg.publish(policy, valid_from=_ts(1), transaction_time=_ts(1))
    assert len(reg.history("stablecoin_router")) == 1


def test_publish_refuses_a_reused_label_on_a_sqlite_store():
    from briefcase.bitemporal.backends import SqliteBitemporalBackend

    with SqliteBitemporalBackend(":memory:", wal=False) as store:
        reg = PolicyRegistry(store)
        reg.publish(_v1(), valid_from=_ts(0), transaction_time=_ts(0))
        with pytest.raises(ValueError, match="1.0.0"):
            reg.publish(_v1(), valid_from=_ts(-1), transaction_time=_ts(1))
        reg.publish(_v2(), valid_from=_ts(1), transaction_time=_ts(1))
        assert [p.version for p in reg.history("stablecoin_router")] == ["1.0.0", "2.0.0"]


def test_registry_pickles():
    import pickle

    reg = PolicyRegistry()
    reg.publish(_v1(), valid_from=_ts(0), transaction_time=_ts(0))
    copy = pickle.loads(pickle.dumps(reg))
    copy.publish(_v2(), valid_from=_ts(1), transaction_time=_ts(1))
    assert len(copy.history("stablecoin_router")) == 2


def test_publish_uses_append_unique_when_the_store_has_it():
    from briefcase.bitemporal import DuplicateValueError, InMemoryBitemporalStore

    calls = []

    class Spy(InMemoryBitemporalStore):
        def append_unique(self, record, *, value_field):
            calls.append(value_field)
            super().append_unique(record, value_field=value_field)

        def history(self, key):
            raise AssertionError("publish must not read history before append_unique")

    reg = PolicyRegistry(Spy())
    reg.publish(_v1(), valid_from=_ts(0), transaction_time=_ts(0))
    with pytest.raises(DuplicateValueError, match="stablecoin_router.*1.0.0"):
        reg.publish(_v1(), valid_from=_ts(1), transaction_time=_ts(1))
    assert calls == ["version", "version"]


def test_publish_checks_history_on_a_store_without_append_unique():
    from briefcase.bitemporal import DuplicateValueError, InMemoryBitemporalStore

    class Plain:
        def __init__(self):
            self._inner = InMemoryBitemporalStore()
            self.append = self._inner.append
            self.append_many = self._inner.append_many
            self.history = self._inner.history
            self.latest = self._inner.latest
            self.as_of = self._inner.as_of
            self.keys = self._inner.keys

    reg = PolicyRegistry(Plain())
    reg.publish(_v1(), valid_from=_ts(0), transaction_time=_ts(0))
    with pytest.raises(DuplicateValueError, match="1.0.0"):
        reg.publish(_v1(), valid_from=_ts(1), transaction_time=_ts(1))
    reg.publish(_v2(), valid_from=_ts(1), transaction_time=_ts(1))
    assert [p.version for p in reg.history("stablecoin_router")] == ["1.0.0", "2.0.0"]


def test_pickled_registry_still_refuses_a_reused_label():
    import pickle

    reg = PolicyRegistry()
    reg.publish(_v1(), valid_from=_ts(0), transaction_time=_ts(0))
    copy = pickle.loads(pickle.dumps(reg))
    with pytest.raises(ValueError, match="1.0.0"):
        copy.publish(_v1(), valid_from=_ts(1), transaction_time=_ts(1))


def test_publish_uses_append_unique_forwarded_by_a_proxy():
    from briefcase.bitemporal import DuplicateValueError, InMemoryBitemporalStore

    calls = []

    class Proxy:
        def __init__(self):
            self._inner = InMemoryBitemporalStore()

        def __getattr__(self, name):
            if name == "append_unique":
                calls.append(name)
            return getattr(self._inner, name)

    reg = PolicyRegistry(Proxy())
    reg.publish(_v1(), valid_from=_ts(0), transaction_time=_ts(0))
    with pytest.raises(DuplicateValueError):
        reg.publish(_v1(), valid_from=_ts(1), transaction_time=_ts(1))
    assert calls == ["append_unique", "append_unique"]


def test_publish_refuses_a_str_label_after_the_same_userstring_label():
    from collections import UserString

    from briefcase.bitemporal import DuplicateValueError

    reg = PolicyRegistry()
    first = PolicyVersion.from_dict({**_v1().to_dict(), "version": UserString("1.0.0")})
    reg.publish(first, valid_from=_ts(0), transaction_time=_ts(0))
    with pytest.raises(DuplicateValueError):
        reg.publish(_v1(), valid_from=_ts(1), transaction_time=_ts(1))


def test_publish_refuses_a_str_label_after_an_equal_non_string_label():
    from briefcase.bitemporal import DuplicateValueError

    class Label:
        def __init__(self, text):
            self.text = text

        def __eq__(self, other):
            return other == self.text

    reg = PolicyRegistry()
    first = PolicyVersion.from_dict({**_v1().to_dict(), "version": Label("1.0.0")})
    reg.publish(first, valid_from=_ts(0), transaction_time=_ts(0))
    with pytest.raises(DuplicateValueError):
        reg.publish(_v1(), valid_from=_ts(1), transaction_time=_ts(1))


def test_publish_refuses_a_label_held_by_a_mapping_payload():
    from collections import UserDict

    from briefcase.bitemporal import BitemporalRecord, DuplicateValueError

    reg = PolicyRegistry()
    reg._store.append(BitemporalRecord.new(
        key="policy:stablecoin_router", valid_time=_ts(0),
        value=UserDict(_v1().to_dict()), source="legacy"))
    with pytest.raises(DuplicateValueError):
        reg.publish(_v1(), valid_from=_ts(1), transaction_time=_ts(1))


def test_publish_refuses_a_label_held_by_a_row_with_get_that_is_not_a_mapping():
    from briefcase.bitemporal import BitemporalRecord, DuplicateValueError

    class Row(list):
        """Like psycopg2's DictRow: a list with named lookup through get."""

        def __init__(self, d):
            super().__init__(d.values())
            self._names = list(d)

        def get(self, name, default=None):
            return self[self._names.index(name)] if name in self._names else default

    reg = PolicyRegistry()
    reg._store.append(BitemporalRecord.new(
        key="policy:stablecoin_router", valid_time=_ts(0),
        value=Row(_v1().to_dict()), source="legacy"))
    with pytest.raises(DuplicateValueError):
        reg.publish(_v1(), valid_from=_ts(1), transaction_time=_ts(1))
