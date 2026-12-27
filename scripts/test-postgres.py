"""Run disposable PostgreSQL, permission, startup-gating and live outage tests."""
import argparse
from datetime import datetime
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid


ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence-dir", type=Path)
    args = parser.parse_args()
    evidence = args.evidence_dir or Path(tempfile.mkdtemp(prefix="forge-db-evidence-"))
    evidence.mkdir(mode=0o700, parents=True, exist_ok=True)
    evidence.chmod(0o700)
    project = "forge-db-test-" + uuid.uuid4().hex[:12]
    image = "forge:" + project
    values = []
    results = []
    canary_id = None
    scratch_image = "forge:" + project + "-context"
    baseline_images = set()
    environment = os.environ.copy()

    def clean(text):
        for value in values:
            text = text.replace(value, "<redacted>")
        return text

    def command(argv, timeout=30, check=True, binary=False):
        try:
            process = subprocess.run(
                argv, cwd=ROOT, env=environment,
                capture_output=True, timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"Command exceeded {timeout}s: {argv[0]}") from None
        if not binary:
            output = clean((process.stdout + process.stderr).decode(errors="replace"))
            with (evidence / "commands.log").open("a") as log:
                log.write("$ " + " ".join(argv) + "\n" + output + "\n")
        if check and process.returncode:
            raise RuntimeError(clean((process.stdout + process.stderr).decode(errors="replace"))[-3000:])
        return process

    def record(test, detail):
        results.append({"test": test, "status": "PASS", "evidence": detail})
        print("PASS: " + test, flush=True)

    def best_effort(argv, timeout=30):
        try:
            return command(argv, timeout=timeout, check=False)
        except (OSError, RuntimeError) as error:
            print("Cleanup/diagnostic command unavailable: " + clean(str(error)), flush=True)
            return None

    def inspect(identifier):
        # Restrict inspection to captured test-owned IDs; never log secret values.
        return json.loads(command(["docker", "inspect", identifier]).stdout)[0]

    def wait(predicate, timeout=60):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(1)
        raise RuntimeError(f"Condition did not succeed within {timeout}s")

    def existing_containers():
        raw = command(["docker", "ps", "-a", "--format", "{{.ID}} {{.State}}"])
        return dict(line.split() for line in raw.stdout.decode().splitlines())

    def owns(identifier):
        return inspect(identifier)["Config"]["Labels"].get("com.docker.compose.project") == project

    def http(app_id):
        program = """import json, urllib.error, urllib.request
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
answers = {}
for path in ('/', '/health', '/ready'):
    try:
        response = opener.open('http://127.0.0.1:5000' + path, timeout=10)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        answers[path] = {'status': response.status, 'body': response.read().decode()}
print(json.dumps(answers))
"""
        process = command(
            ["docker", "exec", app_id, "python", "-B", "-c", program],
            timeout=25, check=False,
        )
        return json.loads(process.stdout) if process.returncode == 0 else None

    def endpoints(app_id, expected_ready):
        answer = http(app_id)
        if answer is None:
            return None
        assert answer["/"] == {"status": 200, "body": "Forge is running!"}
        assert answer["/health"]["status"] == 200
        assert json.loads(answer["/health"]["body"]) == {"status": "healthy"}
        if answer["/ready"]["status"] != expected_ready:
            return None
        expected = "ready" if expected_ready == 200 else "not_ready"
        assert json.loads(answer["/ready"]["body"]) == {"status": expected}
        return answer

    with tempfile.TemporaryDirectory(prefix="forge-db-disposable-") as temporary:
        work = Path(temporary)
        secret_directory = work / "secrets"
        environment.update(
            FORGE_DB_NAME="forge_test",
            FORGE_IMAGE=image,
            FORGE_SECRETS_DIR=str(secret_directory),
            PYTHONDONTWRITEBYTECODE="1",
        )
        # Test services exist only in this disposable project, not the dev file.
        test_configuration = work / "test-service.json"
        test_configuration.write_text(json.dumps({"services": {"tests": {
            "image": image + "-tests",
            "build": {"context": str(ROOT), "target": "test"},
            "environment": {
                "TEST_DATABASE_URL": "postgresql+psycopg://forge_app@db:5432/forge_test",
                "TEST_DATABASE_PASSWORD_FILE": "/run/secrets/app_password",
                "TEST_OWNER_DATABASE_URL": "postgresql+psycopg://forge_migrator@db:5432/forge_test",
                "TEST_OWNER_DATABASE_PASSWORD_FILE": "/run/secrets/migration_password",
                "FORGE_REQUIRE_POSTGRES_TESTS": "1",
            },
            "secrets": ["app_password", "migration_password"],
            "networks": ["database"],
            "depends_on": {"migrate": {"condition": "service_completed_successfully"}},
        }}}))
        compose = ["docker", "compose", "-p", project, "-f", str(ROOT / "compose.yaml"),
                   "-f", str(test_configuration)]
        baseline = existing_containers()
        baseline_images = set(command([
            "docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}"
        ]).stdout.decode().splitlines())
        try:
            command([sys.executable, str(ROOT / "scripts/create-dev-secrets.py"),
                     "--directory", str(secret_directory)])
            values.extend(path.read_text() for path in secret_directory.iterdir())
            assert len(values) == len(set(values)) == 3
            assert secret_directory.resolve() != (ROOT / "secrets/development").resolve()
            assert stat.S_IMODE(secret_directory.stat().st_mode) == 0o700
            assert all(stat.S_IMODE(path.stat().st_mode) == 0o444
                       and path.stat().st_uid == os.getuid()
                       for path in secret_directory.iterdir())
            record("Separate disposable test credentials and permissions",
                   "Fresh external directory mode 0700; three unique files mode 0444; development credentials unused")

            for relative in ("secrets/development/app_password", "secrets/test/postgres_admin"):
                command(["git", "check-ignore", "--no-index", "-q", relative])
            record("Git secret exclusions", "git check-ignore matches development and test credential paths")

            context = work / "context"
            context.mkdir()
            shutil.copyfile(ROOT / ".dockerignore", context / ".dockerignore")
            (context / "Dockerfile").write_text("FROM scratch\nCOPY . /context/\n")
            (context / "source.txt").write_text("source sentinel")
            for relative in ("secrets/test/password", ".env", ".aws/config", ".ssh/id_rsa", "private.key", "cert.pem"):
                path = context / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("SYNTHETIC exclusion sentinel")
            command(["docker", "build", "--label", "forge.database-test=" + project,
                     "-t", scratch_image, str(context)], timeout=90)
            canary_id = command(["docker", "create", "--label", "forge.database-test=" + project,
                                 scratch_image, "/never-executed"]).stdout.decode().strip()
            archive = command(["docker", "export", canary_id], binary=True)
            with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
                paths = set(tar.getnames())
            assert "context/source.txt" in paths
            assert all("context/" + name not in paths for name in (
                "secrets/test/password", ".env", ".aws/config", ".ssh/id_rsa", "private.key", "cert.pem"
            ))
            (evidence / "context-export-paths.json").write_text(json.dumps(sorted(paths), indent=2))
            record("Docker build-context secret exclusions",
                   "Actual scratch-image export includes source sentinel and excludes all synthetic credential sentinels")

            command(compose + ["config", "--quiet"])
            suite = command(compose + ["run", "--build", "--rm", "tests"], timeout=360)
            print(clean(suite.stdout.decode(errors="replace")), flush=True)
            record("Unit and PostgreSQL integration tests", "Test image pytest suite passed against isolated forge_test database")
            db_id = command(compose + ["ps", "--all", "--quiet", "db"]).stdout.decode().strip()
            migration_id = command(compose + ["ps", "--all", "--quiet", "migrate"]).stdout.decode().strip()
            assert owns(db_id) and owns(migration_id)
            migration = inspect(migration_id)
            assert migration["State"]["Status"] == "exited" and migration["State"]["ExitCode"] == 0
            assert not inspect(db_id)["HostConfig"].get("PortBindings")
            database_network = next(iter(inspect(db_id)["NetworkSettings"]["Networks"]))
            network = json.loads(command(["docker", "network", "inspect", database_network]).stdout)[0]
            assert network["Internal"] is True
            record("Private PostgreSQL networking", "No published database ports; database network is internal")

            # Compose run honors dependencies but does not publish service ports.
            app_id = command(compose + ["run", "--detach", "--name", project + "-runtime", "app"],
                             timeout=120).stdout.decode().strip()
            assert owns(app_id)
            app = inspect(app_id)
            # Compose may recreate dependencies while starting the app.
            migration_id = command(compose + ["ps", "--all", "--quiet", "migrate"]).stdout.decode().strip()
            assert owns(migration_id)
            migration = inspect(migration_id)
            assert migration["State"]["Status"] == "exited" and migration["State"]["ExitCode"] == 0
            assert app["Config"]["User"] == "10001:10001"
            assert not app["HostConfig"].get("PortBindings")
            assert datetime.fromisoformat(app["State"]["StartedAt"].replace("Z", "+00:00")) >= datetime.fromisoformat(
                migration["State"]["FinishedAt"].replace("Z", "+00:00")
            )
            phases = {}
            wait(lambda: phases.update(healthy=endpoints(app_id, 200)) or phases["healthy"])
            record("Successful migration startup gating", "Migrator exited 0 before the non-root Gunicorn container started; readiness is 200")
            (evidence / "startup-gating.json").write_text(json.dumps({
                "migration_finished": migration["State"]["FinishedAt"],
                "app_started": app["State"]["StartedAt"], "migration_exit_code": 0,
            }, indent=2))

            mounts = {item["Destination"]: item for item in app["Mounts"]}
            assert set(mounts) == {"/run/secrets/app_password"}
            assert mounts["/run/secrets/app_password"]["RW"] is False
            assert {m["Destination"] for m in migration["Mounts"]} == {"/run/secrets/migration_password"}
            assert not any(value in json.dumps(app["Config"]) for value in values)
            access = """import json, os, pathlib, stat
p=pathlib.Path('/run/secrets/app_password')
assert stat.S_IMODE(p.stat().st_mode)==0o444
assert p.read_text()
assert not pathlib.Path('/run/secrets/migration_password').exists()
assert not pathlib.Path('/run/secrets/postgres_admin').exists()
try:
 p.write_text('forbidden')
except OSError:
 pass
else:
 raise AssertionError('Secret was writable')
print(json.dumps({'uid':os.getuid(),'mode':'0444','readable':True,'write_denied':True,'other_secrets_absent':True}))
"""
            command(["docker", "exec", app_id, "python", "-B", "-c", access])
            record("Runtime secret access and non-disclosure", "UID 10001 reads only its read-only 0444 application secret; privileged secrets absent; credentials absent from container configuration")
            isolation = """import importlib.util, pathlib
assert importlib.util.find_spec('pytest') is None
assert not pathlib.Path('/app/tests').exists()
assert not pathlib.Path('/app/scripts').exists()
print('Runtime image excludes pytest, tests and test tooling')
"""
            command(["docker", "exec", app_id, "python", "-B", "-c", isolation])
            record("Runtime/test image separation", "Runtime contains no pytest, test suite or test tooling")
            wait(lambda: inspect(app_id)["State"].get("Health", {}).get("Status") == "healthy")
            record("Existing Docker HEALTHCHECK", "Unchanged liveness command reports healthy")

            # Commit synthetic domain rows, then verify them from the same app
            # after PostgreSQL restart AND replacement on the same named volume.
            persistence_id = str(uuid.uuid4())
            persistence = """import json, sys
from uuid import UUID, uuid5
from sqlalchemy import insert, select, text
from forge import create_app
from forge.models import Project, Environment, Release, Deployment, DeploymentEvent, ValidationResult
app = create_app()
namespace = UUID(sys.argv[2])
ids = {name: uuid5(namespace, name) for name in ('project', 'environment', 'release', 'deployment', 'event', 'validation')}
engine = app.extensions['db_engine']
with engine.begin() as connection:
 if sys.argv[1] == 'write':
  connection.execute(insert(Project).values(id=ids['project'], slug='persistence-' + namespace.hex, name='Synthetic persistence', repository_url='https://example.invalid/test.git'))
  connection.execute(insert(Environment).values(id=ids['environment'], project_id=ids['project'], name='test', target_ref='synthetic'))
  connection.execute(insert(Release).values(id=ids['release'], project_id=ids['project'], docker_image_id='sha256:' + 'a'*64, origin_target_ref='synthetic', platform='linux/amd64'))
  connection.execute(insert(Deployment).values(id=ids['deployment'], project_id=ids['project'], environment_id=ids['environment'], release_id=ids['release'], spec_snapshot={'schema_version':1}, state='failed', finished_at=text('CURRENT_TIMESTAMP')))
  connection.execute(insert(DeploymentEvent).values(id=ids['event'], deployment_id=ids['deployment'], event_type='synthetic.persistence', source='test-runner', occurred_at=text('CURRENT_TIMESTAMP')))
  connection.execute(insert(ValidationResult).values(id=ids['validation'], deployment_id=ids['deployment'], check_key='synthetic.persistence', phase='pre_switch', status='passed', checker_version='test-1', started_at=text('CURRENT_TIMESTAMP'), finished_at=text('CURRENT_TIMESTAMP')))
 for model, key in ((Project,'project'),(Environment,'environment'),(Release,'release'),(Deployment,'deployment'),(DeploymentEvent,'event'),(ValidationResult,'validation')):
  assert connection.scalar(select(model.id).where(model.id == ids[key])) == ids[key]
print(json.dumps({'operation':sys.argv[1], 'six_tables_verified':True, 'project_id':str(ids['project'])}))
engine.dispose()
"""
            command(["docker", "exec", app_id, "python", "-B", "-c", persistence, "write", persistence_id])
            volume = next(m["Name"] for m in inspect(db_id)["Mounts"]
                          if m["Destination"] == "/var/lib/postgresql/data")

            command(["docker", "stop", "--time", "5", db_id])
            wait(lambda: phases.update(outage=endpoints(app_id, 503)) or phases["outage"])
            assert inspect(app_id)["State"]["Running"] is True
            record("Live PostgreSQL outage", "Actual database container stopped: /health=200, /ready=503, Gunicorn remains running")
            command(["docker", "start", db_id])
            wait(lambda: phases.update(recovered=endpoints(app_id, 200)) or phases["recovered"])
            record("Live PostgreSQL recovery", "Same running application/container returns /ready=200 after database restart; /health remains 200")
            command(["docker", "exec", app_id, "python", "-B", "-c", persistence, "read", persistence_id])
            record("Domain data survives PostgreSQL restart", "Committed records in all six tables remain readable by the runtime role")
            assert owns(db_id)
            command(["docker", "rm", "--force", db_id])
            command(compose + ["up", "--detach", "--no-deps", "db"], timeout=90)
            replacement_id = command(compose + ["ps", "--all", "--quiet", "db"]).stdout.decode().strip()
            assert replacement_id != db_id and owns(replacement_id)
            assert next(m["Name"] for m in inspect(replacement_id)["Mounts"]
                        if m["Destination"] == "/var/lib/postgresql/data") == volume
            wait(lambda: inspect(replacement_id)["State"].get("Health", {}).get("Status") == "healthy")
            wait(lambda: phases.update(recreated=endpoints(app_id, 200)) or phases["recreated"])
            command(["docker", "exec", app_id, "python", "-B", "-c", persistence, "read", persistence_id])
            record("Domain data survives PostgreSQL container recreation",
                   "Different test-owned database container ID, identical named volume, all six records and application readiness verified")
            (evidence / "persistence.json").write_text(json.dumps({
                "original_container_id": db_id, "replacement_container_id": replacement_id,
                "volume": volume, "six_tables_verified": True,
            }, indent=2))
            db_id = replacement_id
            (evidence / "runtime-phases.json").write_text(json.dumps(phases, indent=2))

            # Verify the inverse gating condition without corrupting real migrations.
            command(["docker", "rm", "--force", app_id])
            assert owns(migration_id)
            command(["docker", "rm", migration_id])
            failure = work / "failed-migration.yaml"
            failure.write_text("services:\n  migrate:\n    command: [python, -c, 'raise SystemExit(42)']\n")
            gated = ["docker", "compose", "-p", project, "-f", str(ROOT / "compose.yaml"),
                     "-f", str(test_configuration), "-f", str(failure)]
            attempt = command(gated + ["run", "--detach", "--name", project + "-blocked", "app"],
                              timeout=90, check=False)
            assert attempt.returncode != 0
            failed_id = command(gated + ["ps", "--all", "--quiet", "migrate"]).stdout.decode().strip()
            assert owns(failed_id) and inspect(failed_id)["State"]["ExitCode"] == 42
            app_ids = command(["docker", "ps", "--all", "--quiet", "--filter",
                               "label=com.docker.compose.project=" + project, "--filter",
                               "label=com.docker.compose.service=app"]).stdout.decode().split()
            assert all(not inspect(cid)["State"]["Running"] for cid in app_ids)
            record("Failed migration blocks startup", "Synthetic migration job exited 42; Compose refused to start the dependent application")
        except Exception as error:
            results.append({"test": "Validation execution", "status": "FAIL",
                            "evidence": clean(str(error))})
            print("FAIL: " + clean(str(error)), flush=True)
        finally:
            best_effort(compose + ["logs", "--no-color", "--tail", "100"])
            cleanup = best_effort(compose + ["down", "--volumes", "--remove-orphans"], timeout=90)
            if canary_id:
                canary = best_effort(["docker", "inspect", canary_id])
                if canary is not None and canary.returncode == 0:
                    label = json.loads(canary.stdout)[0]["Config"]["Labels"].get("forge.database-test")
                    if label == project:
                        best_effort(["docker", "rm", canary_id])
            for tag in (scratch_image, image + "-tests", image, "postgres:17.7-bookworm"):
                if tag not in baseline_images:
                    best_effort(["docker", "image", "rm", tag])
            verified_empty = True
            for resource in (["ps", "--all"], ["network", "ls"], ["volume", "ls"]):
                remaining = best_effort(["docker"] + resource + ["--quiet", "--filter",
                                        "label=com.docker.compose.project=" + project])
                verified_empty = verified_empty and remaining is not None and remaining.returncode == 0 and not remaining.stdout.strip()
            remaining_canary = best_effort(["docker", "ps", "--all", "--quiet", "--filter",
                                            "label=forge.database-test=" + project])
            verified_empty = verified_empty and remaining_canary is not None and remaining_canary.returncode == 0 and not remaining_canary.stdout.strip()
            if cleanup is not None and cleanup.returncode == 0 and verified_empty:
                record("Disposable project cleanup", "Test containers, networks and volume removed; temporary credentials deleted with work directory")
            else:
                results.append({"test": "Disposable project cleanup", "status": "FAIL"})
            try:
                preserved = existing_containers() == baseline
            except (OSError, RuntimeError):
                preserved = False
            if preserved:
                record("Pre-existing containers preserved", "Container IDs and running/stopped states match baseline")
            else:
                results.append({"test": "Pre-existing containers preserved", "status": "FAIL"})
            (evidence / "report.json").write_text(json.dumps(results, indent=2) + "\n")
            print("Evidence: " + str(evidence), flush=True)
    return 1 if any(row["status"] == "FAIL" for row in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
