import importlib.util
from pathlib import Path
import stat
from unittest.mock import MagicMock

import pytest
from sqlalchemy.exc import SQLAlchemyError

from forge import create_app
from forge.config import database_url
from forge.database import get_session


def make_app():
    return create_app({
        "TESTING": True,
        "DATABASE_URL": None,
        "DATABASE_PASSWORD_FILE": None,
    })


def test_password_file_supports_special_characters(tmp_path):
    password = tmp_path / "password"
    password.write_text("example:/@% password\n")
    url = database_url({
        "DATABASE_URL": "postgresql+psycopg://forge_app@db/forge",
        "DATABASE_PASSWORD_FILE": str(password),
    })
    assert url.password == "example:/@% password"
    assert "example:/@% password" not in repr(url)


@pytest.mark.parametrize("url", ["sqlite://", "invalid", "postgresql+psycopg://db"])
def test_invalid_database_configuration_is_rejected(url):
    with pytest.raises(ValueError):
        database_url({"DATABASE_URL": url})


def test_missing_password_file_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="Cannot read"):
        database_url({
            "DATABASE_URL": "postgresql+psycopg://forge_app@db/forge",
            "DATABASE_PASSWORD_FILE": str(tmp_path / "missing"),
        })


@pytest.mark.parametrize("contents", [b"", b"\xff"])
def test_empty_or_invalid_utf8_secret_is_rejected(tmp_path, contents):
    password = tmp_path / "password"
    password.write_bytes(contents)
    with pytest.raises(ValueError, match="Database password file is empty|Cannot read"):
        database_url({
            "DATABASE_URL": "postgresql+psycopg://forge_app@db/forge",
            "DATABASE_PASSWORD_FILE": str(password),
        })


def test_ambiguous_password_sources_are_rejected(tmp_path):
    password = tmp_path / "password"
    password.write_text("file-password")
    with pytest.raises(ValueError, match="either"):
        database_url({
            "DATABASE_URL": "postgresql+psycopg://forge_app:url-password@db/forge",
            "DATABASE_PASSWORD_FILE": str(password),
        })


@pytest.mark.parametrize("settings", [
    {"DATABASE_PASSWORD_FILE": "missing"},
    {"DATABASE_URL": "postgresql+psycopg://forge_app@db/forge"},
])
def test_incomplete_credentials_are_rejected(settings):
    with pytest.raises(ValueError):
        database_url(settings)


def test_liveness_does_not_require_database():
    client = make_app().test_client()
    response = client.get("/health")
    assert response.status_code == 200
    assert response.get_json() == {"status": "healthy"}
    assert client.get("/ready").status_code == 503


def test_readiness_failure_does_not_expose_details(caplog):
    app = make_app()
    engine = MagicMock()
    engine.connect.side_effect = SQLAlchemyError("sensitive detail")
    app.extensions["db_engine"] = engine
    response = app.test_client().get("/ready")
    assert response.status_code == 503
    assert response.get_json() == {"status": "not_ready"}
    assert "sensitive detail" not in caplog.text


def test_readiness_releases_its_connection():
    app = make_app()
    engine = MagicMock()
    app.extensions["db_engine"] = engine
    response = app.test_client().get("/ready")
    assert response.status_code == 200
    assert response.get_json() == {"status": "ready"}
    engine.connect.return_value.__exit__.assert_called_once()


def test_sessions_are_lazy_scoped_and_closed_on_error():
    app = make_app()
    first, second = MagicMock(), MagicMock()
    factory = MagicMock(side_effect=[first, second])
    app.extensions["db_session_factory"] = factory
    with pytest.raises(RuntimeError):
        with app.app_context():
            factory.assert_not_called()
            assert get_session() is first
            assert get_session() is first
            raise RuntimeError("synthetic failure")
    first.close.assert_called_once()
    first.commit.assert_not_called()
    with app.app_context():
        assert get_session() is second
    second.close.assert_called_once()


def test_unconfigured_session_fails_explicitly():
    with make_app().app_context(), pytest.raises(RuntimeError, match="not configured"):
        get_session()


def test_app_factories_do_not_share_database_state():
    first, second = make_app(), make_app()
    first.extensions["db_session_factory"] = MagicMock()
    assert second.extensions["db_session_factory"] is None


def test_disposable_secrets_are_private_unique_and_not_overwritten(tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts" / "create-dev-secrets.py"
    spec = importlib.util.spec_from_file_location("secret_setup", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    development = tmp_path / "development"
    disposable = tmp_path / "disposable"
    module.create_secrets(development)
    module.create_secrets(disposable)
    assert stat.S_IMODE(disposable.stat().st_mode) == 0o700
    before = {p.name: p.read_text() for p in disposable.iterdir()}
    assert len(set(before.values())) == 3
    assert set(before.values()).isdisjoint(p.read_text() for p in development.iterdir())
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o444 for p in disposable.iterdir())
    module.create_secrets(disposable)
    assert before == {p.name: p.read_text() for p in disposable.iterdir()}
