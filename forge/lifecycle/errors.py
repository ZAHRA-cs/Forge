"""Stable, sanitized domain errors; no transport status codes or raw SQL."""


class LifecycleError(Exception):
    code = "lifecycle_error"

    def __init__(self):
        super().__init__(self.code)


class DeploymentNotFound(LifecycleError):
    code = "deployment_not_found"


class InvalidDeploymentRequest(LifecycleError):
    code = "invalid_deployment_request"


class ScopeArchived(LifecycleError):
    code = "scope_archived"


class ActiveDeploymentConflict(LifecycleError):
    code = "active_deployment_conflict"


class RecoveryUnresolved(ActiveDeploymentConflict):
    code = "recovery_unresolved"


class IdempotencyConflict(LifecycleError):
    code = "idempotency_conflict"


class InvalidTransition(LifecycleError):
    code = "invalid_transition"


class StaleDeploymentVersion(LifecycleError):
    code = "stale_deployment_version"


class StaleValidationAttempt(LifecycleError):
    code = "stale_validation_attempt"


class ValidationGateFailed(LifecycleError):
    code = "validation_gate_failed"


class RollbackNotEligible(LifecycleError):
    code = "rollback_not_eligible"


class UnsafeInfrastructureState(LifecycleError):
    code = "unsafe_infrastructure_state"


class PersistenceUnavailable(LifecycleError):
    code = "persistence_unavailable"


class CommitOutcomeUnknown(PersistenceUnavailable):
    code = "commit_outcome_unknown"
