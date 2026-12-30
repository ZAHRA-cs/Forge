# Phase 2.1: deployment persistence

Phase 2.1 implements six SQLAlchemy models and revision
`0002_deployment_schema`. Phase 2.2 adds the database-only
[lifecycle service](deployment-lifecycle.md), without a schema change. Neither
increment implements an API, workers, builds, routing, physical validation,
rollback execution, or AI.
Existing liveness/readiness routes and container configuration are unchanged.

## Relationships

```mermaid
erDiagram
    PROJECTS ||--o{ ENVIRONMENTS : contains
    PROJECTS ||--o{ RELEASES : produces
    ENVIRONMENTS ||--o{ DEPLOYMENTS : receives
    RELEASES o|--o{ DEPLOYMENTS : optional_artifact
    ENVIRONMENTS o|--o| DEPLOYMENTS : current_confirmed
    DEPLOYMENTS o|--o{ DEPLOYMENTS : baseline
    DEPLOYMENTS o|--o{ DEPLOYMENTS : rollback_of
    DEPLOYMENTS o|--o{ DEPLOYMENTS : rollback_target
    DEPLOYMENTS ||--o{ DEPLOYMENT_EVENTS : records
    DEPLOYMENTS ||--o{ VALIDATION_RESULTS : validates

    PROJECTS {
        uuid id PK
        varchar slug UK
    }
    ENVIRONMENTS {
        uuid id PK
        uuid project_id FK
        uuid current_deployment_id FK
        text target_ref
    }
    RELEASES {
        uuid id PK
        uuid project_id FK
        varchar docker_image_id
        varchar registry_digest
    }
    DEPLOYMENTS {
        uuid id PK
        uuid project_id FK
        uuid environment_id FK
        uuid release_id FK
        uuid baseline_deployment_id FK
        uuid rollback_of_deployment_id FK
        uuid rollback_target_deployment_id FK
        varchar idempotency_key
        varchar request_fingerprint
        varchar state
    }
    DEPLOYMENT_EVENTS {
        uuid id PK
        uuid deployment_id FK
        jsonb data
    }
    VALIDATION_RESULTS {
        uuid id PK
        uuid deployment_id FK
        jsonb evidence
    }
```

All tables are in `forge`. UUIDs are generated on SQLAlchemy inserts using the
standard library, without a PostgreSQL extension. Direct SQL clients must supply
IDs. All timestamps are timezone-aware; use UTC. Columns below are required
unless marked `?`. Creation/receipt timestamps default to database time.

ORM relationships provide read-only navigation (`viewonly=True`), with no ORM
delete cascades. Writes set explicit foreign-key IDs in explicit transactions.
Assigning a relationship does not persist a foreign-key change.

## Column dictionary

### projects

| Columns | Type / meaning |
| --- | --- |
| id | UUID primary key |
| slug | VARCHAR(63), unique lowercase identifier, including archived projects |
| name | VARCHAR(128), nonblank display name |
| repository_url | TEXT, nonblank sanitized canonical source URL |
| default_ref | VARCHAR(255), nonblank, default `main` |
| source_credential_ref? | TEXT, opaque credential locator, never its value |
| created_at | TIMESTAMPTZ, default now |
| archived_at? | TIMESTAMPTZ, no earlier than creation |

### environments

| Columns | Type / meaning |
| --- | --- |
| id / project_id | UUID primary key / project foreign key |
| name | VARCHAR(63), normalized name unique within the project |
| target_provider | VARCHAR(32), nonblank adapter key, default `docker` |
| target_ref | TEXT, nonblank logical execution target identifier |
| target_config | JSONB object, default `{}`, at most 16 KiB serialized text |
| target_credential_ref? | TEXT, external secret locator |
| current_deployment_id? | UUID, last confirmed healthy activation |
| created_at / archived_at? | TIMESTAMPTZ; archive cannot precede creation |

One environment represents one effective execution target and traffic route.
The current pointer is a confirmed historical observation, not a live guarantee
about proxy state. A crash during switching requires reconciliation.

### releases

| Columns | Type / meaning |
| --- | --- |
| id / project_id | UUID primary key / project foreign key |
| source_repository? / source_commit? | TEXT / VARCHAR(64), paired provenance; commit is 40 or 64 lowercase hex characters |
| docker_image_id? / origin_target_ref? | VARCHAR(71) / TEXT, paired local artifact identity and originating target |
| image_repository? / registry_digest? | TEXT / VARCHAR(71), paired registry repository and digest |
| platform | VARCHAR(64), OS/architecture and optional variant |
| created_at | TIMESTAMPTZ, default now |

