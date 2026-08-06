"""Rules tests for leave_service - the single source of truth."""

from datetime import date, timedelta

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from lms.app.models import (
    Holiday,
    LeaveBalance,
    LeaveRequest,
    LeaveStatus,
    LeaveType,
    Role,
    User,
)
from lms.app import leave_service as svc

YEAR = 2026


@pytest.fixture
def session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


@pytest.fixture
def world(session):
    """A manager, an employee, five leave types, balances and one holiday."""
    manager = User(
        email="m@x.com", full_name="M", password_hash="x", role=Role.manager
    )
    session.add(manager)
    session.commit()
    session.refresh(manager)

    user = User(
        email="a@x.com",
        full_name="A",
        password_hash="x",
        role=Role.employee,
        manager_id=manager.id,
    )
    session.add(user)

    types = {}
    for code, name, alloc, reason, half, uncapped in [
        ("ANNUAL", "Annual Leave", 24, False, True, False),
        ("SICK", "Sick Leave", 12, True, True, False),
        ("UNPAID", "Unpaid Leave", 0, True, False, True),
        ("WFH", "Work From Home", 36, False, False, False),
    ]:
        lt = LeaveType(
            code=code,
            name=name,
            annual_allocation=alloc,
            requires_reason=reason,
            allows_half_day=half,
            uncapped=uncapped,
        )
        session.add(lt)
        types[code] = lt

    # A Wednesday holiday we can aim requests at.
    session.add(Holiday(day=date(YEAR, 5, 1), name="Labour Day"))
    session.commit()
    session.refresh(user)

    for lt in types.values():
        session.add(
            LeaveBalance(
                user_id=user.id,
                leave_type_id=lt.id,
                year=YEAR,
                allocated=float(lt.annual_allocation),
            )
        )
    session.commit()
    return {"user": user, "manager": manager, "types": types}


# ---------------------------------------------------------------- working days


def test_working_days_skips_weekend():
    # Mon 2026-06-01 .. Sun 2026-06-07 -> 5 working days
    assert svc.calculate_working_days(date(YEAR, 6, 1), date(YEAR, 6, 7)) == 5


def test_working_days_skips_holidays():
    holidays = {date(YEAR, 5, 1)}  # a Friday
    # Mon 2026-04-27 .. Fri 2026-05-01 -> 5 weekdays minus the holiday
    assert (
        svc.calculate_working_days(date(YEAR, 4, 27), date(YEAR, 5, 1), holidays=holidays)
        == 4
    )


def test_half_day_counts_as_half():
    assert svc.calculate_working_days(date(YEAR, 6, 1), date(YEAR, 6, 1), half_day=True) == 0.5


def test_weekend_only_range_is_zero_days():
    # Sat + Sun
    assert svc.calculate_working_days(date(YEAR, 6, 6), date(YEAR, 6, 7)) == 0


# ---------------------------------------------------------------- validation


def _errs(session, world, code="ANNUAL", **kw):
    today = kw.pop("today", date(YEAR, 6, 1))
    defaults = dict(
        start=date(YEAR, 6, 8), end=date(YEAR, 6, 10), half_day=False, reason=None
    )
    defaults.update(kw)
    return svc.validate_leave_request(
        session, world["user"].id, world["types"][code], today=today, **defaults
    )


def test_valid_request_has_no_errors(session, world):
    assert _errs(session, world) == []


def test_end_before_start_rejected(session, world):
    errors = _errs(session, world, start=date(YEAR, 6, 10), end=date(YEAR, 6, 8))
    assert [e.code for e in errors] == ["INVALID_RANGE"]


def test_past_date_rejected_for_annual(session, world):
    errors = _errs(session, world, start=date(YEAR, 5, 4), end=date(YEAR, 5, 5))
    assert "PAST_DATE" in [e.code for e in errors]


def test_sick_leave_may_be_backdated_within_limit(session, world):
    errors = _errs(
        session,
        world,
        code="SICK",
        start=date(YEAR, 5, 28),
        end=date(YEAR, 5, 29),
        reason="flu",
        today=date(YEAR, 6, 1),
    )
    assert errors == []


