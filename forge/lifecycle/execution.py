"""INTERNAL interface for trusted execution components, never public requests.

No infrastructure is contacted here. Python object separation is not an auth or
process-isolation boundary: future public adapters must never receive this object
or deserialize client JSON into these observation/transition types.
"""
from dataclasses import dataclass, field
from datetime import datetime
import re
from uuid import UUID, uuid4

from sqlalchemy import select, update

from forge.lifecycle.errors import (
    IdempotencyConflict, InvalidDeploymentRequest, InvalidTransition,
    RollbackNotEligible, StaleValidationAttempt, UnsafeInfrastructureState,
    ValidationGateFailed,
)
from forge.lifecycle.fingerprint import canonical_request, json_copy, text_value
from forge.lifecycle.policy import TERMINAL, allowed_transition, fresh, required_recovery, routing_evidence
from forge.lifecycle.service import _Store
from forge.lifecycle.types import AdmissionResult
from forge.models import Deployment, DeploymentEvent, Environment, Release, ValidationResult


@dataclass(frozen=True)
class Artifact:
    source_repository: str
    source_commit: str
    platform: str = 'linux/amd64'
    docker_image_id: str | None = None
    origin_target_ref: str | None = None
    image_repository: str | None = None
    registry_digest: str | None = None


@dataclass(frozen=True)
class StartCandidate:
    slot: str
    artifact: Artifact | None = None
    routing: 'RoutingObservation | None' = None
    slot_available: bool = False


@dataclass(frozen=True)
class CandidateObservation:
    observed_at: datetime
    resource_ref: str
    release_id: UUID
    target_ref: str
    slot: str


@dataclass(frozen=True)
class RoutingObservation:
    observed_at: datetime
    routing_resource_ref: str
    destination: str | None
    release_id: UUID | None
    known: bool = field(kw_only=True)
    slot: str | None = field(kw_only=True)
    route_absent: bool = field(kw_only=True)


@dataclass(frozen=True)
class SafeStopObservation:
    routing: RoutingObservation
    target_ref: str
    candidate_resource_ref: str | None
    candidate_removed: bool
    mutations_resolved: bool
    candidate_never_routed: bool
    route_healthy: bool
    exclusive_control: bool
    previous_executor_fenced: bool
    candidate_kind: str = field(kw_only=True)
    candidate_preserved: bool = field(kw_only=True)


@dataclass(frozen=True)
class TransitionCommand:
    deployment_id: UUID
    expected_version: int
    action: str
    payload: object = field(default=None, repr=False)


@dataclass(frozen=True)
class CheckTicket:
    id: UUID
    deployment_id: UUID
    version: int
    phase: str
    check_key: str
    attempt: int


@dataclass(frozen=True)
class CheckObservation:
    status: str
    observed_at: datetime
    checker_version: str
    details: dict = field(default_factory=dict, repr=False)


ACTIONS = {
    'begin_build': 'building', 'start_candidate': 'starting',
    'candidate_started': 'validating', 'begin_switch': 'switching',
    'switch_confirmed': 'verifying', 'complete': 'succeeded',
    'reject_candidate': 'rejected', 'fail_safely': 'failed',
    'cancel_safely': 'cancelled', 'require_recovery': 'recovery_required',
}


