from pathlib import Path

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


def database_url(settings, prefix="DATABASE"):
    raw_url = settings.get(f"{prefix}_URL")
    password_file = settings.get(f"{prefix}_PASSWORD_FILE")
    if not raw_url:
        if password_file:
            raise ValueError("Database password file requires a database URL")
        return None

    try:
        url = make_url(raw_url)
    except (ArgumentError, ValueError):
        raise ValueError("Invalid database URL") from None

    if (
        url.drivername != "postgresql+psycopg"
        or not url.username
        or not url.host
        or not url.database
    ):
        raise ValueError("A PostgreSQL psycopg URL with user, host and database is required")

    if password_file:
        if url.password is not None:
            raise ValueError("Use either a URL password or a password file")
        try:
            password = Path(password_file).read_text(encoding="utf-8").rstrip("\r\n")
        except (OSError, UnicodeError):
            raise ValueError("Cannot read database password file") from None
        if not password:
            raise ValueError("Database password file is empty")
        url = url.set(password=password)

    if not url.password:
        raise ValueError("Database password is required")
    return url
