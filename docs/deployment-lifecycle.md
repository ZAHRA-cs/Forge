# Phase 2.2: deployment lifecycle service

This increment adds database-only admission, state transitions, validation gates,
and recovery bookkeeping. It does not build images, operate containers/proxies,
queue work, expose an API, authenticate users, or invoke AI. All observations in
tests are synthetic. The existing six-table schema and runtime grants are
unchanged; no migration or dependency is added.

## Module boundaries and transactions

`forge.db_base` owns framework-independent SQLAlchemy metadata. `forge.models`
imports it directly. `forge.database` retains its Flask adapter and re-exports
Base for compatibility. `forge.__init__` defers web imports until create_app().
Importing models/lifecycle therefore does not import Flask, Docker, Redis/RQ or
an AI SDK; a subprocess test actively blocks those imports.

`forge.lifecycle.service.DeploymentLifecycleService` provides only:

- admit(DeploymentRequest) -> AdmissionResult(deployment, replayed)
- get(deployment_id, project_id) -> DeploymentView

The request contains IDs, optional idempotency key/source reference/release,
rollback references, nonsecret runtime settings and actor attribution. It has no
status, passing-check, snapshot, fingerprint, or infrastructure-observation field.
Future public adapters must authorize scopes before calling these methods.
requested_by is audit attribution, not authentication.

`forge.lifecycle.execution.TrustedExecutionService` is an INTERNAL interface:

- transition(TransitionCommand)
- request_validation(deployment_id, expected_version, check_key) -> CheckTicket
- record_validation(ticket, CheckObservation) -> result ID
- resolve_recovery(deployment_id, expected_version, outcome)
- handoff_to_rollback(deployment_id, expected_version, DeploymentRequest)

Future API handlers must never receive this object, expose these methods, or
construct observations from public request JSON. Only trusted execution
components may supply CandidateObservation, RoutingObservation,
SafeStopObservation, completed Artifact data and check results. Separate Python
objects are an integration boundary, NOT a sandbox or an authorization system.
A process with arbitrary Python execution or runtime database credentials can
bypass service rules; future process/transport authorization remains essential.

Each command creates its own SQLAlchemy Session and transaction from an injected
session factory. No Flask g/current_app or request session is borrowed. Lock
order is project FOR SHARE -> environment FOR UPDATE -> deployment FOR UPDATE.
Project shared locks permit independent environments while coordinating project
settings updates. All lifecycle/evidence writers lock the environment. Fixed
transaction-local lock (1s) and statement (3s) timeouts bound waits; connection
and pool limits remain the caller's engine configuration responsibility.

Return values are immutable dataclasses with a detached snapshot_json string.
No ORM objects escape transactions. Nothing is returned before commit succeeds.
No database transaction spans external work. Domain errors roll back; database
errors are translated without SQL/parameters. Connection loss during commit is
CommitOutcomeUnknown, not a claim that the write rolled back. Reconcile via
idempotent admission or deployment/version/event reads; never repeat external
side effects blindly. There is no implicit retry of execution commands.

## Admission and fingerprints

Admission locks the scope, checks an existing idempotency key first, then rejects
archived scopes and open attempts for a new request. It validates the baseline,
release/rollback eligibility, snapshots configuration, and inserts the queued
attempt plus its state_changed version-0 event in one transaction.

The database one-open-attempt index remains the final concurrency defense.
recovery_required stays open. No timeout unlock is implemented.

The service computes SHA-256 of a version-1 canonical JSON request: IDs,
operation, requested source/release and rollback references, and explicit
nonsecret runtime options. Object keys are sorted; list order is preserved;
non-JSON types/floats, null bytes and excessive depth/size are rejected. Actor,
idempotency key, generated IDs/timestamps and resolved build commits are not
hashed. Omitted source_ref stays null in the canonical request; mutable defaults
are resolved only into the snapshot. Retrying after a default/configuration or
archive change returns the original deployment for the same request/key.

Different content under the same environment/key raises IdempotencyConflict.
Different keys do not bypass an existing open attempt. A unique-index race is
handled only after rollback, with a fresh locked admission transaction and the
same fingerprint comparison. Other database failures are never treated as a
successful idempotent replay. Keys remain reserved after completion.

## Snapshots and artifact identity

