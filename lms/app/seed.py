"""Seed the database with demo users, leave types, balances and holidays.

Idempotent: running it again on an existing database is a no-op unless
`reset=True`.
"""

from datetime import date, timedelta

from sqlmodel import Session, SQLModel, select

from .auth import hash_password
from .models import (
    engine,
    Holiday,
    LeaveBalance,
    LeaveRequest,
    LeaveStatus,
    LeaveType,
    Role,
    User,
)

LEAVE_TYPES = [
    # code, name, allocation, requires_reason, allows_half_day, uncapped
    ("ANNUAL", "Annual Leave", 24, False, True, False),
    ("SICK", "Sick Leave", 12, True, True, False),
    ("CASUAL", "Casual Leave", 8, False, True, False),
    ("UNPAID", "Unpaid Leave", 0, True, False, True),
    ("WFH", "Work From Home", 36, False, False, False),
]

DEMO_PASSWORD = "demo1234"


def _holidays_for(year: int) -> list[tuple[date, str]]:
    return [
        (date(year, 1, 1), "New Year's Day"),
        (date(year, 4, 3), "Good Friday"),
        (date(year, 5, 1), "Labour Day"),
        (date(year, 5, 21), "Ascension Day"),
        (date(year, 10, 3), "Unity Day"),
        (date(year, 12, 24), "Christmas Eve"),
        (date(year, 12, 25), "Christmas Day"),
        (date(year, 12, 26), "Boxing Day"),
        (date(year, 12, 31), "New Year's Eve"),
    ]


def seed(reset: bool = False) -> None:
    if reset:
        SQLModel.metadata.drop_all(engine)
    SQLModel.metadata.create_all(engine)

    with Session(engine) as session:
        if session.exec(select(User)).first() is not None:
            return  # already seeded

        year = date.today().year

        for day, name in _holidays_for(year):
            session.add(Holiday(day=day, name=name))

        types: dict[str, LeaveType] = {}
        for code, name, alloc, needs_reason, half, uncapped in LEAVE_TYPES:
            lt = LeaveType(
                code=code,
                name=name,
                annual_allocation=alloc,
                requires_reason=needs_reason,
                allows_half_day=half,
                uncapped=uncapped,
            )
            session.add(lt)
            types[code] = lt
        session.commit()

        maya = User(
            email="maya@corp.com",
            full_name="Maya Rodriguez",
            password_hash=hash_password(DEMO_PASSWORD),
            role=Role.manager,
        )
        session.add(maya)
        session.commit()
        session.refresh(maya)

        alice = User(
            email="alice@corp.com",
            full_name="Alice Chen",
            password_hash=hash_password(DEMO_PASSWORD),
            role=Role.employee,
            manager_id=maya.id,
        )
        bob = User(
            email="bob@corp.com",
            full_name="Bob Okafor",
            password_hash=hash_password(DEMO_PASSWORD),
            role=Role.employee,
            manager_id=maya.id,
        )
        session.add(alice)
        session.add(bob)
        session.commit()
        session.refresh(alice)
        session.refresh(bob)

        for user in (alice, bob, maya):
            for code, lt in types.items():
                session.add(
                    LeaveBalance(
                        user_id=user.id,
                        leave_type_id=lt.id,
                        year=year,
                        allocated=float(lt.annual_allocation),
                    )
                )
        session.commit()

        _seed_alice_history(session, alice.id, types, year)


def _seed_alice_history(
    session: Session, user_id: int, types: dict[str, LeaveType], year: int
) -> None:
    """Give Alice a realistic history so the agent has something to read."""
    today = date.today()
    annual = types["ANNUAL"]
    casual = types["CASUAL"]

    def add(lt: LeaveType, start: date, end: date, status: LeaveStatus, days: float, reason=None):
        session.add(
            LeaveRequest(
                user_id=user_id,
                leave_type_id=lt.id,
                start_date=start,
                end_date=end,
                status=status,
                days_count=days,
                reason=reason,
            )
        )
        balance = session.exec(
            select(LeaveBalance).where(
                LeaveBalance.user_id == user_id,
                LeaveBalance.leave_type_id == lt.id,
                LeaveBalance.year == year,
            )
        ).first()
        if balance:
            if status == LeaveStatus.approved:
                balance.used += days
            elif status == LeaveStatus.pending:
                balance.pending += days
            session.add(balance)

    # An approved trip already taken.
    past_start = today - timedelta(days=45)
    add(annual, past_start, past_start + timedelta(days=4), LeaveStatus.approved, 3)

    # An approved trip still ahead - cancellable.
    future_start = today + timedelta(days=40)
    add(annual, future_start, future_start + timedelta(days=6), LeaveStatus.approved, 5)

    # Something still awaiting Maya's decision.
    pending_start = today + timedelta(days=14)
    add(casual, pending_start, pending_start, LeaveStatus.pending, 1, reason="Family event")

    session.commit()


if __name__ == "__main__":
    import sys

    seed(reset="--reset" in sys.argv)
    print("Seeded. Demo logins:")
    for email in ("alice@corp.com", "bob@corp.com", "maya@corp.com"):
        print(f"  {email} / {DEMO_PASSWORD}")
