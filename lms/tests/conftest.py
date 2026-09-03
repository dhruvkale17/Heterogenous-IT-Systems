"""Fixtures for the session-lifetime tests: an in-memory database and a user."""

import pytest
from sqlmodel import Session, SQLModel, create_engine
from sqlmodel.pool import StaticPool

from lms.app.models import Role, User


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


@pytest.fixture
def alice(db_session):
    user = User(email="alice@corp.com", full_name="Alice Chen", role=Role.employee)
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user
