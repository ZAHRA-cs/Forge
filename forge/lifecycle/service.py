"""SQLAlchemy admission and shared transactions. No web or execution adapters."""
from datetime import datetime, timezone
import re
from uuid import uuid4

from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from forge.lifecycle.errors import (
    ActiveDeploymentConflict, CommitOutcomeUnknown, DeploymentNotFound,
    IdempotencyConflict, InvalidDeploymentRequest, PersistenceUnavailable,
    RecoveryUnresolved, RollbackNotEligible, ScopeArchived, StaleDeploymentVersion,
)
from forge.lifecycle.fingerprint import canonical_request, encode, fingerprint, json_copy, safe_url, text_value
from forge.lifecycle.policy import ValidationPolicy
from forge.lifecycle.types import AdmissionResult, DeploymentRequest, DeploymentView
from forge.models import Deployment, DeploymentEvent, Environment, Project, Release


def utc_now():
    return datetime.now(timezone.utc)


class _Store:
    """Internal transaction implementation shared with the execution facade."""

    def __init__(self, session_factory, policy=None, clock=utc_now):
        self._sessions = session_factory
        self._policy = policy or ValidationPolicy()
        if (self._policy.version != 1 or self._policy.max_age_seconds <= 0 or
                self._policy.future_skew_seconds < 0):
            raise InvalidDeploymentRequest()
        self._clock = clock

    def _now(self):
        now = self._clock()
        if not isinstance(now, datetime) or now.utcoffset() is None:
            raise InvalidDeploymentRequest()
        return now.astimezone(timezone.utc)

    @staticmethod
    def _rollback(session):
        try:
            session.rollback()
        except SQLAlchemyError:
            # Preserve the original failure/unknown commit outcome even if a
            # broken connection also prevents rollback. Session context closes.
            pass

    def _run(self, work):
        committing = False
        with self._sessions() as session:
            try:
                session.begin()
                session.execute(text("SET LOCAL lock_timeout = '1s'"))
                session.execute(text("SET LOCAL statement_timeout = '3s'"))
                answer = work(session)
                session.flush()
                committing = True
                session.commit()
                return answer
            except DBAPIError as error:
                self._rollback(session)
                state = getattr(error.orig, 'sqlstate', None)
                constraint = getattr(getattr(error.orig, 'diag', None), 'constraint_name', None)
                if committing and (state is None or error.connection_invalidated or state.startswith('08')):
                    raise CommitOutcomeUnknown() from None
                if constraint == 'uq_deployments_environment_idempotency':
                    raise IdempotencyConflict() from None
                if constraint == 'uq_deployments_one_open_per_environment':
                    raise ActiveDeploymentConflict() from None
                if state in ('23514', '23503', '23502', '22001', '22P02'):
                    raise InvalidDeploymentRequest() from None
                raise PersistenceUnavailable() from None
            except SQLAlchemyError:
                self._rollback(session)
                if committing:
                    raise CommitOutcomeUnknown() from None
                raise PersistenceUnavailable() from None
            except Exception:
                self._rollback(session)
                if committing:
                    raise CommitOutcomeUnknown() from None
                raise

    def _scope(self, session, project_id, environment_id):
        project = session.scalar(select(Project).where(Project.id == project_id).with_for_update(read=True))
        environment = session.scalar(select(Environment).where(
            Environment.id == environment_id, Environment.project_id == project_id,
        ).with_for_update())
        if project is None or environment is None:
            raise DeploymentNotFound()
        return project, environment

    def _deployment(self, session, identifier, expected_version):
        if type(expected_version) is not int or expected_version < 0:
            raise InvalidDeploymentRequest()
        row = session.get(Deployment, identifier)
        if row is None:
            raise DeploymentNotFound()
        _, environment = self._scope(session, row.project_id, row.environment_id)
        row = session.scalar(select(Deployment).where(Deployment.id == identifier)
                             .execution_options(populate_existing=True).with_for_update())
        if row.state_version != expected_version:
            raise StaleDeploymentVersion()
        return row, environment

    @staticmethod
    def _view(row):
        return DeploymentView(
            row.id, row.project_id, row.environment_id, row.operation, row.state,
            row.state_version, row.release_id, row.baseline_deployment_id,
            row.slot, row.runtime_resource_ref, encode(row.spec_snapshot),
        )

    def _event(self, session, row, event_type, data, version=None):
        session.add(DeploymentEvent(
            id=uuid4(), deployment_id=row.id, event_type=event_type,
            state_version=version, source='forge.lifecycle', occurred_at=self._now(),
            data=json_copy(data, 15000),
        ))

    def _change(self, session, row, target, values=None, evidence=None):
        old_state, old_version = row.state, row.state_version
        changes = dict(values or {}, state=target, state_version=old_version + 1)
        changed = session.execute(update(Deployment).where(
            Deployment.id == row.id, Deployment.state == old_state,
            Deployment.state_version == old_version,
        ).values(**changes).execution_options(synchronize_session=False))
        if changed.rowcount != 1:
            raise StaleDeploymentVersion()
        session.expire(row)
        session.refresh(row)
        self._event(session, row, 'state_changed', {
            'from': old_state, 'to': target, 'evidence': evidence or {},
        }, row.state_version)
        session.flush()
        return self._view(row)

    def _release(self, session, identifier, project_id, target):
        release = session.get(Release, identifier)
        if release is None or release.project_id != project_id:
            raise InvalidDeploymentRequest()
        if release.platform != target['config'].get('platform', 'linux/amd64'):
            raise RollbackNotEligible()
        if release.registry_digest is None and release.origin_target_ref != target['ref']:
            raise RollbackNotEligible()
        return release

    def _rollback_target(self, session, request, environment, target):
        previous = session.get(Deployment, request.rollback_target)
        cause = session.get(Deployment, request.rollback_of)
        if (previous is None or cause is None or previous.state != 'succeeded' or
                previous.release_id is None or previous.id == cause.id or
                any(r.environment_id != environment.id or r.project_id != environment.project_id
                    for r in (previous, cause)) or
                previous.spec_snapshot.get('target') != target or
                cause.spec_snapshot.get('target') != target or
                (request.release_id is not None and request.release_id != previous.release_id)):
            raise RollbackNotEligible()
        self._release(session, previous.release_id, environment.project_id, target)
        return previous

    def _insert_admission(self, session, request, payload, project, environment,
                          *, recovery_context=None, inherited_snapshot=None):
        if project.archived_at or environment.archived_at:
            raise ScopeArchived()
        open_row = session.scalar(select(Deployment).where(
            Deployment.environment_id == environment.id, Deployment.finished_at.is_(None),
        ))
        if open_row:
            if open_row.state == 'recovery_required':
                raise RecoveryUnresolved()
            raise ActiveDeploymentConflict()
        target_config = json_copy(environment.target_config, 16384)
        if set(target_config) - {'routing_resource_ref', 'platform', 'region', 'namespace'}:
            raise InvalidDeploymentRequest()
        text_value(target_config.get('routing_resource_ref'))
        for value in target_config.values():
            text_value(value)
        if not re.fullmatch(r'[a-z0-9_]+/[a-z0-9_]+(?:/[a-zA-Z0-9_.-]+)?', target_config.get('platform', 'linux/amd64')):
            raise InvalidDeploymentRequest()
        target = dict(provider=text_value(environment.target_provider, 32),
                      ref=text_value(environment.target_ref), config=target_config,
                      credential_ref=text_value(environment.target_credential_ref, optional=True))
        baseline = session.get(Deployment, environment.current_deployment_id) if environment.current_deployment_id else None
        if baseline and (baseline.state != 'succeeded' or baseline.spec_snapshot.get('target') != target):
            raise RollbackNotEligible()
        release = None
        runtime = payload['runtime_config']
        if request.operation == 'rollback':
            previous = self._rollback_target(session, request, environment, target)
            release = self._release(session, previous.release_id, project.id, target)
            # Restore the actual historical nonsecret runtime specification.
            runtime = previous.spec_snapshot['runtime_config']
        elif request.release_id:
            release = self._release(session, request.release_id, project.id, target)
        policy = self._policy.snapshot()
        if inherited_snapshot:
            # Recovery cannot obtain weaker gates by changing process policy.
            policy = inherited_snapshot['validation_policy']
        snapshot = json_copy({
            'schema_version': 1, 'fingerprint_version': 1, 'request': payload,
            'source': ({'kind': 'release', 'release_id': str(release.id),
                        'repository': release.source_repository, 'commit': release.source_commit,
                        'ref': None, 'credential_ref': None} if release else
                       {'kind': 'build', 'repository': safe_url(project.repository_url),
                        'ref': text_value(request.source_ref or project.default_ref),
                        'credential_ref': text_value(project.source_credential_ref, optional=True)}),
            'target': target, 'runtime_config': runtime,
            'validation_policy': policy,
            'routing_before': recovery_context['observed_routing'] if recovery_context else {
                'destination': baseline.runtime_resource_ref if baseline else None,
                'release_id': str(baseline.release_id) if baseline else None,
            },
            'routing_before_slot': recovery_context['observed_slot'] if recovery_context else (baseline.slot if baseline else None),
            'recovery_handoff': recovery_context,
        }, 60000)
        row = Deployment(
            id=uuid4(), project_id=project.id, environment_id=environment.id,
            release_id=release.id if release else None,
            source_commit=release.source_commit if release else None,
            operation=request.operation, state='queued', state_version=0,
            baseline_deployment_id=baseline.id if baseline else None,
            rollback_of_deployment_id=request.rollback_of,
            rollback_target_deployment_id=request.rollback_target,
            idempotency_key=request.idempotency_key,
            request_fingerprint=fingerprint(payload) if request.idempotency_key is not None else None,
            spec_snapshot=snapshot, requested_by=request.requested_by, created_at=self._now(),
        )
        session.add(row)
        session.flush()
        self._event(session, row, 'state_changed', {'from': None, 'to': 'queued'}, 0)
        session.flush()
        return AdmissionResult(self._view(row), False)


