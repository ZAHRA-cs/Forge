# ADR 0003: Transactional lifecycle with trusted observation boundaries

Status: Accepted for Phase 2.2; local unit and live PostgreSQL validation passed

Targeted review identified routing/cleanup defects and test coverage gaps in the
initial implementation. Corrected validation passed 324 tests (209 unit, 115
PostgreSQL integration) and all 16 runner checks, with no failures, skips or
warnings. Evidence: `/tmp/forge-phase22-corrections-evidence/`. Infrastructure observations in lifecycle
tests are synthetic; this does not validate a real deployment executor.

## Decision

Use SQLAlchemy sessions and the existing six tables for a framework-independent
lifecycle service. Extract Base to forge.db_base and defer Flask imports in the
package initializer. Retain the existing Flask adapter and Base import alias.
No migration, dependency, API, Docker engine, Redis worker or AI integration.

Separate request-facing admission/read methods from an internal trusted
execution interface. Public request data cannot declare infrastructure health or
supply validation observations. This is a composition boundary, not a Python
sandbox: future transports must enforce caller/worker authorization and isolate
execution credentials appropriately.

Each command owns a short transaction with ordered scope locks and bounded
waits. State/version updates, transition events, and current-pointer promotion
commit atomically. Admission uses versioned request-only fingerprints, frozen
configuration and environment-scoped idempotency keys. Commit uncertainty is
reported explicitly and reconciled, never treated as definite rollback.

Use existing append-only events as the validation attempt-ticket ledger. Reserve
attempts before execution. Only the latest requested ticket can supply a result
or pass a gate; pending retries invalidate earlier passes. Context binds phase,
lifecycle version, resource/release/slot, target and policy. Late, duplicate and
out-of-order results cannot override newer requests. No schema change is needed.

Recovery always requires fresh ownership/fencing and actual routing evidence,
plus outcome-specific cleanup/baseline health, candidate checks or rollback-target
availability. Recovery success also requires historical switch authorization.
Neither a passed label nor historical database state can bypass safety gates.
Routing evidence must distinguish explicit absence from missing fields. Cleanup
distinguishes new candidates from reused baselines and preserves healthy/shared
and actively routed resources. An independent transition oracle and fault
injection after parent closure protect against the reviewed regressions.

An atomic rollback handoff records actual observed routing separately from the
last confirmed healthy pointer. A successor inherits frozen safety policy and
restores the target's historical runtime configuration. It must pass ordinary
pre/post-switch gates. Unknown/foreign routing or incomplete recovery blocks
handoff and keeps the environment reserved.

## Consequences

SQLAlchemy is an explicit persistence dependency; no generic repository/event-bus
framework is added. DTOs and pure policies can be reused by future web/worker
adapters. All current schema constraints/grants and existing tests remain.

Validation ledger scans are scoped by deployment/check/phase; a dedicated ticket
table or expression index can be considered only if measured history volume
requires it. No speculative index is introduced.

The service validates evidence contracts but cannot establish physical truth,
fence stale external commands, or atomically commit proxy and database changes.
Exclusive cross-environment routing-resource ownership, authenticated collectors,
real execution/reconciliation, artifact retention and a secret manager remain
prerequisites for deployment automation. Direct SQL by trusted runtime/owner
roles can bypass service-level graph/gate rules.

See [lifecycle design](../deployment-lifecycle.md) for interfaces, transition and
recovery tables, ordering semantics, transaction boundaries and test procedure.