Snapshots include schema/fingerprint versions, canonical request, resolved
source selection, target/provider/configuration/credential references, runtime
settings, frozen validation policy, expected prior routing, and optional recovery
handoff context. Only port and single-replica runtime settings are accepted at
this stage. Target settings are restricted to routing_resource_ref, platform,
region and namespace, with bounded string values. A nonblank routing_resource_ref
is required before admission, so missing routing configuration cannot create an
unexecutable reserved attempt. target_ref is a logical identifier, not a
credential URL.

A build snapshots repository/ref/credential locator. Reused releases snapshot
artifact provenance instead of falsely claiming a fresh build from current main.
Rollback restores the target deployment's historical runtime configuration;
rollback runtime overrides are rejected rather than silently ignored. A process
policy change cannot weaken an already admitted deployment or its recovery
handoff: the frozen policy is retained.

Snapshots are deep-copied and bounded. Credential-shaped fields, credential-bearing
URLs, query-bearing URLs, common token/private-key forms and unsupported options
are rejected. No secret file is read or resolved. This is not general-purpose
secret detection: trusted components must never submit raw logs, secret values
under innocent field names, or unrestricted environment dumps.

Completed builds register an append-only release and attach it while moving
building -> starting, in the same transaction. Full Git commit and immutable
image identities are checked; local-only artifacts are restricted to the
originating target/platform. Existing artifacts skip building. Source/release
assignment is not exposed as an arbitrary update operation.

## Transition table

Every unlisted edge is illegal, and all terminal states are immutable through
the service. Existing database CHECKs independently reject invalid row shapes.

| From | To | Service guard |
| --- | --- | --- |
| queued | building | Ordinary build request, no completed release; set start time once. |
| queued | starting | Compatible admitted release; validated candidate preparation. |
| building | starting | Completed artifact/provenance; validated candidate preparation. |
| starting | validating | Fresh exact resource/release/target/slot observation. |
| validating | switching | Complete current pre-switch gate; record switch intent. |
| switching | verifying | Fresh known routing readback to the exact candidate and slot. |
| verifying | succeeded | Complete current post-switch gate; baseline pointer unchanged; atomically promote current pointer. |
| starting, validating | rejected | Candidate never received traffic; confirmed cleanup and safe baseline routing. |
| queued, building, starting, validating | failed | Known routing, controlled execution, mutations/cleanup resolved. |
| queued, building, starting, validating | cancelled | Safe stop plus candidate never received traffic. |
| Any ordinary active state | recovery_required | Stop assuming infrastructure outcome; keep reservation open. |
| recovery_required | terminal outcome | Dedicated recovery resolver and explicit recovery gates below. |

TransitionCommand actions are begin_build, start_candidate, candidate_started,
begin_switch, switch_confirmed, complete, reject_candidate, fail_safely,
cancel_safely and require_recovery. Payload types are internal; callers cannot
supply arbitrary fields to UPDATE. Start time is set once, terminal finish time
only at completion. failure_code uses stable action names, not raw error text.

Candidate preparation needs fresh trusted routing readback matching the admitted
precondition, including slot, plus confirmation that a new slot is available.
It cannot overwrite the observed active slot or the preserved healthy baseline.
During recovery rollback, the healthy baseline resource can be reused when it
is not currently receiving traffic. In that special case candidate_started must
identify that exact historical resource. Other occupied-slot strategies require
a later execution-engine design; the service does not infer slot availability.

## Atomicity and stale commands

Each state update matches deployment ID, expected state and expected version,
increments state_version, and inserts one state_changed event with that version.
Completing success also updates environment.current_deployment_id in that SAME
transaction. A baseline pointer mismatch rejects promotion. An event failure
rolls back the deployment update, release insert or pointer update as applicable.

A stale command raises StaleDeploymentVersion even if its desired target now
matches the row. There is no optimistic success for repeated transition calls.
The complete transition matrix is tested, alongside actual competing sessions.

## Validation tickets and out-of-order results

A result must correspond to a server-issued, persisted validation_requested
event. That event's UUID is the ticket ID; its immutable payload records check,
phase, monotonic attempt, deployment version, exact resource/release/slot,
target and frozen policy version. The existing events table supplies the ticket
ledger; no new table or columns are required. Direct arbitrary validation-row
inserts are not treated as trusted service results.

request_validation reserves an attempt BEFORE external work. A newer request
immediately supersedes earlier attempts, even before its result arrives. Gates
require the latest REQUESTED attempt, not simply the latest passing result.