At least one complete local or registry identity is mandatory. Image IDs and
digests must be `sha256:` plus 64 lowercase hex characters; tags cannot be used
in those identity fields. Local image ID and registry digest are distinct.
Deploy by exact ID on its originating Docker target, or repository@digest with
recorded platform. The service must validate the repository reference and must
never silently substitute a mutable tag.

Releases describe completed artifacts, not pending builds. Identity/provenance
cannot be updated by runtime. Finalize publishing before insertion, or register
a new release if a later publishing operation adds a new identity. Commit and
digest are not unique: rebuilds and differing provenance can share content.

### deployments

| Columns | Type / meaning |
| --- | --- |
| id / project_id / environment_id | UUID primary key and scoped ownership |
| release_id? | UUID, absent until a completed artifact exists |
| operation | VARCHAR(16), `deploy` or `rollback`, default `deploy` |
| source_commit? | VARCHAR(64), resolved full commit when known |
| state / state_version | VARCHAR(24) / INTEGER >= 0, defaults `queued` / 0 |
| slot? | VARCHAR(5), `blue` or `green` |
| baseline_deployment_id? | UUID, confirmed activation at admission |
| rollback_of_deployment_id? | UUID, attempt being corrected |
| rollback_target_deployment_id? | UUID, historical artifact/configuration to restore |
| idempotency_key? | VARCHAR(128), nonblank caller key unique per environment |
| request_fingerprint? | VARCHAR(64), lowercase SHA-256 hex of canonical request |
| spec_snapshot | JSONB object <= 64 KiB, numeric `schema_version: 1` required |
| runtime_resource_ref? | TEXT, exact container ID or future cloud resource ID |
| requested_by? | TEXT, opaque actor identifier; no authentication is implemented |
| created_at / started_at? / finished_at? | TIMESTAMPTZ with chronological checks |
| failure_code? / failure_summary? | VARCHAR(64) / VARCHAR(512), sanitized diagnostics |

The immutable specification freezes source URL/requested ref, target settings,
nonsecret runtime settings, secret references, and required validation policy.
Only its object shape, version and size are database-checked; detailed fields,
allowlisting and redaction are future service responsibilities.

### deployment_events

| Columns | Type / meaning |
| --- | --- |
| id / deployment_id | UUID primary key / deployment foreign key |
| event_type / source | VARCHAR(64), nonblank controlled event/producer names |
| state_version? | INTEGER >= 0, required exactly for `state_changed` events |
| severity | VARCHAR(8), `info`, `warning`, `error`; default `info` |
| summary? | VARCHAR(512), sanitized description |
| data | JSONB object <= 16 KiB, default `{}` |
| schema_version | SMALLINT > 0, default 1 |
| occurred_at / recorded_at | TIMESTAMPTZ observation / receipt time; receipt defaults now |

The same transition version cannot be recorded twice for one deployment.
Other event kinds can repeat. Producer clocks are not trusted for causal order;
use transition versions for transitions and recorded_at/id for stable display.

### validation_results

| Columns | Type / meaning |
| --- | --- |
| id / deployment_id | UUID primary key / deployment foreign key |
| check_key | VARCHAR(128), nonblank stable check identifier |
| phase | VARCHAR(16), `pre_switch`, `post_switch`, `recovery` |
| attempt | INTEGER > 0, default 1 |
| status | VARCHAR(16), `passed`, `failed`, `error`, `blocked`, `skipped` |
| checker_version | VARCHAR(64), nonblank implementation version |
| summary? | VARCHAR(512), sanitized outcome |
| evidence | JSONB object <= 64 KiB, default `{}` |
| schema_version | SMALLINT > 0, default 1 |
| started_at / finished_at | TIMESTAMPTZ, finish cannot precede start |

One immutable row per completed check attempt, unique on deployment/check/phase/
attempt. Running checks produce events. A crashed check leaves a missing result,
not an invented pass. Future gates must evaluate the relevant latest attempts
against the frozen policy; skipped/blocked checks cannot silently satisfy it.

## Keys, indexes and deletion

Every primary key, foreign key, unique constraint, check and index is explicitly
named in `forge/models.py` and frozen in the migration. All foreign keys use
`ON DELETE RESTRICT`; runtime has no DELETE or TRUNCATE privileges.

Composite unique keys support unconditional scoped foreign keys:

- environments `(id, project_id)`;
- releases `(id, project_id)`;
- deployments `(id, environment_id, project_id)`.