def test_sick_leave_backdate_limit_enforced(session, world):
    errors = _errs(
        session,
        world,
        code="SICK",
        start=date(YEAR, 5, 4),
        end=date(YEAR, 5, 5),
        reason="flu",
        today=date(YEAR, 6, 1),
    )
    assert "BACKDATE_LIMIT" in [e.code for e in errors]


def test_reason_required_when_type_demands_it(session, world):
    errors = _errs(session, world, code="SICK", reason=None)
    assert "REASON_REQUIRED" in [e.code for e in errors]


def test_half_day_over_multiple_days_rejected(session, world):
    errors = _errs(session, world, half_day=True)
    assert "HALF_DAY_RANGE" in [e.code for e in errors]


def test_half_day_rejected_for_type_that_disallows_it(session, world):
    errors = _errs(
        session, world, code="WFH", start=date(YEAR, 6, 8), end=date(YEAR, 6, 8), half_day=True
    )
    assert "HALF_DAY_UNSUPPORTED" in [e.code for e in errors]


def test_weekend_only_request_rejected(session, world):
    errors = _errs(session, world, start=date(YEAR, 6, 6), end=date(YEAR, 6, 7))
    assert "NO_WORKING_DAYS" in [e.code for e in errors]


def test_request_over_thirty_days_rejected(session, world):
    errors = _errs(session, world, start=date(YEAR, 6, 8), end=date(YEAR, 7, 20))
    assert "TOO_LONG" in [e.code for e in errors]


def test_insufficient_balance_rejected(session, world):
    balance = svc.get_balance(session, world["user"].id, world["types"]["ANNUAL"].id, YEAR)
    balance.used = 23
    session.add(balance)
    session.commit()

    errors = _errs(session, world)  # 3 days requested, 1 available
    assert "INSUFFICIENT_BALANCE" in [e.code for e in errors]


def test_uncapped_type_ignores_balance(session, world):
    errors = _errs(
        session, world, code="UNPAID", reason="sabbatical", start=date(YEAR, 6, 8), end=date(YEAR, 6, 12)
    )
    assert errors == []


def test_overlap_rejected(session, world):
    svc.apply_leave(
        session,
        world["user"].id,
        world["types"]["ANNUAL"],
        date(YEAR, 6, 8),
        date(YEAR, 6, 10),
        today=date(YEAR, 6, 1),
    )
    errors = _errs(session, world, start=date(YEAR, 6, 10), end=date(YEAR, 6, 11))
    assert "OVERLAP" in [e.code for e in errors]


def test_cancelled_request_does_not_block_overlap(session, world):
    req = svc.apply_leave(
        session,
        world["user"].id,
        world["types"]["ANNUAL"],
        date(YEAR, 6, 8),
        date(YEAR, 6, 10),
        today=date(YEAR, 6, 1),
    )
    svc.cancel_leave(session, world["user"].id, req.id, today=date(YEAR, 6, 1))
    assert _errs(session, world) == []


# ---------------------------------------------------------------- mutations


def test_apply_moves_days_into_pending(session, world):
    req = svc.apply_leave(
        session,
        world["user"].id,
        world["types"]["ANNUAL"],
        date(YEAR, 6, 8),
        date(YEAR, 6, 10),
        today=date(YEAR, 6, 1),
    )
    balance = svc.get_balance(session, world["user"].id, world["types"]["ANNUAL"].id, YEAR)
    assert req.days_count == 3
    assert balance.pending == 3
    assert balance.available == 21


def test_apply_raises_on_invalid(session, world):
    with pytest.raises(svc.LeaveValidationError):
        svc.apply_leave(
            session,
            world["user"].id,
            world["types"]["ANNUAL"],
            date(YEAR, 6, 10),
            date(YEAR, 6, 8),
            today=date(YEAR, 6, 1),
        )


def test_cancel_pending_refunds_pending_bucket(session, world):
    req = svc.apply_leave(
        session,
        world["user"].id,
        world["types"]["ANNUAL"],
        date(YEAR, 6, 8),
        date(YEAR, 6, 10),
        today=date(YEAR, 6, 1),
    )
    svc.cancel_leave(session, world["user"].id, req.id, today=date(YEAR, 6, 1))
    balance = svc.get_balance(session, world["user"].id, world["types"]["ANNUAL"].id, YEAR)
    assert balance.pending == 0
    assert balance.available == 24


