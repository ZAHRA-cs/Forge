"""Lifecycle transactions under actual forge_app grants; synthetic observations only."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, event, func, insert, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from test_schema import engines  # Reuse the existing disposable-database guard.
from forge.lifecycle import DeploymentLifecycleService, DeploymentRequest
from forge.lifecycle.errors import (
    ActiveDeploymentConflict, IdempotencyConflict, InvalidDeploymentRequest,
    InvalidTransition, PersistenceUnavailable, RecoveryUnresolved,
    StaleDeploymentVersion, StaleValidationAttempt, UnsafeInfrastructureState,
    ValidationGateFailed,
)
from forge.lifecycle.execution import (
    Artifact, CandidateObservation, CheckObservation, RoutingObservation,
    SafeStopObservation, StartCandidate, TransitionCommand, TrustedExecutionService,
)
from forge.models import Deployment, DeploymentEvent, Environment, Project, Release, ValidationResult


pytestmark = pytest.mark.integration


class Clock:
    def __init__(self):
        self.now = datetime.now(timezone.utc)

    def __call__(self):
        return self.now


@pytest.fixture
def lab(engines):
    runtime, owner = engines
    project_id, environment_id = uuid4(), uuid4()
    with runtime.begin() as connection:
        connection.execute(insert(Project).values(id=project_id, slug='lifecycle-' + project_id.hex,
            name='Synthetic lifecycle', repository_url='https://example.invalid/application.git'))
        connection.execute(insert(Environment).values(id=environment_id, project_id=project_id,
            name='test', target_ref='synthetic-target', target_config={'routing_resource_ref': 'synthetic-route'}))
    clock = Clock()
    factory = sessionmaker(runtime)
    result = dict(runtime=runtime, owner=owner, clock=clock,
                  admission=DeploymentLifecycleService(factory, clock=clock),
                  execution=TrustedExecutionService(factory, clock=clock),
                  request=DeploymentRequest(project_id, environment_id, idempotency_key=uuid4().hex))
    try:
        yield result
    finally:
        with owner.begin() as connection:
            ids = select(Deployment.id).where(Deployment.project_id == project_id)
            connection.execute(update(Environment).where(Environment.id == environment_id).values(current_deployment_id=None))
            connection.execute(delete(ValidationResult).where(ValidationResult.deployment_id.in_(ids)))
            connection.execute(delete(DeploymentEvent).where(DeploymentEvent.deployment_id.in_(ids)))
            connection.execute(update(Deployment).where(Deployment.project_id == project_id).values(
                operation='deploy', baseline_deployment_id=None, rollback_of_deployment_id=None, rollback_target_deployment_id=None))
            connection.execute(delete(Deployment).where(Deployment.project_id == project_id))
            connection.execute(delete(Release).where(Release.project_id == project_id))
            connection.execute(delete(Environment).where(Environment.id == environment_id))
            connection.execute(delete(Project).where(Project.id == project_id))


def advance(lab, view, action, payload=None):
    return lab['execution'].transition(TransitionCommand(view.id, view.version, action, payload))


def before_route(lab, view):
    snapshot = json.loads(view.snapshot_json)
    prior = snapshot['routing_before']
    return RoutingObservation(lab['clock'](), 'synthetic-route', prior['destination'],
                              UUID(prior['release_id']) if prior['release_id'] else None,
                              known=True, slot=snapshot['routing_before_slot'], route_absent=prior['destination'] is None)


def candidate(lab, request=None):
    view = lab['admission'].admit(request or lab['request']).deployment
    artifact = None
    if view.release_id is None:
        view = advance(lab, view, 'begin_build')
        artifact = Artifact('https://example.invalid/application.git', 'a' * 40,
                            docker_image_id='sha256:' + 'b' * 64, origin_target_ref='synthetic-target')
    prior = before_route(lab, view)
    slot = 'green' if prior.slot == 'blue' else 'blue'
    # Handoff can reuse the healthy blue baseline while actual routing is green.
    if json.loads(view.snapshot_json)['recovery_handoff']:
        with lab['runtime'].connect() as connection:
            slot = connection.scalar(select(Deployment.slot).where(Deployment.id == view.baseline_id))
    view = advance(lab, view, 'start_candidate', StartCandidate(slot, artifact, prior, True))
    resource = 'synthetic-' + view.id.hex
    if json.loads(view.snapshot_json)['recovery_handoff']:
        with lab['runtime'].connect() as connection:
            resource = connection.scalar(select(Deployment.runtime_resource_ref).where(Deployment.id == view.baseline_id))
    return advance(lab, view, 'candidate_started', CandidateObservation(lab['clock'](), resource, view.release_id, 'synthetic-target', slot))


def details(lab, view, key, actual=None, rollback_target=None):
    snapshot = json.loads(view.snapshot_json)
    route = {'routing_resource_ref': 'synthetic-route', 'known': True}
    candidate_route = dict(destination=view.resource_ref, release_id=str(view.release_id), slot=view.slot)
    if key == 'candidate.identity':
        return dict(resource_ref=view.resource_ref, release_id=str(view.release_id), target_ref='synthetic-target', slot=view.slot)
    if key == 'candidate.health':
        return dict(resource_ref=view.resource_ref, healthy=True)
    if key in ('routing.ownership', 'recovery.ownership'):
        return dict(routing_resource_ref='synthetic-route', exclusive_control=True, previous_executor_fenced=True)
    if key == 'routing.precondition':
        return route | snapshot['routing_before'] | {'slot': snapshot['routing_before_slot'], 'route_absent': snapshot['routing_before']['destination'] is None}
    if key == 'routing.candidate':
        return route | candidate_route | {'route_absent': False}
    if key == 'recovery.routing':
        assert actual is not None  # Tests supply actual routing explicitly.
        return route | actual | {'route_absent': actual['destination'] is None}
    if key == 'recovery.cleanup':
        kind = candidate_kind(lab, view)
        return dict(candidate_resource_ref=view.resource_ref, candidate_kind=kind,
                    candidate_removed=kind == 'created', candidate_preserved=kind == 'reused_baseline',
                    mutations_resolved=True, candidate_never_routed=True)
    if key == 'recovery.baseline':
        with lab['runtime'].connect() as connection:
            row = connection.execute(select(Deployment.runtime_resource_ref, Deployment.release_id, Deployment.slot)
                                     .where(Deployment.id == view.baseline_id)).first() if view.baseline_id else None
        return route | (dict(destination=row[0], release_id=str(row[1]), slot=row[2], healthy=True, route_absent=False) if row else
                        dict(destination=None, release_id=None, slot=None, route_absent=True))
    if key == 'recovery.rollback_target':
        return dict(target_deployment_id=str(rollback_target.id), release_id=str(rollback_target.release_id), artifact_available=True)
    raise AssertionError(key)


def check(lab, view, key, data=None, status='passed'):
    ticket = lab['execution'].request_validation(view.id, view.version, key)
    result = lab['execution'].record_validation(ticket, CheckObservation(status, lab['clock'](), '1', data if data is not None else details(lab, view, key)))
    return ticket, result


def gate(lab, view, phase):
    for key in json.loads(view.snapshot_json)['validation_policy'][phase]:
        check(lab, view, key)


def succeed(lab, request=None):
    view = candidate(lab, request)
    gate(lab, view, 'pre_switch')
    view = advance(lab, view, 'begin_switch')
    view = advance(lab, view, 'switch_confirmed', RoutingObservation(lab['clock'](), 'synthetic-route', view.resource_ref, view.release_id, known=True, slot=view.slot, route_absent=False))
    gate(lab, view, 'post_switch')
    return advance(lab, view, 'complete')


def candidate_kind(lab, view):
    if view.resource_ref is None:
        return 'not_created'
    if view.baseline_id:
        with lab['runtime'].connect() as connection:
            baseline_ref = connection.scalar(select(Deployment.runtime_resource_ref).where(Deployment.id == view.baseline_id))
        if baseline_ref == view.resource_ref:
            return 'reused_baseline'
    return 'created'


def safe_stop(lab, view, never_routed=True):
    kind = candidate_kind(lab, view)
    return SafeStopObservation(before_route(lab, view), 'synthetic-target', view.resource_ref,
                               kind == 'created', True, never_routed, view.baseline_id is not None, True, True,
                               candidate_kind=kind, candidate_preserved=kind == 'reused_baseline')


def test_complete_lifecycle_atomically_updates_current_and_events(lab):
    final = succeed(lab)
    assert final.state == 'succeeded'
    with lab['runtime'].connect() as connection:
        assert connection.scalar(select(Environment.current_deployment_id).where(Environment.id == final.environment_id)) == final.id
        versions = connection.scalars(select(DeploymentEvent.state_version).where(
            DeploymentEvent.deployment_id == final.id, DeploymentEvent.event_type == 'state_changed').order_by(DeploymentEvent.state_version)).all()
        assert versions == list(range(final.version + 1))


def test_replay_uses_original_snapshot_after_defaults_and_archive_change(lab):
    admitted = lab['admission'].admit(lab['request'])
    with lab['runtime'].begin() as connection:
        connection.execute(update(Project).where(Project.id == lab['request'].project_id).values(default_ref='different', archived_at=lab['clock']()))
    replay = lab['admission'].admit(lab['request'])
    assert replay.replayed and replay.deployment == admitted.deployment
    with pytest.raises(IdempotencyConflict):
        lab['admission'].admit(replace(lab['request'], source_ref='different'))


def test_open_request_and_recovery_block_admission(lab):
    view = lab['admission'].admit(lab['request']).deployment
    other = replace(lab['request'], idempotency_key='other')
    with pytest.raises(ActiveDeploymentConflict):
        lab['admission'].admit(other)
    view = advance(lab, view, 'require_recovery')
    with pytest.raises(RecoveryUnresolved):
        lab['admission'].admit(other)
    with pytest.raises(ValidationGateFailed):
        lab['execution'].resolve_recovery(view.id, view.version, 'failed')
    assert lab['admission'].get(view.id, view.project_id).state == 'recovery_required'


@pytest.mark.parametrize('same_key', [False, True])
def test_concurrent_admission_one_winner(lab, same_key):
    barrier = Barrier(2)
    first = lab['request']
    second = first if same_key else replace(first, idempotency_key='other')
    def submit(request):
        barrier.wait(timeout=3)
        try:
            return lab['admission'].admit(request)
        except ActiveDeploymentConflict:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(submit, request) for request in (first, second)]
        results = [future.result(timeout=10) for future in futures]
    if same_key:
        assert results[0].deployment.id == results[1].deployment.id
        assert sum(result.replayed for result in results) == 1
    else:
        assert sum(result is not None for result in results) == 1


def test_stale_updates_have_one_winner(lab):
    view = lab['admission'].admit(lab['request']).deployment
    barrier = Barrier(2)
    def run():
        barrier.wait(timeout=3)
        try:
            return advance(lab, view, 'begin_build')
        except StaleDeploymentVersion:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(run) for _ in range(2)]
        assert sum(f.result(timeout=10) is not None for f in futures) == 1


def test_new_attempt_invalidates_old_result_even_while_new_one_pending(lab):
    view = candidate(lab)
    gate(lab, view, 'pre_switch')
    newer = lab['execution'].request_validation(view.id, view.version, 'candidate.health')
    with pytest.raises(ValidationGateFailed):
        advance(lab, view, 'begin_switch')
    lab['execution'].record_validation(newer, CheckObservation('failed', lab['clock'](), '1', {'healthy': False}))
    with pytest.raises(ValidationGateFailed):
        advance(lab, view, 'begin_switch')


def test_late_out_of_order_and_duplicate_results_never_override(lab):
    view = candidate(lab)
    first = lab['execution'].request_validation(view.id, view.version, 'candidate.health')
    second = lab['execution'].request_validation(view.id, view.version, 'candidate.health')
    observation = CheckObservation('passed', lab['clock'](), '1', details(lab, view, 'candidate.health'))
    with pytest.raises(StaleValidationAttempt):
        lab['execution'].record_validation(first, observation)
    lab['execution'].record_validation(second, replace(observation, status='failed'))
    with pytest.raises(StaleValidationAttempt):
        lab['execution'].record_validation(first, observation)
    with pytest.raises(StaleValidationAttempt):
        lab['execution'].record_validation(second, observation)


def test_late_previous_phase_result_rejected(lab):
    view = candidate(lab)
    gate(lab, view, 'pre_switch')
    pending = lab['execution'].request_validation(view.id, view.version, 'candidate.health')
    lab['execution'].record_validation(pending, CheckObservation('passed', lab['clock'](), '1', details(lab, view, 'candidate.health')))
    newer = advance(lab, view, 'begin_switch')
    with pytest.raises(StaleDeploymentVersion):
        lab['execution'].record_validation(pending, CheckObservation('passed', lab['clock'](), '1', {}))
    with pytest.raises(InvalidTransition):
        advance(lab, newer, 'fail_safely', safe_stop(lab, newer))


@pytest.mark.parametrize('status', ['failed', 'error', 'blocked', 'skipped'])
def test_nonpassing_validation_never_satisfies_gate(lab, status):
    view = candidate(lab)
    gate(lab, view, 'pre_switch')
    check(lab, view, 'candidate.health', status=status)
    with pytest.raises(ValidationGateFailed):
        advance(lab, view, 'begin_switch')


def test_pass_status_with_wrong_identity_is_not_a_pass(lab):
    view = candidate(lab)
    gate(lab, view, 'pre_switch')
    check(lab, view, 'candidate.identity', {'resource_ref': 'foreign'})
    with pytest.raises(ValidationGateFailed):
        advance(lab, view, 'begin_switch')


def test_expired_results_do_not_authorize_switch(lab):
    view = candidate(lab)
    gate(lab, view, 'pre_switch')
    lab['clock'].now += timedelta(seconds=121)
    with pytest.raises(ValidationGateFailed):
        advance(lab, view, 'begin_switch')


def test_candidate_rejection_preserves_current_and_build_failure_has_no_release(lab):
    view = lab['admission'].admit(lab['request']).deployment
    view = advance(lab, view, 'begin_build')
    failed = advance(lab, view, 'fail_safely', safe_stop(lab, view))
    assert failed.release_id is None
    next_request = replace(lab['request'], idempotency_key='next')
    view = candidate(lab, next_request)
    rejected = advance(lab, view, 'reject_candidate', safe_stop(lab, view))
    assert rejected.state == 'rejected'
    with pytest.raises(InvalidTransition):
        advance(lab, rejected, 'require_recovery')


@pytest.mark.parametrize('outcome', ['failed', 'rejected', 'cancelled'])
def test_recovery_safe_stop_requires_all_explicit_checks(lab, outcome):
    view = candidate(lab)
    view = advance(lab, view, 'require_recovery')
    actual = dict(destination=None, release_id=None, slot=None)
    for key in ('recovery.ownership', 'recovery.routing', 'recovery.cleanup'):
        check(lab, view, key, details(lab, view, key, actual=actual))
    with pytest.raises(ValidationGateFailed):
        lab['execution'].resolve_recovery(view.id, view.version, outcome)
    check(lab, view, 'recovery.baseline')
    assert lab['execution'].resolve_recovery(view.id, view.version, outcome).state == outcome


def test_recovery_success_cannot_bypass_switch_authorization(lab):
    view = candidate(lab)
    view = advance(lab, view, 'require_recovery')
    actual = dict(destination=view.resource_ref, release_id=str(view.release_id), slot=view.slot)
    for key in ('recovery.ownership', 'recovery.routing', 'candidate.identity', 'candidate.health', 'routing.candidate'):
        check(lab, view, key, details(lab, view, key, actual=actual))
    with pytest.raises(ValidationGateFailed):
        lab['execution'].resolve_recovery(view.id, view.version, 'succeeded')


def test_recovery_success_rechecks_safety_instead_of_reusing_pre_failure_passes(lab):
    view = candidate(lab)
    gate(lab, view, 'pre_switch')
    view = advance(lab, view, 'begin_switch')
    view = advance(lab, view, 'require_recovery')
    with pytest.raises(ValidationGateFailed):
        lab['execution'].resolve_recovery(view.id, view.version, 'succeeded')
    actual = dict(destination=view.resource_ref, release_id=str(view.release_id), slot=view.slot)
    for key in ('recovery.ownership', 'recovery.routing', 'candidate.identity', 'candidate.health', 'routing.candidate'):
        check(lab, view, key, details(lab, view, key, actual=actual))
    assert lab['execution'].resolve_recovery(view.id, view.version, 'succeeded').state == 'succeeded'


def prepare_handoff(lab):
    healthy = succeed(lab)
    failed = candidate(lab, replace(lab['request'], idempotency_key='second'))
    gate(lab, failed, 'pre_switch')
    failed = advance(lab, failed, 'begin_switch')
    failed = advance(lab, failed, 'require_recovery')
    actual = dict(destination=failed.resource_ref, release_id=str(failed.release_id), slot=failed.slot)
    for key in ('recovery.ownership', 'recovery.routing', 'recovery.rollback_target'):
        check(lab, failed, key, details(lab, failed, key, actual=actual, rollback_target=healthy))
    request = replace(lab['request'], operation='rollback', rollback_of=failed.id,
                      rollback_target=healthy.id, idempotency_key='rollback')
    return healthy, failed, request


def test_handoff_records_actual_route_separately_and_rollback_obeys_gates(lab):
    healthy, failed, request = prepare_handoff(lab)
    rollback = lab['execution'].handoff_to_rollback(failed.id, failed.version, request).deployment
    snapshot = json.loads(rollback.snapshot_json)
    assert rollback.baseline_id == healthy.id
    assert snapshot['routing_before']['destination'] == failed.resource_ref
    assert snapshot['routing_before']['destination'] != healthy.resource_ref
    assert snapshot['recovery_handoff']['last_confirmed_healthy_deployment_id'] == str(healthy.id)
    # Continue the SAME admitted operation, reusing the known healthy container.
    rollback = advance(lab, rollback, 'start_candidate', StartCandidate(healthy.slot, routing=before_route(lab, rollback)))
    rollback = advance(lab, rollback, 'candidate_started', CandidateObservation(lab['clock'](), healthy.resource_ref, healthy.release_id, 'synthetic-target', healthy.slot))
    with pytest.raises(ValidationGateFailed):
        advance(lab, rollback, 'begin_switch')
    gate(lab, rollback, 'pre_switch')
    rollback = advance(lab, rollback, 'begin_switch')
    rollback = advance(lab, rollback, 'switch_confirmed', RoutingObservation(lab['clock'](), 'synthetic-route', healthy.resource_ref, healthy.release_id, known=True, slot=healthy.slot, route_absent=False))
    gate(lab, rollback, 'post_switch')
    assert advance(lab, rollback, 'complete').state == 'succeeded'
    assert lab['admission'].get(healthy.id, healthy.project_id).state == 'succeeded'


def test_handoff_does_not_trust_database_pointer_as_routing_evidence(lab):
    healthy, failed, request = prepare_handoff(lab)
    check(lab, failed, 'recovery.routing', dict(routing_resource_ref='synthetic-route', known=False,
          destination=healthy.resource_ref, release_id=str(healthy.release_id), slot=healthy.slot, route_absent=False))
    with pytest.raises(ValidationGateFailed):
        lab['execution'].handoff_to_rollback(failed.id, failed.version, request)
    assert lab['admission'].get(failed.id, failed.project_id).state == 'recovery_required'


@pytest.mark.parametrize('operation', ['admit', 'transition', 'handoff', 'complete'])
def test_event_failure_rolls_back_entire_operation(lab, operation):
    if operation == 'transition':
        before = lab['admission'].admit(lab['request']).deployment
    elif operation == 'handoff':
        _, before, request = prepare_handoff(lab)
    elif operation == 'complete':
        before = candidate(lab)
        gate(lab, before, 'pre_switch')
        before = advance(lab, before, 'begin_switch')
        before = advance(lab, before, 'switch_confirmed', RoutingObservation(lab['clock'](), 'synthetic-route', before.resource_ref, before.release_id, known=True, slot=before.slot, route_absent=False))
        gate(lab, before, 'post_switch')
    else:
        before = None
    def fail(connection, cursor, statement, parameters, context, executemany):
        if 'INSERT INTO forge.deployment_events' in statement:
            raise SQLAlchemyError('SYNTHETIC-sensitive-detail')
    event.listen(lab['runtime'], 'before_cursor_execute', fail)
    try:
        with pytest.raises(PersistenceUnavailable) as caught:
            if operation == 'admit':
                lab['admission'].admit(lab['request'])
            elif operation == 'transition':
                advance(lab, before, 'begin_build')
            elif operation == 'handoff':
                lab['execution'].handoff_to_rollback(before.id, before.version, request)
            else:
                advance(lab, before, 'complete')
        assert 'sensitive' not in str(caught.value)
    finally:
        event.remove(lab['runtime'], 'before_cursor_execute', fail)
    if before:
        assert lab['admission'].get(before.id, before.project_id) == before
    with lab['runtime'].connect() as connection:
        if operation in ('admit', 'complete'):
            assert connection.scalar(select(Environment.current_deployment_id).where(Environment.id == lab['request'].environment_id)) is None
        if operation == 'admit':
            assert connection.scalar(select(func.count()).select_from(Deployment).where(Deployment.project_id == lab['request'].project_id)) == 0


def test_request_interface_has_no_health_or_execution_commands(lab):
    for name in ('transition', 'record_validation', 'request_validation', 'resolve_recovery', 'handoff_to_rollback'):
        assert not hasattr(lab['admission'], name)


def test_new_validation_request_racing_with_switch_has_only_one_safe_outcome(lab):
    view = candidate(lab)
    gate(lab, view, 'pre_switch')
    barrier = Barrier(2)
    def switch():
        barrier.wait(timeout=3)
        try:
            return advance(lab, view, 'begin_switch')
        except ValidationGateFailed:
            return None
    def retry_check():
        barrier.wait(timeout=3)
        try:
            return lab['execution'].request_validation(view.id, view.version, 'candidate.health')
        except StaleDeploymentVersion:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        switching, retrying = pool.submit(switch), pool.submit(retry_check)
        outcomes = [switching.result(timeout=10), retrying.result(timeout=10)]
    assert sum(result is not None for result in outcomes) == 1


def test_lock_timeout_is_bounded_and_does_not_admit(lab):
    with lab['owner'].begin() as held:
        held.execute(select(Environment).where(Environment.id == lab['request'].environment_id).with_for_update())
        with pytest.raises(PersistenceUnavailable):
            lab['admission'].admit(lab['request'])
    assert lab['admission'].admit(lab['request']).replayed is False


def test_validation_observation_must_follow_dispatch_and_use_approved_checker(lab):
    view = candidate(lab)
    lab['clock'].now += timedelta(seconds=1)
    ticket = lab['execution'].request_validation(view.id, view.version, 'candidate.health')
    observation = CheckObservation('passed', lab['clock']() - timedelta(seconds=1), '1', details(lab, view, 'candidate.health'))
    with pytest.raises(UnsafeInfrastructureState):
        lab['execution'].record_validation(ticket, observation)
    with pytest.raises(UnsafeInfrastructureState):
        lab['execution'].record_validation(ticket, replace(observation, observed_at=lab['clock'](), checker_version='unapproved'))
    lab['execution'].record_validation(ticket, replace(observation, observed_at=lab['clock']()))


def test_normal_rollback_uses_historical_release_and_full_gates(lab):
    original = succeed(lab)
    current = succeed(lab, replace(lab['request'], idempotency_key='newer'))
    request = replace(lab['request'], operation='rollback', rollback_of=current.id,
                      rollback_target=original.id, idempotency_key='manual-rollback')
    rolled_back = succeed(lab, request)
    assert rolled_back.release_id == original.release_id
    assert rolled_back.baseline_id == current.id
    assert lab['admission'].get(current.id, current.project_id).state == 'succeeded'


@pytest.mark.parametrize('missing', ['recovery.ownership', 'recovery.routing', 'recovery.rollback_target'])
def test_handoff_never_bypasses_a_missing_recovery_check(lab, missing):
    _, failed, request = prepare_handoff(lab)
    # A newer unfinished attempt invalidates the previous passing result.
    lab['execution'].request_validation(failed.id, failed.version, missing)
    with pytest.raises(ValidationGateFailed):
        lab['execution'].handoff_to_rollback(failed.id, failed.version, request)
    assert lab['admission'].get(failed.id, failed.project_id).state == 'recovery_required'


def test_start_candidate_never_uses_unobserved_routing_or_active_slot(lab):
    view = lab['admission'].admit(lab['request']).deployment
    view = advance(lab, view, 'begin_build')
    artifact = Artifact('https://example.invalid/application.git', 'a' * 40,
                        docker_image_id='sha256:' + 'b' * 64, origin_target_ref='synthetic-target')
    with pytest.raises(UnsafeInfrastructureState):
        advance(lab, view, 'start_candidate', StartCandidate('blue', artifact, slot_available=True))
    with pytest.raises(UnsafeInfrastructureState):
        advance(lab, view, 'start_candidate', StartCandidate('blue', artifact,
            RoutingObservation(lab['clock'](), 'synthetic-route', 'unexpected', uuid4(), known=True, slot='blue', route_absent=False), True))
    assert lab['admission'].get(view.id, view.project_id).state == 'building'


@pytest.mark.parametrize('config', [{}, {'routing_resource_ref': {}}, {'routing_resource_ref': 'route', 'platform': 'mutable'}])
def test_invalid_target_configuration_is_rejected_before_reserving_environment(lab, config):
    with lab['runtime'].begin() as connection:
        connection.execute(update(Environment).where(Environment.id == lab['request'].environment_id).values(target_config=config))
    with pytest.raises(InvalidDeploymentRequest):
        lab['admission'].admit(lab['request'])
    with lab['runtime'].connect() as connection:
        assert connection.scalar(select(func.count()).select_from(Deployment).where(Deployment.environment_id == lab['request'].environment_id)) == 0


@pytest.mark.parametrize('bad_data', [
    {}, {'routing_resource_ref': 'synthetic-route', 'known': True},
    {'routing_resource_ref': 'synthetic-route', 'known': True, 'destination': None,
     'release_id': None, 'slot': None},
    {'routing_resource_ref': 'synthetic-route', 'known': True, 'destination': 'foreign',
     'release_id': None, 'slot': None, 'route_absent': True},
    {'routing_resource_ref': 'synthetic-route', 'known': False, 'destination': None,
     'release_id': None, 'slot': None, 'route_absent': True},
])
def test_routing_regression_incomplete_or_contradictory_pass_cannot_switch(lab, bad_data):
    view = candidate(lab)
    gate(lab, view, 'pre_switch')
    check(lab, view, 'routing.precondition', bad_data)
    with pytest.raises(ValidationGateFailed):
        advance(lab, view, 'begin_switch')
    assert lab['admission'].get(view.id, view.project_id).state == 'validating'


def reused_rollback(lab):
    healthy, failed, request = prepare_handoff(lab)
    rollback = lab['execution'].handoff_to_rollback(failed.id, failed.version, request).deployment
    rollback = advance(lab, rollback, 'start_candidate', StartCandidate(healthy.slot, routing=before_route(lab, rollback)))
    rollback = advance(lab, rollback, 'candidate_started', CandidateObservation(
        lab['clock'](), healthy.resource_ref, healthy.release_id, 'synthetic-target', healthy.slot))
    return healthy, rollback


def restored_baseline(lab, healthy):
    return RoutingObservation(lab['clock'](), 'synthetic-route', healthy.resource_ref,
                              healthy.release_id, known=True, slot=healthy.slot, route_absent=False)


def test_reused_baseline_safe_stop_preserves_container_and_current_pointer(lab):
    healthy, rollback = reused_rollback(lab)
    stop = replace(safe_stop(lab, rollback, never_routed=False), routing=restored_baseline(lab, healthy))
    with pytest.raises(UnsafeInfrastructureState):
        advance(lab, rollback, 'fail_safely', replace(stop, candidate_removed=True, candidate_preserved=False))
    failed = advance(lab, rollback, 'fail_safely', stop)
    assert failed.state == 'failed'
    with lab['runtime'].connect() as connection:
        assert connection.scalar(select(Environment.current_deployment_id).where(Environment.id == healthy.environment_id)) == healthy.id
        event_data = connection.scalar(select(DeploymentEvent.data).where(
            DeploymentEvent.deployment_id == rollback.id, DeploymentEvent.state_version == failed.version))
        assert event_data['evidence']['candidate_removed'] is False
        assert event_data['evidence']['candidate_preserved'] is True


def test_reused_baseline_recovery_requires_preservation_not_removal(lab):
    healthy, rollback = reused_rollback(lab)
    rollback = advance(lab, rollback, 'require_recovery')
    actual = dict(destination=healthy.resource_ref, release_id=str(healthy.release_id), slot=healthy.slot)
    for key in ('recovery.ownership', 'recovery.routing', 'recovery.baseline'):
        check(lab, rollback, key, details(lab, rollback, key, actual=actual))
    cleanup = details(lab, rollback, 'recovery.cleanup') | {'candidate_never_routed': False}
    check(lab, rollback, 'recovery.cleanup', cleanup | {'candidate_removed': True, 'candidate_preserved': False})
    with pytest.raises(ValidationGateFailed):
        lab['execution'].resolve_recovery(rollback.id, rollback.version, 'failed')
    check(lab, rollback, 'recovery.cleanup', cleanup)
    assert lab['execution'].resolve_recovery(rollback.id, rollback.version, 'failed').state == 'failed'
    assert lab['admission'].get(healthy.id, healthy.project_id).state == 'succeeded'


def counts_for_project(connection, project_id):
    ids = select(Deployment.id).where(Deployment.project_id == project_id)
    filters = {
        Project: Project.id == project_id, Environment: Environment.project_id == project_id,
        Release: Release.project_id == project_id, Deployment: Deployment.project_id == project_id,
        DeploymentEvent: DeploymentEvent.deployment_id.in_(ids), ValidationResult: ValidationResult.deployment_id.in_(ids),
    }
    return {model.__tablename__: connection.scalar(select(func.count()).select_from(model).where(condition))
            for model, condition in filters.items()}


@pytest.mark.parametrize('failure_point', ['successor_insert', 'successor_initial_event'])
def test_handoff_late_failure_rolls_back_parent_successor_key_events_and_reservation(lab, failure_point):
    healthy, parent, request = prepare_handoff(lab)
    with lab['runtime'].connect() as connection:
        before_counts = counts_for_project(connection, parent.project_id)
    observed = []

    def inject(connection, cursor, statement, parameters, context, executemany):
        if 'INSERT INTO forge.deployments' in statement:
            assert connection.scalar(select(Deployment.state).where(Deployment.id == parent.id)) == 'failed'
            assert connection.scalar(select(DeploymentEvent.id).where(
                DeploymentEvent.deployment_id == parent.id, DeploymentEvent.state_version == parent.version + 1)) is not None
            observed.append('successor_insert')
            if failure_point == 'successor_insert':
                raise SQLAlchemyError('SYNTHETIC successor insertion failure')
        elif 'INSERT INTO forge.deployment_events' in statement and failure_point == 'successor_initial_event':
            successor = connection.scalar(select(Deployment.id).where(
                Deployment.environment_id == parent.environment_id, Deployment.idempotency_key == request.idempotency_key))
            if successor:
                assert connection.scalar(select(Deployment.state).where(Deployment.id == parent.id)) == 'failed'
                assert connection.scalar(select(Deployment.state).where(Deployment.id == successor)) == 'queued'
                observed.append('successor_initial_event')
                raise SQLAlchemyError('SYNTHETIC successor event failure')

    event.listen(lab['runtime'], 'before_cursor_execute', inject)
    try:
        with pytest.raises(PersistenceUnavailable):
            lab['execution'].handoff_to_rollback(parent.id, parent.version, request)
    finally:
        event.remove(lab['runtime'], 'before_cursor_execute', inject)
    assert observed == (['successor_insert'] if failure_point == 'successor_insert' else
                        ['successor_insert', 'successor_initial_event'])
    assert lab['admission'].get(parent.id, parent.project_id) == parent
    with lab['runtime'].connect() as connection:
        assert counts_for_project(connection, parent.project_id) == before_counts
        assert connection.scalar(select(Environment.current_deployment_id).where(Environment.id == parent.environment_id)) == healthy.id
        assert connection.scalar(select(Deployment.id).where(
            Deployment.environment_id == parent.environment_id, Deployment.idempotency_key == request.idempotency_key)) is None
    with pytest.raises(RecoveryUnresolved):
        lab['admission'].admit(replace(lab['request'], idempotency_key='unrelated'))
    # No ghost key/open row: retry from the unchanged parent version succeeds.
    successor = lab['execution'].handoff_to_rollback(parent.id, parent.version, request).deployment
    assert successor.state == 'queued'
    assert lab['admission'].get(parent.id, parent.project_id).state == 'failed'
