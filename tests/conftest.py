import os
from collections.abc import Generator
from contextlib import contextmanager
from uuid import uuid4

os.environ.setdefault('DB_USER', 'test')
os.environ.setdefault('DB_PASSWORD', 'test')
os.environ.setdefault('DB_HOST', 'localhost')
os.environ.setdefault('DB_PORT', '5432')
os.environ.setdefault('DB', 'test')

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from db.base import Base
from db.models import AgentRun, Conversation, Message, Users  # noqa: F401


@compiles(JSONB, 'sqlite')
def _sqlite_jsonb(type_, compiler, **kw):
    return 'JSON'


@pytest.fixture
def db_session() -> Generator[Session]:
    engine = create_engine(
        'sqlite://',
        connect_args = {'check_same_thread': False},
        poolclass = StaticPool,
    )

    @event.listens_for(engine, 'connect')
    def _enable_foreign_keys(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute('PRAGMA foreign_keys=ON')
        cursor.close()

    Base.metadata.create_all(engine)
    TestingSession = sessionmaker(bind = engine, autoflush = False, autocommit = False)
    session = TestingSession()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture
def session_factory(db_session: Session):
    @contextmanager
    def factory():
        yield db_session

    return factory


@pytest.fixture
def user(db_session: Session) -> Users:
    row = Users(
        id = uuid4(),
        firebase_id = f'fb-{uuid4()}',
        name = 'Test User',
        email = f'{uuid4()}@example.com',
    )
    db_session.add(row)
    db_session.commit()
    db_session.refresh(row)
    return row


@pytest.fixture
def conversation(db_session: Session, user: Users) -> Conversation:
    row = Conversation(
        id = uuid4(),
        user_id = user.id,
        title = 'Test chat',
    )
    db_session.add(row)
    db_session.commit()
    db_session.refresh(row)
    return row
