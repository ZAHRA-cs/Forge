from datetime import datetime, timedelta, timezone
import itertools

import pytest

from forge.lifecycle.errors import InvalidTransition, UnsafeInfrastructureState
from forge.lifecycle.policy import ACTIVE, TERMINAL, ValidationPolicy, allowed_transition, fresh, required_recovery


# Independently specified from the reviewed transition table, not EDGES.
EXPECTED_EDGES = {
    'queued': {'building', 'starting', 'failed', 'cancelled', 'recovery_required'},
    'building': {'starting', 'failed', 'cancelled', 'recovery_required'},
    'starting': {'validating', 'rejected', 'failed', 'cancelled', 'recovery_required'},
    'validating': {'switching', 'rejected', 'failed', 'cancelled', 'recovery_required'},
    'switching': {'verifying', 'recovery_required'},
    'verifying': {'succeeded', 'recovery_required'},
    'recovery_required': set(),
    'succeeded': set(), 'rejected': set(), 'failed': set(), 'cancelled': set(),
}
STATES = sorted(EXPECTED_EDGES)


@pytest.mark.parametrize('source,target', list(itertools.product(STATES, STATES)))
def test_entire_transition_matrix(source, target):
    if target in EXPECTED_EDGES[source]:
        allowed_transition(source, target)
    else:
        with pytest.raises(InvalidTransition):
            allowed_transition(source, target)


@pytest.mark.parametrize('outcome', ['succeeded', 'rejected', 'failed', 'cancelled', 'handoff'])
def test_recovery_always_requires_ownership_and_actual_routing(outcome):
    checks = required_recovery(ValidationPolicy().snapshot(), outcome)
    assert {'recovery.ownership', 'recovery.routing'} <= set(checks)
    if outcome == 'succeeded':
        assert {'candidate.identity', 'candidate.health', 'routing.candidate'} <= set(checks)
    elif outcome == 'handoff':
        assert 'recovery.rollback_target' in checks
    else:
        assert {'recovery.cleanup', 'recovery.baseline'} <= set(checks)


@pytest.mark.parametrize('offset', [-121, 6])
def test_stale_or_future_observation_is_not_safe(offset):
    now = datetime.now(timezone.utc)
    with pytest.raises(UnsafeInfrastructureState):
        fresh(now + timedelta(seconds=offset), now, ValidationPolicy().snapshot())


def test_state_vocabulary_matches_reviewed_graph():
    assert set(STATES) == ACTIVE | TERMINAL


def test_matrix_catches_an_injected_unsafe_edge(monkeypatch):
    from forge.lifecycle import policy
    monkeypatch.setitem(policy.EDGES, 'queued', policy.EDGES['queued'] | {'succeeded'})
    with pytest.raises(pytest.fail.Exception, match='DID NOT RAISE'):
        test_entire_transition_matrix('queued', 'succeeded')


def test_matrix_catches_an_injected_missing_legal_edge(monkeypatch):
    from forge.lifecycle import policy
    monkeypatch.setitem(policy.EDGES, 'queued', policy.EDGES['queued'] - {'building'})
    with pytest.raises(InvalidTransition):
        test_entire_transition_matrix('queued', 'building')