Deployment environment and release relationships must share its project.
Baseline and both rollback relationships must share its environment and project.
The current-deployment pointer uses the same scoped relationship. Self-reference
is rejected. Ordinary PostgreSQL MATCH SIMPLE permits a null optional reference
without bypassing scope checks when its ID is present.

Indexes include project/environment names, project release history,
environment deployment history, release/predecessor references, current pointer,
event receipt history, unique transition versions and unique validation attempts.
No speculative JSONB GIN indexes are added.

A unique partial index on deployments(environment_id) WHERE finished_at IS NULL
permits exactly one open attempt per environment. It covers queued, executing
and recovery-required states. This limits operations, not blue/green containers.

Archive project/environment records in ordinary use. An explicit privileged
retention process must remove dependents and clear current pointers deliberately;
there is no cascading historical erasure. Artifact retention is separate:
registry garbage collection or Docker pruning can make recorded rollback
artifacts unavailable. A database downgrade to 0001 drops all six domain tables
and their data; it is not an operational rollback mechanism.

## Lifecycle: three different outcomes

Normal progression is queued -> building -> starting -> validating -> switching
-> verifying -> succeeded. Reused artifacts skip building.

- `rejected`: the candidate did not receive traffic; validation failed and
  candidate cleanup is confirmed. The previously healthy deployment remains
  current. A built release, slot and start timestamp are required.
- `failed`: an understood unsuccessful outcome, including failure before an
  image exists. Never use it to conceal unresolved external state.
- `recovery_required`: actual routing, resource state or worker ownership is
  uncertain. It is NOT terminal, finished_at must remain null, and the unique
  open-attempt index prevents admission of another deployment.
- `rollback`: an operation on a NEW deployment, not a lifecycle status and not a
  rewrite of the previous successful activation. The rollback-of and target
  links preserve both the cause and the version restored.
- `cancelled`: safely stopped with required cleanup confirmed.

Terminal states are succeeded/rejected/failed/cancelled, exactly matching the
presence of finished_at. Startup-through-verification states require a release,
slot and start time; success also requires a nonblank exact runtime resource ID.
An image-build failure can finish with no release or runtime resource at all.

The database checks valid row combinations, NOT legal transition edges or
whether infrastructure is actually safe. It cannot stop an authorized lifecycle
update falsely declaring recovery complete. The Phase 2.2 lifecycle service
validates supported edges, increments state_version using compare-and-swap, and
appends the transition event in the same short transaction. Gate evaluation,
compatible targets, terminal immutability and write-once release/source assignment
are service guarantees, not database CHECK guarantees. Physical observations
remain trusted-executor responsibilities. No trigger-based state machine is used.

Lifecycle admission locks the environment row, checks archive/recovery status,
freezes baseline/specification, inserts the attempt/event, then commits before
external work. Never hold a database transaction across a build or health poll.
If recovery hands off to a new rollback, first fence the old worker and reconcile
actual infrastructure. Close the old attempt and insert the rollback in the same
locked transaction, so no independently admitted operation occupies the gap.
Timeout alone is never evidence that recovery is complete.

## Idempotency protocol for the future API

Key and fingerprint must either both be null or both be present. Keys are
case-sensitive, environment-scoped, immutable under runtime grants, and remain
reserved after completion. Null keys permit independent requests. No expiry or
automatic key reuse is implemented.

The future API must authorize access to the environment BEFORE returning an
existing result and delegate fingerprint comparison to the lifecycle service.
The service already implements canonicalization and comparison; API callers must
not supply a trusted fingerprint. A future explicit policy-selection field would
need inclusion in the versioned fingerprint (the current policy is configured
internally). The integration protocol is:

1. Canonicalize the accepted request with a versioned deterministic encoding.
   Include operation, requested source/ref or artifact, target/environment and
   requested nonsecret configuration/validation policy. Encode secret references,
   never secret values. Freeze canonical defaults. Exclude timestamps, generated
   IDs and subsequently resolved branch commits. Record the fingerprint-format
   version in the immutable specification; never change its canonicalization
   rules for an existing version.
2. Compute SHA-256. Retrying the same key with the same fingerprint returns the
   original attempt; a different fingerprint returns a conflict, not its result.
3. Handle unique-constraint races by rolling back and loading the existing row,
   then checking its fingerprint. Never interpret all uniqueness failures as an
   idempotent match: the open-attempt index represents a different conflict.

