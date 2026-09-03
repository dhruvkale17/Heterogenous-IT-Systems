"""HTTP surface for the leave management system.

Request/response shapes and the endpoints that use them live together - you
never change one without looking at the other.
"""

from datetime import date
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel
from sqlmodel import Session, select

from . import leave_service
from .auth import (
    authenticate,
    clear_session_cookie,
    current_user,
    require_manager,
    set_session_cookie,
)
from .models import (
    Holiday,
    LeaveBalance,
    LeaveRequest,
    LeaveStatus,
    LeaveType,
    Role,
    User,
    get_session,
)

# ---------------------------------------------------------------------------
# Payload shapes
# ---------------------------------------------------------------------------

class LoginRequest(BaseModel):
    email: str
    password: str


class UserOut(BaseModel):
    id: int
    email: str
    full_name: str
    role: Role


class BalanceOut(BaseModel):
    code: str
    name: str
    allocated: float
    used: float
    pending: float
    available: float
    uncapped: bool


class LeaveRequestIn(BaseModel):
    leave_type: str
    start_date: date
    end_date: date
    half_day: bool = False
    reason: Optional[str] = None


class LeaveRequestOut(BaseModel):
    id: int
    leave_type: str
    leave_type_name: str
    start_date: date
    end_date: date
    half_day: bool
    days_count: float
    reason: Optional[str]
    status: LeaveStatus
    employee_name: Optional[str] = None
    decision_note: Optional[str] = None


class HolidayOut(BaseModel):
    day: date
    name: str


class DecisionIn(BaseModel):
    approve: bool
    note: Optional[str] = None


class ErrorDetail(BaseModel):
    code: str
    field: str
    message: str


class ErrorResponse(BaseModel):
    errors: List[ErrorDetail]


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

auth_router = APIRouter(prefix="/api/auth", tags=["auth"])


@auth_router.post("/login", response_model=UserOut)
def login(payload: LoginRequest, response: Response, session: Session = Depends(get_session)):
    user = authenticate(session, payload.email, payload.password)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Incorrect email or password")
    set_session_cookie(response, user.id)
    return UserOut(id=user.id, email=user.email, full_name=user.full_name, role=user.role)


@auth_router.post("/logout")
def logout(response: Response):
    clear_session_cookie(response)
    return {"ok": True}


@auth_router.get("/me", response_model=UserOut)
def me(user: User = Depends(current_user)):
    return UserOut(id=user.id, email=user.email, full_name=user.full_name, role=user.role)


# ---------------------------------------------------------------------------
# Leaves
# ---------------------------------------------------------------------------

leaves_router = APIRouter(prefix="/api", tags=["leaves"])


def _to_out(session: Session, req: LeaveRequest) -> LeaveRequestOut:
    lt = session.get(LeaveType, req.leave_type_id)
    return LeaveRequestOut(
        id=req.id,
        leave_type=lt.code if lt else "?",
        leave_type_name=lt.name if lt else "?",
        start_date=req.start_date,
        end_date=req.end_date,
        half_day=req.half_day,
        days_count=req.days_count,
        reason=req.reason,
        status=req.status,
        decision_note=req.decision_note,
    )


def _validation_http_error(exc: leave_service.LeaveValidationError) -> HTTPException:
    """Surface structured rule failures as 422 so the UI can render them."""
    return HTTPException(422, detail={"errors": [e.dict() for e in exc.errors]})


