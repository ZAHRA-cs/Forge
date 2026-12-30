"""Request-side types contain no health assertions or infrastructure observations."""
from dataclasses import dataclass, field
from typing import Mapping
from uuid import UUID


@dataclass(frozen=True)
class DeploymentRequest:
    project_id: UUID
    environment_id: UUID
    idempotency_key: str | None = None
    source_ref: str | None = None
    release_id: UUID | None = None
    operation: str = "deploy"
    rollback_of: UUID | None = None
    rollback_target: UUID | None = None
    runtime_config: Mapping = field(default_factory=dict, repr=False)
    requested_by: str | None = None


@dataclass(frozen=True)
class DeploymentView:
    id: UUID
    project_id: UUID
    environment_id: UUID
    operation: str
    state: str
    version: int
    release_id: UUID | None
    baseline_id: UUID | None
    slot: str | None
    resource_ref: str | None
    snapshot_json: str = field(repr=False)


@dataclass(frozen=True)
class AdmissionResult:
    deployment: DeploymentView
    replayed: bool