The database enforces uniqueness, pairing and format only. The lifecycle service
adds hash computation, canonicalization and matching semantics; caller
authorization remains the future transport adapter's responsibility.
Keys must not contain secrets. Fingerprints are not an authorization mechanism.

## Privileges and sensitive data

The migration inspects neither secret values nor container configuration.
Bootstrap creates non-superuser runtime/migration roles without membership in
privileged roles. The migration removes BOTH global and forge-schema table
default grants to runtime and PUBLIC for its executing migration role, then
revokes inherited-from-default table grants explicitly and grants:

| Tables | Runtime privileges |
| --- | --- |
| All six | SELECT and INSERT |
| projects | UPDATE only mutable project settings and archived_at |
| environments | UPDATE only mutable settings, current pointer and archived_at |
| deployments | UPDATE only release/source resolution, lifecycle/version, slot/resource, execution times and failure fields |
| releases, deployment_events, validation_results | NO UPDATE at table OR column level |
| All six | NO DELETE, TRUNCATE, REFERENCES or TRIGGER |

This makes artifact/event/result rows append-only under the actual runtime role,
not merely an ORM convention. Owner/admin access remains trusted and can modify
history. Default-privilege changes apply to the creating role, not every future
owner. A future role-membership or grant change requires another permission
review. UUIDs need no sequence grants. Migration history remains inaccessible to
runtime writes. Restrictive defaults intentionally remain after downgrade;
potentially unsafe pre-upgrade defaults are not restored.

Store only credential locators, sanitized source URLs, allowlisted observations
and bounded text. Neither JSONB nor size limits prevent secret leakage. Never
store credential-bearing URLs, authorization headers, signed URLs, private keys,
passwords or unrestricted environment/log dumps. Redact before persistence and
before diagnostic logging. Future evidence should include expected/observed
values, exact resource IDs, collection time/version, and opaque artifact keys.
AI may later cite event/result IDs but gains no execution authority from them.

## Future routing ownership and cloud support

An environment-scoped lock does NOT prevent two environments from manipulating
the same Nginx route, upstream, cloud listener or other shared routing resource.
Before implementing routing, define a canonical routing-resource identity and
exclusive ownership across environments, enforced by a unique ownership record
or equivalent central allocation. target_ref alone identifies an execution
target and must not be treated as exclusive route ownership. This increment does
not add that future routing table or claim cross-environment routing safety.

Database admission also cannot fence stale external worker commands. Worker
fencing, actual-state reconciliation and safe recovery remain prerequisites for
automatic deployment/rollback. No database transaction can atomically commit a
proxy change and a database pointer change.

Target adapter/reference/configuration and immutable snapshots prepare for cloud
hosts without storing Docker-specific network addresses everywhere. Initially
there is one effective target and one candidate resource per attempt. Replicas,
multi-host placement, cloud TLS/identity and a resource inventory require later
design. Disable target edits during active operations in the future service.

## Validation and reproducibility

Run offline checks with:

```bash
PYTHONDONTWRITEBYTECODE=1 venv/bin/python -m pytest -m 'not integration' -p no:cacheprovider -v
```

Run actual PostgreSQL checks through the existing isolated runner:

```bash
python3 scripts/test-postgres.py --evidence-dir /path/outside/forge/phase21-evidence
```

The runner builds only unique test images/projects, uses fresh external test
credentials, and preserves existing resources. Integration tests require the
same explicitly configured *_test database for restricted runtime and owner
roles. Ordinary tests roll back; committed concurrency fixtures clean up only
their own project IDs. No SQLite substitution is used for PostgreSQL guarantees.

Coverage includes actual SQLSTATE constraint/permission failures, cross-project
and cross-environment references, two-connection admission/idempotency races,
no-image failures, lifecycle values, immutable request fields, evidence limits,
role membership/default ACLs, migration downgrade/re-upgrade with deliberately
unsafe default grants, and Alembic metadata drift checking. Schema downgrade
runs only in the disposable test database, without other test users.

The runner also commits synthetic rows in all six tables, checks them after a
real database restart and after deleting/recreating ONLY the test database
container on the identical named volume. It checks readiness recovery from the
same application container and preserves container IDs/volume evidence. Existing
secret exclusions, startup gating, live outage and cleanup checks remain.

Offline DDL rendering and skipped integration tests do not verify live
PostgreSQL behavior. Runtime permissions, migrations, concurrency and volume
persistence require the disposable Docker/PostgreSQL suite. Phase 2.1 local live
validation passed 90 tests and 16 runner checks; Phase 2.2 validation is reported
with its implementation review. Offline skips alone are never live verification.