record_validation validates the stored ticket/context, current phase/version,
approved checker version, observation time after dispatch, freshness, bounded
payload and completion uniqueness. Older, duplicate, fabricated or previous-phase
results are rejected. Completion never assigns a new attempt number: arrival
order cannot turn an old result into a newer pass. Result and validation_recorded
event are inserted atomically, and evidence metadata is service-controlled.

Recording results does not change lifecycle version; parallel checks for one
phase may finish independently. State transitions advance the version, making
outstanding old-phase tickets unusable. All ticket/result/gate operations share
the environment lock, so a retry racing with a gate either invalidates the gate
or arrives after the phase transition and is rejected as stale.

Required gates (checker version 1, max age 120s, future skew <= 5s by default):

| Phase | Required checks |
| --- | --- |
| pre_switch | candidate.identity, candidate.health, routing.ownership, routing.precondition |
| post_switch | candidate.identity, candidate.health, routing.candidate |

A gate requires the latest requested attempt to have a passed result matching
its ticket, phase/version, policy/checker, release, target and candidate identity.
It checks the observation's actual fields, not just its passed label. Missing,
pending, failed, error, skipped, blocked, expired or mismatched results fail.
Physical checks are NOT executed here. The trusted producer must actually
collect them; the service validates supplied evidence and sequencing only.

## Explicit routing evidence and resource-preserving cleanup

Every routing check must contain all six fields: routing_resource_ref, known,
destination, release_id, slot and route_absent. known must be true for a safety
gate. Confirmed absence requires route_absent=true with explicit null destination,
release and slot. A present route requires route_absent=false, a nonblank exact
resource ID, a canonical UUID release ID, and blue/green slot. Unknown, missing,
partial or contradictory observations cannot authorize a transition. In
particular, an omitted destination is NOT treated as a null destination. Absence
cannot simultaneously claim a healthy routed resource. Typed RoutingObservation
requires known, slot and route_absent keyword arguments; the same validator is
used for direct readbacks and persisted check evidence.

A collector's passed label is not authorization: malformed reported evidence
can remain in append-only audit history, but the gate rejects it. It never falls
back to an older passing attempt. Failed/error observations may retain unknown
facts for diagnosis without becoming usable safety proof.

Cleanup derives candidate identity from recorded deployment relationships and
checks the explicit candidate_kind, candidate_resource_ref, candidate_removed,
candidate_preserved and mutations_resolved fields:

| Candidate kind | Required cleanup observation |
| --- | --- |
| not_created | Explicit null resource, removed=false, preserved=false, mutations resolved. |
| created | Exact new candidate removed=true, preserved=false, mutations resolved. It cannot still be the observed routing destination. |
| reused_baseline | Exact compatible rollback baseline removed=false, preserved=true, mutations resolved. It remains available/healthy rather than being deleted. |

A reused baseline is protected even while traffic temporarily points elsewhere.
It cannot be reclassified as newly created to justify removal. Direct safe-stop
and recovery resolution apply the same rule and preserve this distinction in
events. Restoration of the healthy baseline route remains mandatory; preservation
does not bypass ownership, routing, health, cleanup or recovery checks.

Only the previously designed baseline-reuse path is supported. Other registered
historical resources on the same target cannot be attached or cleaned up as a
newly created candidate; other reuse strategies require a later explicit design.
Binding an active routed resource as a supposedly new candidate is rejected.
These checks record/verify trusted observations; they do not delete resources.

## Explicit recovery requirements

Every recovery outcome requires CURRENT recovery-phase results, after recovery
entry. Old pre/post-switch passes cannot satisfy these gates.

| Outcome | Mandatory recovery checks and additional conditions |
| --- | --- |
| All outcomes | recovery.ownership: exclusive route control and previous executor fenced; recovery.routing: fresh known route identity and slot. |
| succeeded | Fresh candidate.identity, candidate.health, routing.candidate; actual recovery routing matches candidate; historical service-authorized pre-switch intent/gate exists; baseline pointer unchanged. |
| failed | recovery.cleanup and recovery.baseline; newly created candidate removed OR reused baseline explicitly preserved; mutations resolved and healthy baseline restored (or initial route confirmed absent). |
| rejected, cancelled | All safe-stop checks, plus candidate_never_routed; no historical switch intent; rejected also requires a completed candidate/start record. |
| rollback handoff | recovery.rollback_target: exact eligible historical deployment/release and artifact availability; ownership/routing checks remain mandatory. |

