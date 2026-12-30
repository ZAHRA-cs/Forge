"""Independent regressions for the two reviewed safety defects."""
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from forge.lifecycle.errors import UnsafeInfrastructureState, ValidationGateFailed
from forge.lifecycle.execution import RoutingObservation, SafeStopObservation, TrustedExecutionService
from forge.lifecycle.policy import ValidationPolicy, routing_evidence


ROUTE_FIELDS = ('routing_resource_ref', 'known', 'destination', 'release_id', 'slot', 'route_absent')


def absent_route():
    return dict(routing_resource_ref='route', known=True, destination=None,
                release_id=None, slot=None, route_absent=True)


@pytest.mark.parametrize('missing', ROUTE_FIELDS)
def test_routing_requires_every_observation_field(missing):
    data = absent_route()
    del data[missing]
    with pytest.raises(UnsafeInfrastructureState):
        routing_evidence(data, 'route')


@pytest.mark.parametrize('changes', [
    {'known': False}, {'known': 1}, {'route_absent': 1},
    {'route_absent': False}, {'destination': 'active'},
    {'release_id': str(uuid4())}, {'slot': 'blue'}, {'healthy': True},
    {'routing_resource_ref': 'different-route'},
])
def test_absence_cannot_be_inferred_from_unknown_or_contradictory_data(changes):
    with pytest.raises(UnsafeInfrastructureState):
        routing_evidence(absent_route() | changes, 'route')


@pytest.mark.parametrize('changes', [
    {'release_id': None}, {'slot': None}, {'destination': ''},
    {'release_id': 'latest'}, {'route_absent': True}, {'slot': 'red'},
])
def test_present_route_needs_complete_consistent_identity(changes):
    data = dict(routing_resource_ref='route', known=True, destination='container',
                release_id=str(uuid4()), slot='green', route_absent=False)
    with pytest.raises(UnsafeInfrastructureState):
        routing_evidence(data | changes, 'route')


def test_confirmed_absence_is_valid_only_when_explicit():
    assert routing_evidence(absent_route(), 'route')['route_absent'] is True


def setup_row(shared=False):
    now = datetime.now(timezone.utc)
    target = {'provider': 'docker', 'ref': 'target', 'config': {'routing_resource_ref': 'route'}}
    baseline_id, release_id = uuid4(), uuid4()
    baseline = SimpleNamespace(id=baseline_id, state='succeeded', slot='blue',
        runtime_resource_ref='healthy-blue', release_id=release_id, spec_snapshot={'target': target})
    row = SimpleNamespace(id=uuid4(), state_version=3, slot='blue', release_id=release_id,
        operation='rollback' if shared else 'deploy', rollback_target_deployment_id=baseline_id if shared else None,
        baseline_deployment_id=baseline_id if shared else None,
        runtime_resource_ref='healthy-blue' if shared else 'candidate',
        spec_snapshot={'target': target, 'validation_policy': ValidationPolicy().snapshot(),
                       'routing_before': {'destination': None, 'release_id': None}, 'routing_before_slot': None})
    session = MagicMock()
    session.get.return_value = baseline
    session.scalar.return_value = None
    return now, TrustedExecutionService(MagicMock(), clock=lambda: now), session, row


def test_regression_missing_routing_identity_cannot_pass_the_real_gate():
    now, service, session, row = setup_row()
    context = service._context(row, 'pre_switch')
    ticket = SimpleNamespace(id=uuid4(), data={'context': context, 'attempt': 1})
    result = SimpleNamespace(id=uuid4(), status='passed', checker_version='1', finished_at=now,
        evidence={'ticket_id': str(ticket.id), 'context': context,
                  'observation': {'routing_resource_ref': 'route', 'known': True}})
    session.scalar.side_effect = [ticket, result]
    with pytest.raises(ValidationGateFailed):
        service._gate(session, row, 'pre_switch', ['routing.precondition'])


def shared_stop(now, row):
    return SafeStopObservation(
        RoutingObservation(now, 'route', row.runtime_resource_ref, row.release_id,
                           known=True, slot='blue', route_absent=False),
        'target', row.runtime_resource_ref, False, True, False, True, True, True,
        candidate_kind='reused_baseline', candidate_preserved=True,
    )


def test_regression_safe_stop_preserves_reused_healthy_baseline():
    now, service, session, row = setup_row(shared=True)
    evidence = service._safe_stop(session, row, shared_stop(now, row), 'failed')
    assert evidence['candidate_removed'] is False
    assert evidence['candidate_preserved'] is True
    assert evidence['observed_routing']['destination'] == row.runtime_resource_ref


@pytest.mark.parametrize('changes', [
    {'candidate_removed': True}, {'candidate_removed': True, 'candidate_preserved': False},
    {'candidate_kind': 'created'}, {'candidate_preserved': False},
])
def test_reused_baseline_cannot_be_declared_removed_and_healthy(changes):
    now, service, session, row = setup_row(shared=True)
    with pytest.raises(UnsafeInfrastructureState):
        service._safe_stop(session, row, replace(shared_stop(now, row), **changes), 'failed')


def test_created_candidate_cannot_be_removed_while_it_is_still_routed():
    _, service, session, row = setup_row()
    cleanup = dict(candidate_resource_ref=row.runtime_resource_ref, candidate_kind='created',
                   candidate_removed=True, candidate_preserved=False, mutations_resolved=True)
    assert service._cleanup_matches(session, row, cleanup, routing={'destination': row.runtime_resource_ref}) is False


def test_baseline_alias_cannot_be_disguised_as_an_unrelated_candidate():
    _, service, session, row = setup_row(shared=True)
    row.operation = 'deploy'
    with pytest.raises(UnsafeInfrastructureState):
        service._candidate_kind(session, row)
