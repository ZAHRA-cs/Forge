from flask import current_app, g
from sqlalchemy import MetaData, create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from forge.config import database_url


class Base(DeclarativeBase):
    metadata = MetaData(schema="forge")


def init_db(app):
    url = database_url(app.config)
    engine = None
    factory = None
    if url is not None:
        engine = create_engine(
            url,
            pool_pre_ping=True,
            pool_size=5,
            max_overflow=0,
            pool_timeout=2,
            connect_args={
                "connect_timeout": 3,
                "options": "-c statement_timeout=3000",
            },
            hide_parameters=True,
        )
        factory = sessionmaker(bind=engine)
    app.extensions["db_engine"] = engine
    app.extensions["db_session_factory"] = factory
    app.teardown_appcontext(close_session)


def get_session():
    if "db_session" not in g:
        factory = current_app.extensions["db_session_factory"]
        if factory is None:
            raise RuntimeError("Database is not configured")
        g.db_session = factory()
    return g.db_session


def close_session(error=None):
    session = g.pop("db_session", None)
    if session is not None:
        session.close()