class TrustedExecutionService(_Store):
    def _phase(self, row):
        phase = {'validating': 'pre_switch', 'verifying': 'post_switch', 'recovery_required': 'recovery'}.get(row.state)
        if phase is None:
            raise InvalidTransition()
        return phase

    def _context(self, row, phase):
        return dict(version=row.state_version, phase=phase,
                    release_id=str(row.release_id) if row.release_id else None,
                    resource_ref=row.runtime_resource_ref, slot=row.slot,
                    target=row.spec_snapshot['target'],
                    policy_version=row.spec_snapshot['validation_policy']['version'])

    def _requests(self, row, check_key, phase):
        return select(DeploymentEvent).where(
            DeploymentEvent.deployment_id == row.id,
            DeploymentEvent.event_type == 'validation_requested',
            DeploymentEvent.data['check_key'].astext == check_key,
            DeploymentEvent.data['phase'].astext == phase,
        ).order_by(DeploymentEvent.data['attempt'].as_integer().desc()).limit(1)

    def request_validation(self, deployment_id, expected_version, check_key):
        def issue(session):
            row, _ = self._deployment(session, deployment_id, expected_version)
            phase = self._phase(row)
            policy = row.spec_snapshot['validation_policy']
            allowed = policy[phase] if phase != 'recovery' else (
                policy['recovery_common'] + policy['recovery_safe_stop'] +
                policy['recovery_success'] + policy['recovery_handoff'])
            if check_key not in allowed:
                raise InvalidDeploymentRequest()
            latest = session.scalar(self._requests(row, check_key, phase))
            attempt = latest.data['attempt'] + 1 if latest else 1
            identifier = uuid4()
            session.add(DeploymentEvent(
                id=identifier, deployment_id=row.id, event_type='validation_requested',
                source='forge.lifecycle', occurred_at=self._now(), data={
                    'check_key': check_key, 'phase': phase, 'attempt': attempt,
                    'context': self._context(row, phase),
                },
            ))
            return CheckTicket(identifier, row.id, row.state_version, phase, check_key, attempt)
        return self._run(issue)

    def record_validation(self, ticket, observation):
        if not isinstance(ticket, CheckTicket) or not isinstance(observation, CheckObservation):
            raise InvalidDeploymentRequest()
        details = json_copy(observation.details, 48000)
        if not isinstance(details, dict) or observation.status not in ('passed', 'failed', 'error', 'blocked', 'skipped'):
            raise InvalidDeploymentRequest()

        def record(session):
            row, _ = self._deployment(session, ticket.deployment_id, ticket.version)
            phase = self._phase(row)
            latest = session.scalar(self._requests(row, ticket.check_key, phase))
            if (latest is None or latest.id != ticket.id or ticket.phase != phase or
                    latest.data['attempt'] != ticket.attempt or
                    latest.data['context'] != self._context(row, phase)):
                raise StaleValidationAttempt()
            if session.scalar(select(ValidationResult.id).where(
                ValidationResult.deployment_id == row.id,
                ValidationResult.check_key == ticket.check_key,
                ValidationResult.phase == phase, ValidationResult.attempt == ticket.attempt,
            )):
                raise StaleValidationAttempt()
            policy = row.spec_snapshot['validation_policy']
            fresh(observation.observed_at, self._now(), policy)
            if observation.observed_at < latest.occurred_at or observation.checker_version != policy['checker_version']:
                raise UnsafeInfrastructureState()
            result = ValidationResult(
                id=uuid4(), deployment_id=row.id, check_key=ticket.check_key,
                phase=phase, attempt=ticket.attempt, status=observation.status,
                checker_version=observation.checker_version,
                started_at=latest.occurred_at, finished_at=observation.observed_at,
                evidence={'observation': details, 'context': latest.data['context'], 'ticket_id': str(ticket.id)},
            )
            session.add(result)
            session.flush()
            self._event(session, row, 'validation_recorded', {
                'result_id': str(result.id), 'ticket_id': str(ticket.id),
                'check_key': ticket.check_key, 'attempt': ticket.attempt,
            })
            return result.id
        return self._run(record)

    def _route_ref(self, row):
        route = row.spec_snapshot['target']['config'].get('routing_resource_ref')
        if not route:
            raise UnsafeInfrastructureState()
        return route

    def _baseline(self, session, row):
        baseline = session.get(Deployment, row.baseline_deployment_id) if row.baseline_deployment_id else None
        if baseline and (baseline.state != 'succeeded' or baseline.spec_snapshot['target'] != row.spec_snapshot['target']):
            raise UnsafeInfrastructureState()
        return baseline

    def _route_identity(self, resource, release):
        return {'destination': resource, 'release_id': str(release) if release else None}

    def _baseline_route(self, session, row):
        baseline = self._baseline(session, row)
        return self._route_identity(baseline.runtime_resource_ref, baseline.release_id) if baseline else self._route_identity(None, None)

    def _readback(self, row, observation):
        if not isinstance(observation, RoutingObservation):
            raise UnsafeInfrastructureState()
        fresh(observation.observed_at, self._now(), row.spec_snapshot['validation_policy'])
        if observation.release_id is not None and not isinstance(observation.release_id, UUID):
            raise UnsafeInfrastructureState()
        return routing_evidence({
            'routing_resource_ref': observation.routing_resource_ref,
            'known': observation.known, 'destination': observation.destination,
            'release_id': str(observation.release_id) if observation.release_id else None,
            'slot': observation.slot, 'route_absent': observation.route_absent,
        }, self._route_ref(row))

    def _candidate_kind(self, session, row):
        if row.runtime_resource_ref is None:
            return 'not_created'
        baseline = self._baseline(session, row)
        if baseline and row.runtime_resource_ref == baseline.runtime_resource_ref:
            if (row.operation != 'rollback' or row.rollback_target_deployment_id != baseline.id or
                    row.release_id != baseline.release_id or row.slot != baseline.slot):
                raise UnsafeInfrastructureState()
            return 'reused_baseline'
        if self._registered_resource(session, row, row.runtime_resource_ref):
            raise UnsafeInfrastructureState()
        return 'created'

    def _registered_resource(self, session, row, resource_ref):
        target = row.spec_snapshot['target']
        return session.scalar(select(Deployment.id).where(
            Deployment.id != row.id, Deployment.runtime_resource_ref == resource_ref,
            Deployment.spec_snapshot['target']['ref'].astext == target['ref'],
            Deployment.spec_snapshot['target']['provider'].astext == target['provider'],
        ).limit(1)) is not None

    def _cleanup_matches(self, session, row, data, routing=None):
        required = {'candidate_resource_ref', 'candidate_kind', 'candidate_removed',
                    'candidate_preserved', 'mutations_resolved'}
        if not isinstance(data, dict) or not required <= data.keys():
            return False
        kind = self._candidate_kind(session, row)
        if (data['candidate_resource_ref'] != row.runtime_resource_ref or
                data['candidate_kind'] != kind or data['mutations_resolved'] is not True):
            return False
        # Protect a shared baseline even when it is temporarily not receiving
        # traffic. Removal/preservation are mutually exclusive observations.
        if (data['candidate_removed'] is not (kind == 'created') or
                data['candidate_preserved'] is not (kind == 'reused_baseline')):
            return False
        if (routing is not None and data['candidate_removed'] is True and
                row.runtime_resource_ref == routing['destination']):
            return False
        return True

    def _matches(self, session, row, key, data):
        """Interpret passed evidence semantically, not merely status='passed'."""
        route = self._route_ref(row)
        candidate = self._route_identity(row.runtime_resource_ref, row.release_id)
        if key == 'candidate.identity':
            expected = dict(resource_ref=row.runtime_resource_ref, release_id=str(row.release_id),
                            target_ref=row.spec_snapshot['target']['ref'], slot=row.slot)
            return bool(row.runtime_resource_ref) and all(data.get(k) == v for k, v in expected.items())
        if key == 'candidate.health':
            return bool(row.runtime_resource_ref) and data.get('resource_ref') == row.runtime_resource_ref and data.get('healthy') is True
        if key in ('routing.ownership', 'recovery.ownership'):
            return (data.get('routing_resource_ref') == route and data.get('exclusive_control') is True
                    and data.get('previous_executor_fenced') is True)
        if key in ('routing.precondition', 'routing.candidate', 'recovery.routing', 'recovery.baseline'):
            try:
                routing_evidence(data, route)
            except UnsafeInfrastructureState:
                return False
            observed = {k: data[k] for k in ('destination', 'release_id')}
            if key == 'routing.precondition':
                return observed == row.spec_snapshot['routing_before'] and data['slot'] == row.spec_snapshot['routing_before_slot']
            if key == 'routing.candidate':
                return bool(row.runtime_resource_ref) and observed == candidate and data['slot'] == row.slot
            if key == 'recovery.baseline':
                baseline = self._baseline_route(session, row)
                return (observed == baseline and data['slot'] == (self._baseline(session, row).slot if baseline['destination'] else None)
                        and (data.get('healthy') is True if baseline['destination'] else data.get('route_absent') is True))
            # A known but foreign route is not sufficient for safe handoff.
            baseline = self._baseline(session, row)
            possibilities = [(candidate, row.slot if row.runtime_resource_ref else None),
                             (self._baseline_route(session, row), baseline.slot if baseline else None),
                             (self._route_identity(None, None), None)]
            return any(observed == identity and data['slot'] == slot for identity, slot in possibilities)
        if key == 'recovery.cleanup':
            return self._cleanup_matches(session, row, data)
        if key == 'recovery.rollback_target':
            return data.get('artifact_available') is True and bool(data.get('target_deployment_id'))
        return False

    def _gate(self, session, row, phase, keys):
        results = {}
        for key in keys:
            request = session.scalar(self._requests(row, key, phase))
            if request is None or request.data['context'] != self._context(row, phase):
                raise ValidationGateFailed()
            result = session.scalar(select(ValidationResult).where(
                ValidationResult.deployment_id == row.id, ValidationResult.check_key == key,
                ValidationResult.phase == phase, ValidationResult.attempt == request.data['attempt'],
            ))
            if (result is None or result.status != 'passed' or
                    result.evidence.get('ticket_id') != str(request.id) or
                    result.evidence.get('context') != self._context(row, phase) or
                    result.checker_version != row.spec_snapshot['validation_policy']['checker_version']):
                raise ValidationGateFailed()
            try:
                fresh(result.finished_at, self._now(), row.spec_snapshot['validation_policy'])
                if not self._matches(session, row, key, result.evidence['observation']):
                    raise UnsafeInfrastructureState()
            except (UnsafeInfrastructureState, KeyError, TypeError):
                raise ValidationGateFailed() from None
            results[key] = result
        return results

    def _artifact(self, session, row, artifact):
        if (not isinstance(artifact, Artifact) or artifact.source_repository != row.spec_snapshot['source']['repository'] or
                not isinstance(artifact.source_commit, str) or
                not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', artifact.source_commit)):
            raise InvalidDeploymentRequest()
        if not artifact.docker_image_id and not artifact.registry_digest:
            raise InvalidDeploymentRequest()
        for value in (artifact.docker_image_id, artifact.registry_digest):
            if value is not None and (not isinstance(value, str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', value)):
                raise InvalidDeploymentRequest()
        if ((artifact.docker_image_id is None) != (artifact.origin_target_ref is None) or
                (artifact.registry_digest is None) != (artifact.image_repository is None)):
            raise InvalidDeploymentRequest()
        if artifact.image_repository:
            # Repository only, no tag, digest, credentials, query or scheme.
            if not re.fullmatch(r'[a-z0-9.-]+(?::[0-9]+)?/[a-z0-9._/-]+', artifact.image_repository):
                raise InvalidDeploymentRequest()
        release = Release(id=uuid4(), project_id=row.project_id,
                          **json_copy(artifact.__dict__))
        session.add(release)
        session.flush()
        return self._release(session, release.id, row.project_id, row.spec_snapshot['target'])

    def _safe_stop(self, session, row, observation, target):
        if not isinstance(observation, SafeStopObservation) or not isinstance(observation.routing, RoutingObservation):
            raise UnsafeInfrastructureState()
        routing = self._readback(row, observation.routing)
        cleanup = {
            'candidate_resource_ref': observation.candidate_resource_ref,
            'candidate_kind': observation.candidate_kind,
            'candidate_removed': observation.candidate_removed,
            'candidate_preserved': observation.candidate_preserved,
            'mutations_resolved': observation.mutations_resolved,
            'candidate_never_routed': observation.candidate_never_routed,
        }
        if ({k: routing[k] for k in ('destination', 'release_id')} != self._baseline_route(session, row) or
                routing['slot'] != (self._baseline(session, row).slot if row.baseline_deployment_id else None) or
                observation.target_ref != row.spec_snapshot['target']['ref'] or
                not self._cleanup_matches(session, row, cleanup, routing) or
                observation.exclusive_control is not True or observation.previous_executor_fenced is not True or
                (row.baseline_deployment_id and observation.route_healthy is not True) or
                (not row.baseline_deployment_id and observation.route_healthy is True) or
                (target in ('rejected', 'cancelled') and observation.candidate_never_routed is not True)):
            raise UnsafeInfrastructureState()
        return dict(cleanup, observed_routing=routing)

    def _switch_intent(self, session, row):
        events = session.scalars(select(DeploymentEvent).where(
            DeploymentEvent.deployment_id == row.id, DeploymentEvent.event_type == 'state_changed',
            DeploymentEvent.data['to'].astext == 'switching',
        )).all()
        return any(event.data.get('evidence', {}).get('candidate') == self._route_identity(row.runtime_resource_ref, row.release_id)
                   and event.data.get('evidence', {}).get('gate_ids') for event in events)

    def _complete(self, session, row, environment):
        if environment.current_deployment_id != row.baseline_deployment_id:
            raise UnsafeInfrastructureState()
        session.execute(update(Environment).where(Environment.id == environment.id).values(current_deployment_id=row.id))

    def transition(self, command):
        if not isinstance(command, TransitionCommand) or command.action not in ACTIONS:
            raise InvalidDeploymentRequest()

        def transition(session):
            row, environment = self._deployment(session, command.deployment_id, command.expected_version)
            target = ACTIONS[command.action]
            allowed_transition(row.state, target)
            values, evidence = {}, {}
            if target == 'building':
                if row.operation != 'deploy' or row.release_id is not None:
                    raise InvalidTransition()
                values['started_at'] = self._now()
            elif target == 'starting':
                start = command.payload
                if not isinstance(start, StartCandidate) or start.slot not in ('blue', 'green'):
                    raise InvalidDeploymentRequest()
                baseline = self._baseline(session, row)
                routing = start.routing
                self._readback(row, routing)
                if (routing.known is not True or routing.routing_resource_ref != self._route_ref(row) or
                        self._route_identity(routing.destination, routing.release_id) != row.spec_snapshot['routing_before'] or
                        routing.slot != row.spec_snapshot['routing_before_slot'] or start.slot == routing.slot):
                    raise UnsafeInfrastructureState()
                reuse = (row.operation == 'rollback' and baseline is not None and
                         row.rollback_target_deployment_id == baseline.id and start.slot == baseline.slot)
                if (baseline and start.slot == baseline.slot and not reuse) or (not reuse and start.slot_available is not True):
                    raise UnsafeInfrastructureState()
                evidence['observed_routing'] = self._route_identity(routing.destination, routing.release_id)
                if row.state == 'building':
                    if row.release_id is not None:
                        raise InvalidTransition()
                    release = self._artifact(session, row, start.artifact)
                else:
                    if start.artifact is not None or row.release_id is None:
                        raise InvalidTransition()
                    release = self._release(session, row.release_id, row.project_id, row.spec_snapshot['target'])
                values.update(release_id=release.id, source_commit=release.source_commit, slot=start.slot,
                              started_at=row.started_at or self._now())
            elif target == 'validating':
                observed = command.payload
                if not isinstance(observed, CandidateObservation):
                    raise UnsafeInfrastructureState()
                fresh(observed.observed_at, self._now(), row.spec_snapshot['validation_policy'])
                text_value(observed.resource_ref)
                if (observed.release_id != row.release_id or observed.slot != row.slot or
                        observed.target_ref != row.spec_snapshot['target']['ref'] or row.runtime_resource_ref is not None):
                    raise UnsafeInfrastructureState()
                baseline = self._baseline(session, row)
                if observed.resource_ref == row.spec_snapshot['routing_before']['destination']:
                    raise UnsafeInfrastructureState()
                if (baseline and observed.resource_ref == baseline.runtime_resource_ref and
                        (row.operation != 'rollback' or row.rollback_target_deployment_id != baseline.id or
                         row.release_id != baseline.release_id or row.slot != baseline.slot)):
                    raise UnsafeInfrastructureState()
                if (baseline and row.slot == baseline.slot and
                        (row.operation != 'rollback' or row.rollback_target_deployment_id != baseline.id or
                         observed.resource_ref != baseline.runtime_resource_ref)):
                    raise UnsafeInfrastructureState()
                if ((baseline is None or observed.resource_ref != baseline.runtime_resource_ref) and
                        self._registered_resource(session, row, observed.resource_ref)):
                    raise UnsafeInfrastructureState()
                values['runtime_resource_ref'] = observed.resource_ref
            elif target == 'switching':
                results = self._gate(session, row, 'pre_switch', row.spec_snapshot['validation_policy']['pre_switch'])
                evidence = {'gate_ids': [str(r.id) for r in results.values()],
                            'candidate': self._route_identity(row.runtime_resource_ref, row.release_id)}
            elif target == 'verifying':
                observed = command.payload
                self._readback(row, observed)
                if (not self._switch_intent(session, row) or observed.known is not True or
                        observed.routing_resource_ref != self._route_ref(row) or observed.slot != row.slot or
                        self._route_identity(observed.destination, observed.release_id) != self._route_identity(row.runtime_resource_ref, row.release_id)):
                    raise UnsafeInfrastructureState()
                evidence = {'observed_routing': self._route_identity(observed.destination, observed.release_id)}
            elif target == 'succeeded':
                results = self._gate(session, row, 'post_switch', row.spec_snapshot['validation_policy']['post_switch'])
                self._complete(session, row, environment)
                values['finished_at'] = self._now()
                evidence = {'gate_ids': [str(r.id) for r in results.values()]}
            elif target in ('rejected', 'failed', 'cancelled'):
                evidence = self._safe_stop(session, row, command.payload, target)
                values.update(finished_at=self._now(), failure_code=command.action)
            # Recovery intentionally leaves finished_at null and keeps admission blocked.
            return self._change(session, row, target, values, evidence)
        return self._run(transition)

    def resolve_recovery(self, deployment_id, expected_version, outcome):
        def resolve(session):
            row, environment = self._deployment(session, deployment_id, expected_version)
            if row.state != 'recovery_required' or outcome not in TERMINAL:
                raise InvalidTransition()
            policy = row.spec_snapshot['validation_policy']
            results = self._gate(session, row, 'recovery', required_recovery(policy, outcome))
            observed = results['recovery.routing'].evidence['observation']
            if outcome == 'succeeded':
                if not self._switch_intent(session, row):
                    raise ValidationGateFailed()
                if {k: observed.get(k) for k in ('destination', 'release_id')} != self._route_identity(row.runtime_resource_ref, row.release_id):
                    raise ValidationGateFailed()
                self._complete(session, row, environment)
            else:
                baseline = self._baseline_route(session, row)
                if {k: observed.get(k) for k in ('destination', 'release_id')} != baseline:
                    raise ValidationGateFailed()
                cleanup = results['recovery.cleanup'].evidence['observation']
                if not self._cleanup_matches(session, row, cleanup, observed):
                    raise ValidationGateFailed()
                if outcome in ('rejected', 'cancelled') and (cleanup.get('candidate_never_routed') is not True or self._switch_intent(session, row)):
                    raise ValidationGateFailed()
                if outcome == 'rejected' and (row.release_id is None or row.slot is None or row.started_at is None):
                    raise InvalidTransition()
            return self._change(session, row, outcome, {'finished_at': self._now()}, {
                'gate_ids': [str(r.id) for r in results.values()],
                'observed_routing': {k: observed.get(k) for k in ('destination', 'release_id')},
            })
        return self._run(resolve)

    def handoff_to_rollback(self, deployment_id, expected_version, request):
        payload = canonical_request(request)
        if request.operation != 'rollback' or request.rollback_of != deployment_id:
            raise RollbackNotEligible()

        def handoff(session):
            row, environment = self._deployment(session, deployment_id, expected_version)
            if row.state != 'recovery_required' or (request.project_id, request.environment_id) != (row.project_id, row.environment_id):
                raise InvalidTransition()
            project, _ = self._scope(session, row.project_id, row.environment_id)
            if request.idempotency_key is not None and session.scalar(select(Deployment.id).where(
                Deployment.environment_id == environment.id, Deployment.idempotency_key == request.idempotency_key,
            )):
                raise IdempotencyConflict()
            previous = self._rollback_target(session, request, environment, row.spec_snapshot['target'])
            results = self._gate(session, row, 'recovery', required_recovery(row.spec_snapshot['validation_policy'], 'handoff'))
            target = results['recovery.rollback_target'].evidence['observation']
            if (target.get('target_deployment_id') != str(previous.id) or
                    target.get('release_id') != str(previous.release_id)):
                raise ValidationGateFailed()
            actual = results['recovery.routing'].evidence['observation']
            context = {
                'source_deployment_id': str(row.id),
                'last_confirmed_healthy_deployment_id': str(environment.current_deployment_id) if environment.current_deployment_id else None,
                'observed_routing': {k: actual[k] for k in ('destination', 'release_id')},
                'observed_slot': actual.get('slot'),
                'gate_ids': [str(r.id) for r in results.values()],
            }
            self._change(session, row, 'failed', {'finished_at': self._now(), 'failure_code': 'rollback_handoff'}, context)
            return self._insert_admission(session, request, payload, project, environment,
                                          recovery_context=context, inherited_snapshot=row.spec_snapshot)
        return self._run(handoff)
