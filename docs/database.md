# Database foundation

## Local development

Create development credentials without displaying them:

```bash
python3 scripts/create-dev-secrets.py
docker compose -p forge-dev up --build -d
```

The application publishes localhost port 5000 by default. PostgreSQL has no
published port and joins an internal network. Its named volume survives ordinary
container replacement. `docker compose -p forge-dev down` retains that volume;
deleting the volume destroys its data.

`/health` is application liveness and preserves its original response. `/ready`
checks PostgreSQL connectivity. Neither endpoint creates tables or migrates.
Readiness does not yet compare schema revisions; Compose startup is gated by
successful completion of the Alembic migration service. Applications started
without database configuration remain live but are not ready.

The framework-independent [Phase 2.2 lifecycle service](deployment-lifecycle.md)
owns a fresh session/transaction per command. The Flask adapter below remains
available for unrelated request-scoped database work.

Use explicit transaction blocks:

```python
with get_session().begin():
    # Perform related database operations.
    ...
```

Teardown closes the context's session and rolls back unfinished work; it never
commits automatically. Engines/pools belong to each application process. Pool
checkout, connection establishment and statements have separate limits, not a
single three-second readiness deadline. Tests dispose their application engines.

## Tests

```bash
venv/bin/python -m pytest -m "not integration" -v -p no:cacheprovider
python3 scripts/test-postgres.py
```

The second command generates three fresh credentials in a private temporary
directory outside the repository. It never uses or creates development secrets.
It creates a uniquely named Compose project and a disposable `forge_test`
database. Integration tests refuse databases without the `_test` suffix.
The test-service override exists only in that temporary project; it is absent
from the development Compose file. Test image tags are always unique and do not
reuse an inherited `FORGE_IMAGE` setting.

Checks include actual role restrictions, transaction/session cleanup, secret
permissions and image-context exclusions, successful/failed migration gating,
and live PostgreSQL outage/recovery with Gunicorn kept running. Phase 2.1 adds
constraint/idempotency/concurrency tests, actual append-only permission denials,
migration downgrade/re-upgrade, and six-table persistence after database
container replacement on the same volume. Compose one-off
runtime checks publish no ports, so no UFW exceptions are needed.

Cleanup removes only the unique test project and newly created image tags.
Pre-existing images and containers are preserved; no prune is used. Evidence is
written outside the repository; `--evidence-dir PATH` selects its location.
Docker requests, commands and polling are bounded. Abrupt runner/host termination
can prevent normal cleanup; use the project name in its command log for recovery.
The test runner requires Git, Docker Compose and Python's standard library.

## Credentials and migrations

Runtime receives only its application password. The migrator receives only its
own password. PostgreSQL bootstrap administration is not available to either.
The application role cannot create tables, change migration history, create
roles, or assume a privileged role. Migrations explicitly grant required table
and sequence permissions when domain models are introduced.

Development secrets live under ignored `secrets/development/`. The parent is
mode 0700; files are mode 0444 so the non-root container user can read the explicit
read-only mounts. Other host users cannot traverse the parent. Compose secrets
are local files, not an encrypted vault; privileged host/daemon access remains
trusted. Never print connection URLs or secret contents.

Bootstrap scripts run only on an empty volume. Replacing secret files does not
rotate passwords in an existing database. Do not delete a data volume to rotate
credentials. Generate/review revisions deliberately; never call `create_all()`
or run migrations from application startup. The baseline revision introduces no
domain tables; revision `0002_deployment_schema` adds the six-table deployment
foundation. See [deployment schema](deployment-schema.md) and
[ADR 0002](adr/0002-deployment-persistence.md). PostgreSQL volume retention is not a backup strategy.

The default Docker image remains non-root and contains no pytest/tests. Its
liveness HEALTHCHECK and `server:app` Gunicorn command are unchanged. The test
target includes development dependencies. CI runs offline unit tests, builds the
runtime image, executes the disposable database runner, then retains its existing
standalone runtime checks. A failing database check prevents later normal steps.

External database deployments require an explicit TLS/certificate policy. Review
supported dependency/image patches before production adoption; the current pins
are validated compatibility snapshots, not vulnerability certifications.
