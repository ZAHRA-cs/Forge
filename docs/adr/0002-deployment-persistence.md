# ADR 0002: Scoped deployment history and append-only evidence

Status: Accepted architecture; Phase 2.1 implementation locally validated

Local live PostgreSQL validation passed: 90 tests and all 16 runner checks.
Evidence: `/tmp/forge-phase21-live-evidence/`.

## Context

Forge has a PostgreSQL/SQLAlchemy/psycopg/Alembic foundation but no domain schema
or execution service. We need blue-green history, failed builds, rollback
provenance, future structured diagnosis, and safe concurrent admission without
introducing API/worker/orchestration dependencies.

## Decision

Use six tables in forge: projects, environments, releases, deployments,
deployment_events and validation_results. Use UUIDs, timezone-aware timestamps,
named checks/indexes and scoped composite foreign keys. All deletion is RESTRICT;
archive parents instead of cascading away history. ORM navigation is read-only.

A release is a completed immutable local image ID plus originating target, or a
registry repository/digest plus platform. A deployment is an attempt and may fail
without a release. Freeze a versioned nonsecret specification per attempt.

Keep baseline, rollback-of and rollback-target links distinct. Rejection before
traffic activation is a terminal rejected candidate; rollback is a separate
operation; uncertain infrastructure remains nonterminal recovery_required and
continues to occupy the unique open-attempt index. No automatic timeout unlock.

Use optional environment-scoped idempotency keys paired with request
fingerprints. The database enforces pairing/format/uniqueness. A future API must
compare a versioned canonical-request fingerprint before treating key reuse as
a retry, and authorize access before returning the original operation.

Make releases/events/results append-only through actual runtime grants. Remove
global and schema-specific table default grants to runtime/PUBLIC for the
migration owner, then grant SELECT/INSERT and only necessary column UPDATE
rights on mutable tables. No runtime DELETE/TRUNCATE, no broad default grants.
Restrictive defaults remain after downgrade. Owner/admin access stays trusted.

Use bounded object-valued JSONB for versioned evidence and immutable snapshots;
no speculative GIN indexes. Redaction, semantic payload validation, transition
edges, check gates and reconciliation remain future service responsibilities.

Reserve future exclusive routing-resource ownership across environments. An
open-attempt constraint per environment does not protect a shared proxy route.
Design canonical route identities and enforce exclusive ownership before
introducing routing. Also require stale-worker fencing before automatic recovery.

## Consequences and limitations

No new dependencies, API endpoints, workers, execution engine or AI are added.
The existing runtime image already copies models/migrations; CI already invokes
the extended isolated PostgreSQL runner. Health routes and security settings do
not change.

Database constraints enforce row/scope validity and concurrent admission, not
actual infrastructure safety or a full transition graph. Authorized lifecycle
writes can falsely declare recovery complete unless the future service prevents
it. A database commit cannot atomically change a proxy. Historical artifact
availability, multi-host replicas, authentication/authorization, routing
ownership, worker fencing and a secret manager remain outside this increment.

Downgrade destroys domain data and is tested only on disposable databases.
Append-only privileges are not tamper-proof against database owners. JSONB is
not a privacy boundary. See ../deployment-schema.md for the full dictionary,
relationship diagram, idempotency protocol and validation procedure.
