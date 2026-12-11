"""SQLite engine and sessions."""

from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path

from sqlalchemy import Engine
from sqlmodel import Session, SQLModel, create_engine

from app import models  # noqa: F401 - importing the module registers the tables
from app.config import get_settings

_SQLITE_FILE_PREFIX = "sqlite:///"


@lru_cache
def get_engine() -> Engine:
    url = get_settings().database_url
    if url.startswith(_SQLITE_FILE_PREFIX) and ":memory:" not in url:
        Path(url.removeprefix(_SQLITE_FILE_PREFIX)).parent.mkdir(parents=True, exist_ok=True)
    # Routes run in a thread pool; SQLite's default refuses to use a connection
    # from another thread than the one that created it.
    return create_engine(url, connect_args={"check_same_thread": False})


def init_db(engine: Engine) -> None:
    SQLModel.metadata.create_all(engine)


def get_session() -> Iterator[Session]:
    """FastAPI dependency: one session per request, closed when the route returns.

    A dependency written as a generator runs the code before `yield` on the way
    in and the code after it on the way out, like a try/finally around the route.
    """
    with Session(get_engine()) as session:
        yield session