class DeploymentLifecycleService(_Store):
    """Request-facing admission/read surface, with no execution/health methods.

Future transport adapters must authorize the supplied project/environment first.
This library is not an authorization system or a Python sandbox.
"""

    def admit(self, request):
        if not isinstance(request, DeploymentRequest):
            raise InvalidDeploymentRequest()
        payload = canonical_request(request)

        def admit(session):
            project, environment = self._scope(session, request.project_id, request.environment_id)
            if request.idempotency_key is not None:
                existing = session.scalar(select(Deployment).where(
                    Deployment.environment_id == environment.id,
                    Deployment.idempotency_key == request.idempotency_key,
                ))
                if existing:
                    if existing.request_fingerprint != fingerprint(payload):
                        raise IdempotencyConflict()
                    return AdmissionResult(self._view(existing), True)
            return self._insert_admission(session, request, payload, project, environment)
        try:
            return self._run(admit)
        except (IdempotencyConflict, ActiveDeploymentConflict):
            if request.idempotency_key is None:
                raise
            # Fresh transaction after a unique-index race, never reuse an
            # aborted transaction or confuse different constraint meanings.
            return self._run(admit)

    def get(self, deployment_id, project_id):
        def read(session):
            row = session.scalar(select(Deployment).where(
                Deployment.id == deployment_id, Deployment.project_id == project_id,
            ))
            if row is None:
                raise DeploymentNotFound()
            return self._view(row)
        return self._run(read)
