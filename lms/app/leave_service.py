"""All leave validation and balance arithmetic.

This module is the single source of truth for the business rules. The API
routers are thin wrappers around these functions, and the tests exercise this
module directly.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import List, Optional

from sqlmodel import Session, select

from .models import Holiday, LeaveBalance, LeaveRequest, LeaveStatus, LeaveType, utcnow

MAX_REQUEST_DAYS = 30
SICK_BACKDATE_LIMIT_DAYS = 7


@dataclass
class LeaveError:
    """A structured validation failure.

    `message` is the human-readable sentence. `context` carries the same
    facts as machine-readable fields so a caller can rebuild the explanation
    in its own wording and date format instead of string-parsing the message
    (BUG-014) - the agent uses it to tell the user exactly which request is
    in the way, without relying on the model to relay it.
    """

    code: str
    field: str
    message: str
    context: Optional[dict] = None

    def dict(self) -> dict:
        return {
            "code": self.code,
            "field": self.field,
            "message": self.message,
            "context": self.context or {},
        }


class LeaveValidationError(Exception):
    def __init__(self, errors: List[LeaveError]):
        self.errors = errors
        super().__init__("; ".join(e.message for e in errors))


# --------------------------------------------------------------------------
# Working-day arithmetic
# --------------------------------------------------------------------------


def get_holidays(session: Session) -> set[date]:
    return {h.day for h in session.exec(select(Holiday)).all()}


def calculate_working_days(
    start: date, end: date, half_day: bool = False, holidays: Optional[set[date]] = None
) -> float:
    """Count working days between start and end inclusive.

    Weekends and public holidays do not consume leave balance. A half-day is
    only meaningful on a single-day request; the caller validates that.
    """
    holidays = holidays or set()
    days = 0
    cursor = start
    while cursor <= end:
        if cursor.weekday() < 5 and cursor not in holidays:
            days += 1
        cursor += timedelta(days=1)

    if half_day and days == 1:
        return 0.5
    return float(days)


# --------------------------------------------------------------------------
# Lookups
# --------------------------------------------------------------------------


def get_leave_type(session: Session, code: str) -> Optional[LeaveType]:
    return session.exec(select(LeaveType).where(LeaveType.code == code.upper())).first()


def get_balance(
    session: Session, user_id: int, leave_type_id: int, year: int
) -> Optional[LeaveBalance]:
    return session.exec(
        select(LeaveBalance).where(
            LeaveBalance.user_id == user_id,
            LeaveBalance.leave_type_id == leave_type_id,
            LeaveBalance.year == year,
        )
    ).first()


def _overlapping(
    session: Session, user_id: int, start: date, end: date, exclude_id: Optional[int] = None
) -> List[LeaveRequest]:
    stmt = select(LeaveRequest).where(
        LeaveRequest.user_id == user_id,
        LeaveRequest.status.in_([LeaveStatus.pending, LeaveStatus.approved]),
        LeaveRequest.start_date <= end,
        LeaveRequest.end_date >= start,
    )
    rows = session.exec(stmt).all()
    if exclude_id is not None:
        rows = [r for r in rows if r.id != exclude_id]
    return rows


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------


def validate_leave_request(
    session: Session,
    user_id: int,
    leave_type: LeaveType,
    start: date,
    end: date,
    half_day: bool,
    reason: Optional[str],
    today: Optional[date] = None,
) -> List[LeaveError]:
    today = today or date.today()
    errors: List[LeaveError] = []

    if end < start:
        errors.append(
            LeaveError("INVALID_RANGE", "end_date", "End date cannot be before the start date.")
        )
        # Everything below assumes a sane range.
        return errors

    if half_day and start != end:
        errors.append(
            LeaveError(
                "HALF_DAY_RANGE", "half_day", "A half-day can only be booked for a single date."
            )
        )
    if half_day and not leave_type.allows_half_day:
        errors.append(
            LeaveError(
                "HALF_DAY_UNSUPPORTED",
                "half_day",
                f"{leave_type.name} cannot be taken as a half-day.",
            )
        )

    # Sick leave may be backdated; everything else must be in the future.
    if start < today:
        if leave_type.code == "SICK":
            if (today - start).days > SICK_BACKDATE_LIMIT_DAYS:
                errors.append(
                    LeaveError(
                        "BACKDATE_LIMIT",
                        "start_date",
                        f"Sick leave can only be backdated up to {SICK_BACKDATE_LIMIT_DAYS} days.",
                    )
                )
        else:
            errors.append(
                LeaveError(
                    "PAST_DATE", "start_date", "Start date cannot be in the past."
                )
            )

    if (end - start).days + 1 > MAX_REQUEST_DAYS:
        errors.append(
            LeaveError(
                "TOO_LONG",
                "end_date",
                f"A single request cannot exceed {MAX_REQUEST_DAYS} calendar days.",
            )
        )

    if leave_type.requires_reason and not (reason or "").strip():
        errors.append(
            LeaveError("REASON_REQUIRED", "reason", f"{leave_type.name} requires a reason.")
        )

    clashes = _overlapping(session, user_id, start, end)
    if clashes:
        # Report every clash, not just the first - otherwise a user clearing
        # one conflict just runs into the next, one round-trip at a time.
        described = []
        for c in clashes:
            clash_type = session.get(LeaveType, c.leave_type_id)
            described.append(
                {
                    "request_id": c.id,
                    "leave_type": clash_type.name if clash_type else "Leave",
                    "start_date": c.start_date.isoformat(),
                    "end_date": c.end_date.isoformat(),
                    "status": c.status.value,
                }
            )
        summary = "; ".join(
            f"#{d['request_id']} ({d['leave_type']}, {d['start_date']}"
            + (f" to {d['end_date']}" if d["start_date"] != d["end_date"] else "")
            + f", {d['status']})"
            for d in described
        )
        errors.append(
            LeaveError(
                "OVERLAP",
                "start_date",
                f"These dates overlap existing leave request(s): {summary}.",
                context={"conflicts": described},
            )
        )

    holidays = get_holidays(session)
    days = calculate_working_days(start, end, half_day, holidays)
    if days == 0:
        errors.append(
            LeaveError(
                "NO_WORKING_DAYS",
                "start_date",
                "That range contains no working days (weekends and public holidays are free).",
            )
        )

    if not leave_type.uncapped:
        balance = get_balance(session, user_id, leave_type.id, start.year)
        if balance is None:
            errors.append(
                LeaveError(
                    "NO_BALANCE_RECORD",
                    "leave_type",
                    f"No {leave_type.name} allocation exists for {start.year}.",
                )
            )
        elif days > balance.available:
            errors.append(
                LeaveError(
                    "INSUFFICIENT_BALANCE",
                    "leave_type",
                    f"Insufficient {leave_type.name} balance: {days:g} day(s) requested "
                    f"but only {balance.available:g} available.",
                    context={
                        "leave_type": leave_type.name,
                        "requested_days": days,
                        "available_days": balance.available,
                        "used_days": balance.used,
                        "pending_days": balance.pending,
                        "allocated_days": balance.allocated,
                    },
                )
            )

    return errors


# --------------------------------------------------------------------------
# Mutations
# --------------------------------------------------------------------------


def apply_leave(
    session: Session,
    user_id: int,
    leave_type: LeaveType,
    start: date,
    end: date,
    half_day: bool = False,
    reason: Optional[str] = None,
    today: Optional[date] = None,
) -> LeaveRequest:
    errors = validate_leave_request(
        session, user_id, leave_type, start, end, half_day, reason, today
    )
    if errors:
        raise LeaveValidationError(errors)

    days = calculate_working_days(start, end, half_day, get_holidays(session))
    request = LeaveRequest(
        user_id=user_id,
        leave_type_id=leave_type.id,
        start_date=start,
        end_date=end,
        half_day=half_day,
        reason=reason,
        status=LeaveStatus.pending,
        days_count=days,
    )
    session.add(request)

    if not leave_type.uncapped:
        balance = get_balance(session, user_id, leave_type.id, start.year)
        if balance:
            balance.pending += days
            session.add(balance)

    session.commit()
    session.refresh(request)
    return request


def cancel_leave(
    session: Session, user_id: int, request_id: int, today: Optional[date] = None
) -> LeaveRequest:
    """Cancel a request and refund the balance it was holding.

    Allowed while pending, or approved with a start date still in the future.
    Leave that has already started or finished cannot be cancelled.
    """
    today = today or date.today()
    request = session.get(LeaveRequest, request_id)

    if request is None or request.user_id != user_id:
        raise LeaveValidationError(
            [LeaveError("NOT_FOUND", "request_id", f"No leave request #{request_id} found.")]
        )

    if request.status in (LeaveStatus.cancelled, LeaveStatus.rejected):
        raise LeaveValidationError(
            [
                LeaveError(
                    "NOT_CANCELLABLE",
                    "request_id",
                    f"Request #{request_id} is already {request.status.value}.",
                )
            ]
        )

    if request.start_date <= today:
        raise LeaveValidationError(
            [
                LeaveError(
                    "ALREADY_STARTED",
                    "request_id",
                    f"Request #{request_id} started on {request.start_date.isoformat()} "
                    "and can no longer be cancelled.",
                )
            ]
        )

    leave_type = session.get(LeaveType, request.leave_type_id)
    if leave_type and not leave_type.uncapped:
        balance = get_balance(session, user_id, request.leave_type_id, request.start_date.year)
        if balance:
            # Refund from whichever bucket the request was holding.
            if request.status == LeaveStatus.pending:
                balance.pending -= request.days_count
            elif request.status == LeaveStatus.approved:
                balance.used -= request.days_count
            session.add(balance)

    request.status = LeaveStatus.cancelled
    request.decided_at = utcnow()
    session.add(request)
    session.commit()
    session.refresh(request)
    return request


def decide_leave(
    session: Session,
    manager_id: int,
    request_id: int,
    approve: bool,
    note: Optional[str] = None,
) -> LeaveRequest:
    """Manager approves or rejects a pending request."""
    request = session.get(LeaveRequest, request_id)
    if request is None:
        raise LeaveValidationError(
            [LeaveError("NOT_FOUND", "request_id", f"No leave request #{request_id} found.")]
        )
    if request.status != LeaveStatus.pending:
        raise LeaveValidationError(
            [
                LeaveError(
                    "NOT_PENDING",
                    "request_id",
                    f"Request #{request_id} is {request.status.value}, not pending.",
                )
            ]
        )

    leave_type = session.get(LeaveType, request.leave_type_id)
    balance = None
    if leave_type and not leave_type.uncapped:
        balance = get_balance(
            session, request.user_id, request.leave_type_id, request.start_date.year
        )

    if balance:
        # Pending days either convert to used, or are released back.
        balance.pending -= request.days_count
        if approve:
            balance.used += request.days_count
        session.add(balance)

    request.status = LeaveStatus.approved if approve else LeaveStatus.rejected
    request.decided_by = manager_id
    request.decided_at = utcnow()
    request.decision_note = note
    session.add(request)
    session.commit()
    session.refresh(request)
    return request