@leaves_router.get("/leaves", response_model=List[LeaveRequestOut])
def list_leaves(
    status: Optional[LeaveStatus] = Query(default=None),
    start_from: Optional[date] = Query(default=None),
    start_to: Optional[date] = Query(default=None),
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    stmt = select(LeaveRequest).where(LeaveRequest.user_id == user.id)
    if status:
        stmt = stmt.where(LeaveRequest.status == status)
    if start_from:
        stmt = stmt.where(LeaveRequest.start_date >= start_from)
    if start_to:
        stmt = stmt.where(LeaveRequest.start_date <= start_to)
    rows = session.exec(stmt.order_by(LeaveRequest.start_date.desc())).all()
    return [_to_out(session, r) for r in rows]


@leaves_router.post("/leaves", response_model=LeaveRequestOut)
def create_leave(
    payload: LeaveRequestIn,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    leave_type = leave_service.get_leave_type(session, payload.leave_type)
    if leave_type is None:
        raise HTTPException(
            422,
            detail={
                "errors": [
                    {
                        "code": "UNKNOWN_LEAVE_TYPE",
                        "field": "leave_type",
                        "message": f"Unknown leave type '{payload.leave_type}'.",
                    }
                ]
            },
        )
    try:
        req = leave_service.apply_leave(
            session,
            user.id,
            leave_type,
            payload.start_date,
            payload.end_date,
            payload.half_day,
            payload.reason,
        )
    except leave_service.LeaveValidationError as exc:
        raise _validation_http_error(exc)
    return _to_out(session, req)


@leaves_router.post("/leaves/validate")
def validate_leave(
    payload: LeaveRequestIn,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    """Dry-run a leave request: same rules, nothing written.

    Lets the agent find out a request is impossible *before* asking the human
    to confirm it, instead of taking a confirmation and then failing. Reuses
    `validate_leave_request` directly, so it can never drift from what a real
    submission would decide.
    """
    leave_type = leave_service.get_leave_type(session, payload.leave_type)
    if leave_type is None:
        return {
            "ok": False,
            "errors": [
                {
                    "code": "UNKNOWN_LEAVE_TYPE",
                    "field": "leave_type",
                    "message": f"Unknown leave type '{payload.leave_type}'.",
                }
            ],
        }

    errors = leave_service.validate_leave_request(
        session,
        user.id,
        leave_type,
        payload.start_date,
        payload.end_date,
        payload.half_day,
        payload.reason,
    )
    days = leave_service.calculate_working_days(
        payload.start_date,
        payload.end_date,
        payload.half_day,
        leave_service.get_holidays(session),
    )
    return {"ok": not errors, "errors": [e.dict() for e in errors], "days": days}


@leaves_router.post("/leaves/{request_id}/cancel", response_model=LeaveRequestOut)
def cancel(
    request_id: int,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    try:
        req = leave_service.cancel_leave(session, user.id, request_id)
    except leave_service.LeaveValidationError as exc:
        raise _validation_http_error(exc)
    return _to_out(session, req)


@leaves_router.get("/balances", response_model=List[BalanceOut])
def balances(
    user: User = Depends(current_user), session: Session = Depends(get_session)
):
    year = date.today().year
    rows = session.exec(
        select(LeaveBalance).where(
            LeaveBalance.user_id == user.id, LeaveBalance.year == year
        )
    ).all()
    out = []
    for b in rows:
        lt = session.get(LeaveType, b.leave_type_id)
        if lt is None:
            continue
        out.append(
            BalanceOut(
                code=lt.code,
                name=lt.name,
                allocated=b.allocated,
                used=b.used,
                pending=b.pending,
                available=b.available,
                uncapped=lt.uncapped,
            )
        )
    return sorted(out, key=lambda b: b.code)


@leaves_router.get("/holidays", response_model=List[HolidayOut])
def holidays(session: Session = Depends(get_session), user: User = Depends(current_user)):
    rows = session.exec(select(Holiday).order_by(Holiday.day)).all()
    return [HolidayOut(day=h.day, name=h.name) for h in rows]


@leaves_router.get("/leave-types")
def leave_types(session: Session = Depends(get_session), user: User = Depends(current_user)):
    rows = session.exec(select(LeaveType)).all()
    return [
        {
            "code": t.code,
            "name": t.name,
            "requires_reason": t.requires_reason,
            "allows_half_day": t.allows_half_day,
        }
        for t in rows
    ]


# ---------------------------------------------------------------------------
# Manager approvals
# ---------------------------------------------------------------------------

approvals_router = APIRouter(prefix="/api/approvals", tags=["approvals"])


@approvals_router.get("", response_model=List[LeaveRequestOut])
def pending_queue(
    # Aliased, not named `status`: this module imports fastapi.status, and a
    # parameter of that name shadows it inside the function - which would have
    # turned the error path below into an AttributeError at the moment it was
    # needed. The query string the client sends is still ?status=.
    status_filter: Optional[str] = Query(
        default="pending",
        alias="status",
        description=(
            "Filter the team's requests. 'pending' (the default) is the decision "
            "queue; 'active' means pending or approved; 'all' means every request "
            "this manager's reports have ever submitted."
        ),
    ),
    manager: User = Depends(require_manager),
    session: Session = Depends(get_session),
):
    """A manager's view of their reports' leave.

    Defaulted to pending because that is the decision queue and the reason this
    endpoint exists. It used to be the *only* thing it could return, so a
    manager could act on a request but never look back at one - "show me the
    leave my team submitted" had no answer anywhere in the system, at any
    layer.

    Scoped to direct reports either way. Widening the status filter must not
    widen whose records a manager can see.
    """
    reports = session.exec(select(User).where(User.manager_id == manager.id)).all()
    report_ids = [r.id for r in reports]
    if not report_ids:
        return []

    wanted = (status_filter or "pending").strip().lower()
    if wanted == "all":
        statuses = list(LeaveStatus)
    elif wanted == "active":
        statuses = [LeaveStatus.pending, LeaveStatus.approved]
    else:
        try:
            statuses = [LeaveStatus(wanted)]
        except ValueError:
            # Loudly, not as an empty queue: an unusable filter that silently
            # matched nothing would read as "your team has no leave" (BUG-026).
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"Unknown status '{status_filter}'. Use pending, approved, rejected, "
                "cancelled, active or all.",
            )

    rows = session.exec(
        select(LeaveRequest)
        .where(
            LeaveRequest.user_id.in_(report_ids),
            LeaveRequest.status.in_(statuses),
        )
        .order_by(LeaveRequest.start_date)
    ).all()

    by_id = {r.id: r for r in reports}
    out = []
    for req in rows:
        lt = session.get(LeaveType, req.leave_type_id)
        employee = by_id.get(req.user_id)
        out.append(
            LeaveRequestOut(
                id=req.id,
                leave_type=lt.code if lt else "?",
                leave_type_name=lt.name if lt else "?",
                start_date=req.start_date,
                end_date=req.end_date,
                half_day=req.half_day,
                days_count=req.days_count,
                reason=req.reason,
                status=req.status,
                employee_name=employee.full_name if employee else None,
            )
        )
    return out


@approvals_router.post("/{request_id}/decide", response_model=LeaveRequestOut)
def decide(
    request_id: int,
    payload: DecisionIn,
    manager: User = Depends(require_manager),
    session: Session = Depends(get_session),
):
    target = session.get(LeaveRequest, request_id)
    if target is None:
        raise HTTPException(404, "Leave request not found")

    employee = session.get(User, target.user_id)
    if employee is None or employee.manager_id != manager.id:
        raise HTTPException(403, "That request belongs to someone who does not report to you")

    try:
        req = leave_service.decide_leave(
            session, manager.id, request_id, payload.approve, payload.note
        )
    except leave_service.LeaveValidationError as exc:
        raise HTTPException(422, detail={"errors": [e.dict() for e in exc.errors]})

    lt = session.get(LeaveType, req.leave_type_id)
    return LeaveRequestOut(
        id=req.id,
        leave_type=lt.code if lt else "?",
        leave_type_name=lt.name if lt else "?",
        start_date=req.start_date,
        end_date=req.end_date,
        half_day=req.half_day,
        days_count=req.days_count,
        reason=req.reason,
        status=req.status,
        employee_name=employee.full_name,
        decision_note=req.decision_note,
    )
