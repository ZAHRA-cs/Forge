"""Pure lifecycle rules; observations are supplied only by trusted execution."""
from dataclasses import dataclass
from datetime import datetime, timedelta

from forge.lifecycle.errors import InvalidTransition, UnsafeInfrastructureState


TERMINAL = frozenset({'succeeded', 'rejected', 'failed', 'cancelled'})
ACTIVE = frozenset({'queued', 'building', 'starting', 'validating', 'switching', 'verifying', 'recovery_required'})
EDGES = {
    'queued': {'building', 'starting', 'failed', 'cancelled', 'recovery_required'},
    'building': {'starting', 'failed', 'cancelled', 'recovery_required'},
    'starting': {'validating', 'rejected', 'failed', 'cancelled', 'recovery_required'},
    'validating': {'switching', 'rejected', 'failed', 'cancelled', 'recovery_required'},
    'switching': {'verifying', 'recovery_required'},
    'verifying': {'succeeded', 'recovery_required'},
    'recovery_required': set(),  # Dedicated resolver, never ordinary transitions.
}


@dataclass(frozen=True)
class ValidationPolicy:
    version: int = 1
    checker_version: str = '1'
    max_age_seconds: int = 120
    future_skew_seconds: int = 5

    def snapshot(self):
        return {
            'version': self.version, 'checker_version': self.checker_version,
            'max_age_seconds': self.max_age_seconds, 'future_skew_seconds': self.future_skew_seconds,
            'pre_switch': ['candidate.identity', 'candidate.health', 'routing.ownership', 'routing.precondition'],
            'post_switch': ['candidate.identity', 'candidate.health', 'routing.candidate'],
            'recovery_common': ['recovery.ownership', 'recovery.routing'],
            'recovery_safe_stop': ['recovery.cleanup', 'recovery.baseline'],
            'recovery_success': ['candidate.identity', 'candidate.health', 'routing.candidate'],
            'recovery_handoff': ['recovery.rollback_target'],
        }


def allowed_transition(source, target):
    if target not in EDGES.get(source, set()):
        raise InvalidTransition()


def fresh(observed_at, now, policy):
    if not isinstance(observed_at, datetime) or observed_at.utcoffset() is None:
        raise UnsafeInfrastructureState()
    age = now - observed_at
    if age > timedelta(seconds=policy['max_age_seconds']) or age < -timedelta(seconds=policy['future_skew_seconds']):
        raise UnsafeInfrastructureState()


def required_recovery(policy, outcome):
    if outcome == 'succeeded':
        extra = policy['recovery_success']
    elif outcome == 'handoff':
        extra = policy['recovery_handoff']
    elif outcome in ('rejected', 'failed', 'cancelled'):
        extra = policy['recovery_safe_stop']
    else:
        raise InvalidTransition()
    return policy['recovery_common'] + extra


def routing_evidence(data, route_ref):
    """Missing identity is unknown, never implicit proof of an absent route."""
    from uuid import UUID

    required = {'routing_resource_ref', 'known', 'destination', 'release_id', 'slot', 'route_absent'}
    if (not isinstance(data, dict) or not required <= data.keys() or
            data['routing_resource_ref'] != route_ref or data['known'] is not True or
            type(data['route_absent']) is not bool):
        raise UnsafeInfrastructureState()
    if data['route_absent']:
        if (any(data[key] is not None for key in ('destination', 'release_id', 'slot')) or
                data.get('healthy') is True):
            raise UnsafeInfrastructureState()
    else:
        destination, release = data['destination'], data['release_id']
        if (type(destination) is not str or not destination.strip() or len(destination) > 255 or
                '\x00' in destination or type(release) is not str or data['slot'] not in ('blue', 'green')):
            raise UnsafeInfrastructureState()
        try:
            if str(UUID(release)) != release:
                raise ValueError()
        except ValueError:
            raise UnsafeInfrastructureState() from None
    return data