def test_cancel_approved_future_refunds_used_bucket(session, world):
    req = svc.apply_leave(
        session,
        world["user"].id,
        world["types"]["ANNUAL"],
        date(YEAR, 6, 8),
        date(YEAR, 6, 10),
        today=date(YEAR, 6, 1),
    )
    svc.decide_leave(session, world["manager"].id, req.id, approve=True)
    balance = svc.get_balance(session, world["user"].id, world["types"]["ANNUAL"].id, YEAR)
    assert balance.used == 3 and balance.pending == 0

    svc.cancel_leave(session, world["user"].id, req.id, today=date(YEAR, 6, 1))
    session.refresh(balance)
    assert balance.used == 0
    assert balance.available == 24


def test_cannot_cancel_leave_that_already_started(session, world):
    req = svc.apply_leave(
        session,
        world["user"].id,
        world["types"]["ANNUAL"],
        date(YEAR, 6, 8),
        date(YEAR, 6, 10),
        today=date(YEAR, 6, 1),
    )
    with pytest.raises(svc.LeaveValidationError) as exc:
        svc.cancel_leave(session, world["user"].id, req.id, today=date(YEAR, 6, 9))
    assert exc.value.errors[0].code == "ALREADY_STARTED"


def test_cannot_cancel_twice(session, world):
    req = svc.apply_leave(
        session,
        world["user"].id,
        world["types"]["ANNUAL"],
        date(YEAR, 6, 8),
        date(YEAR, 6, 10),
        today=date(YEAR, 6, 1),
    )
    svc.cancel_leave(session, world["user"].id, req.id, today=date(YEAR, 6, 1))
    with pytest.raises(svc.LeaveValidationError) as exc:
        svc.cancel_leave(session, world["user"].id, req.id, today=date(YEAR, 6, 1))
    assert exc.value.errors[0].code == "NOT_CANCELLABLE"


def test_cannot_cancel_someone_elses_leave(session, world):
    req = svc.apply_leave(
        session,
        world["user"].id,
        world["types"]["ANNUAL"],
        date(YEAR, 6, 8),
        date(YEAR, 6, 10),
        today=date(YEAR, 6, 1),
    )
    with pytest.raises(svc.LeaveValidationError) as exc:
        svc.cancel_leave(session, world["manager"].id, req.id, today=date(YEAR, 6, 1))
    assert exc.value.errors[0].code == "NOT_FOUND"


def test_reject_releases_pending_without_consuming(session, world):
    req = svc.apply_leave(
        session,
        world["user"].id,
        world["types"]["ANNUAL"],
        date(YEAR, 6, 8),
        date(YEAR, 6, 10),
        today=date(YEAR, 6, 1),
    )
    svc.decide_leave(session, world["manager"].id, req.id, approve=False, note="Too busy")
    balance = svc.get_balance(session, world["user"].id, world["types"]["ANNUAL"].id, YEAR)
    assert balance.pending == 0 and balance.used == 0
    assert balance.available == 24


def test_cannot_decide_twice(session, world):
    req = svc.apply_leave(
        session,
        world["user"].id,
        world["types"]["ANNUAL"],
        date(YEAR, 6, 8),
        date(YEAR, 6, 10),
        today=date(YEAR, 6, 1),
    )
    svc.decide_leave(session, world["manager"].id, req.id, approve=True)
    with pytest.raises(svc.LeaveValidationError) as exc:
        svc.decide_leave(session, world["manager"].id, req.id, approve=True)
    assert exc.value.errors[0].code == "NOT_PENDING"


def test_holiday_inside_range_is_not_charged(session, world):
    # Mon 2026-04-27 .. Fri 2026-05-01, where May 1 is a seeded holiday.
    req = svc.apply_leave(
        session,
        world["user"].id,
        world["types"]["ANNUAL"],
        date(YEAR, 4, 27),
        date(YEAR, 5, 1),
        today=date(YEAR, 4, 1),
    )
    assert req.days_count == 4