Recovery routing accepts only known registered candidate/baseline identities or
confirmed absence; unknown or foreign destinations cannot authorize a handoff.
An inconclusive/missing check keeps recovery_required and its admission block.
No force-complete, skip-gate, automatic timeout unlock or general state override
exists. Terminal outcomes cannot be reopened as recovery.

## Rollback handoff: actual routing versus confirmed history

The environment current pointer is the LAST CONFIRMED healthy activation. It is
never taken as proof of actual infrastructure routing. For example, the pointer
can still reference healthy blue while an unhealthy green candidate receives
traffic after an interrupted switch.

Handoff therefore stores separately:

- baseline_deployment_id / last_confirmed_healthy_deployment_id: database history;
- observed_routing and observed_slot: fresh trusted recovery readback;
- source failed attempt and supporting gate result IDs.

The new rollback's routing_before is the OBSERVED route, not an invented route
to the baseline. Pre-switch validation must match that actual precondition.

Under one scope lock/transaction, handoff verifies all recovery/target gates,
closes the original attempt as failed, and inserts the rollback plus its initial
event. The successor keeps the environment reserved with no committed gap.
Any failure restores the original recovery state. Unknown commit outcomes must
be reconciled by reading the parent/successor history; the handoff is not blindly
retried as an idempotent public request.

A rollback target must be historically succeeded in the same scope with a
compatible target/platform and completed immutable release. Rollback-of and
target must differ. Ordinary rollback admission is also subject to open-attempt
exclusion. Rollback gets the same new pre/post-switch gates as any deployment.
The prior successful deployment remains historically succeeded.

## Domain errors

All LifecycleError subclasses expose a stable sanitized code, without HTTP
status codes, raw SQL, parameters, or unrestricted observations:

- InvalidDeploymentRequest, DeploymentNotFound, ScopeArchived: input/scope errors.
- ActiveDeploymentConflict, RecoveryUnresolved, IdempotencyConflict: admission conflicts.
- InvalidTransition, StaleDeploymentVersion, StaleValidationAttempt: lifecycle/order conflicts.
- ValidationGateFailed, UnsafeInfrastructureState, RollbackNotEligible: failed safety guards.
- PersistenceUnavailable, CommitOutcomeUnknown: storage failure versus uncertain commit.

Future adapters choose transport responses and authorization independently.
CommitOutcomeUnknown always requires reconciliation before retrying effects.

## Limits and security boundaries

The database enforces scoped references, row shape, one open attempt, key
uniqueness, and append-only/column-update permissions. The service enforces its
transition graph, snapshots, fingerprint semantics, gates and event atomicity.
Neither proves physical observations true or prevents a stale executor from
issuing external commands. The observation contract requires real ownership and
fencing evidence, but this increment implements neither mechanism.

Before a real execution engine is integrated, define exclusive canonical routing
resource ownership ACROSS environments, trusted worker/collector authentication,
executor fencing and external-state reconciliation. An environment lock is not
a lock on a shared Nginx route. Remote TLS, artifact retention/availability,
secret management, multi-host replicas, transport authorization and general
sensitive-log redaction remain future work. Database owners remain trusted.

## Tests and evidence

Run offline tests using the existing virtual environment:

```bash
PYTHONDONTWRITEBYTECODE=1 venv/bin/python -m pytest -m 'not integration' -p no:cacheprovider -q
```

Run the existing isolated PostgreSQL validator:

```bash
PYTHONDONTWRITEBYTECODE=1 venv/bin/python scripts/test-postgres.py --evidence-dir /tmp/forge-phase22-live-evidence
```

It uses fresh test credentials/private networking, actual forge_app privileges,
unique Docker resources and targeted cleanup. Existing role, migration roundtrip,
metadata drift, outage, persistence and security checks remain unchanged. New
service tests use synthetic internal observations, not Docker/Nginx execution.
Concurrency, stale results, event-failure rollback (including promotion/handoff),
commit uncertainty, lock timeouts, recovery gates and import boundaries are tested.
The 121-case pure transition matrix uses an independently specified expected
graph, including terminal states. Mutation regressions prove it detects both an
added unsafe edge and a removed legal edge. Late handoff fault injection runs
after the parent is closed and its event inserted, at successor insertion and
then at successor initial-event creation. It verifies parent/version, successor,
idempotency key, all six table counts, healthy pointer and admission reservation
are rolled back, and that a subsequent clean handoff succeeds.
No existing test is removed or weakened and CI configuration is unchanged.
