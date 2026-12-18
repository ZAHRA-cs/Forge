# ADR 0001: Forge foundation technology choices

Status: Accepted for Phase 1 database foundation

## Context

Isolated feasibility assessments validated PostgreSQL, SQLAlchemy, psycopg,
Alembic, Docker SDK, Nginx, Redis/RQ, Prometheus and Grafana. Follow-up tests
verified PostgreSQL persistence after container recreation and attribution of
Docker SDK CPU, memory and network metrics to specific synthetic containers.
Sanitized assessment evidence is retained outside this repository.

## Decision

- Adopt PostgreSQL, SQLAlchemy 2.x, psycopg 3 and Alembic for persistence.
- Use separate runtime/migration roles, explicit transactions, private networking,
  named storage and file-backed local development secrets.
- Separate application liveness from database readiness; gate startup on a
  successful one-shot migration job rather than migrating inside Gunicorn.
- Use fresh disposable test credentials, independently of development secrets.
- Prefer Docker SDK statistics for Forge-managed IDs over granting cAdvisor broad
  host visibility. Integration of the collector remains future work.
- Retain Nginx, Redis/RQ and Prometheus/Grafana as validated future candidates.
- Do not integrate a deployment engine or AI provider in this increment.

## Consequences and limitations

Validated versions are compatibility snapshots, not security certifications.
Dependencies and image patches require review before production use.
Direct dependencies are pinned; transitive dependencies and base-image tags are
not yet fully locked.

Persistence is not backup or disaster recovery. Lab backup/restore succeeded,
but HA, point-in-time recovery and encrypted backup operations remain untested.

Docker API access is privileged. ID selection is not an authorization boundary.
cAdvisor workload attribution remained blocked without additional visibility.

RQ in-flight crash recovery and exactly-once behavior remain unverified. Nginx
TLS and zero-downtime switching under concurrent load remain unverified.

AI accessibility, quality, latency, rate limits and costs were not validated:
provider/model selection and credentials were unavailable.
