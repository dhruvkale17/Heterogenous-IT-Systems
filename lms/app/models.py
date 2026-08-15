"""Database models for the leave management system."""

from datetime import date, datetime, timezone
from enum import Enum
from typing import Optional

import os
from typing import Iterator

from sqlmodel import Field, Session, SQLModel, create_engine


def utcnow() -> datetime:
    """Naive UTC timestamp (SQLite columns are timezone-naive)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Role(str, Enum):
    employee = "employee"
    manager = "manager"


class LeaveStatus(str, Enum):
    pending = "pending"
    approved = "approved"
    rejected = "rejected"
    cancelled = "cancelled"


class User(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    email: str = Field(index=True, unique=True)
    full_name: str
    # None for a user auto-provisioned via Nextcloud SSO, who has never set
    # an LMS password and signs in only through that flow.
    password_hash: Optional[str] = None
    role: Role = Field(default=Role.employee)
    manager_id: Optional[int] = Field(default=None, foreign_key="user.id")


class LeaveType(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    code: str = Field(index=True, unique=True)
    name: str
    annual_allocation: int
    requires_reason: bool = False
    allows_half_day: bool = True
    # Unpaid leave is uncapped: it never fails the balance check.
    uncapped: bool = False


class LeaveBalance(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    leave_type_id: int = Field(foreign_key="leavetype.id", index=True)
    year: int = Field(index=True)
    allocated: float = 0
    used: float = 0
    pending: float = 0

    @property
    def available(self) -> float:
        return self.allocated - self.used - self.pending


class LeaveRequest(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    leave_type_id: int = Field(foreign_key="leavetype.id")
    start_date: date = Field(index=True)
    end_date: date
    half_day: bool = False
    reason: Optional[str] = None
    status: LeaveStatus = Field(default=LeaveStatus.pending, index=True)
    days_count: float = 0
    created_at: datetime = Field(default_factory=utcnow)
    decided_by: Optional[int] = Field(default=None, foreign_key="user.id")
    decided_at: Optional[datetime] = None
    decision_note: Optional[str] = None


class Holiday(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    day: date = Field(index=True, unique=True)
    name: str


# ---------------------------------------------------------------------------
# Engine and session - the tables above and the connection to them are always
# read together, so they live together.
# ---------------------------------------------------------------------------

DB_URL = os.getenv("LMS_DB_URL", "sqlite:///./lms.db")

engine = create_engine(
    DB_URL,
    echo=False,
    connect_args={"check_same_thread": False} if DB_URL.startswith("sqlite") else {},
)


def create_db_and_tables() -> None:
    SQLModel.metadata.create_all(engine)


def get_session() -> Iterator[Session]:
    with Session(engine) as session:
        yield session
