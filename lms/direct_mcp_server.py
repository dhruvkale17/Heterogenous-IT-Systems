"""MCP server exposing the leave management system as tools.

A third consumer of `leave_service`, alongside the REST API and the browser
agent. All three call the same functions, so the business rules cannot drift
between them - this file is a protocol wrapper, not new logic.

Auth note: tools take an explicit `user_id` because MCP has no browser and
therefore no session cookie. That is fine for a local prototype and wrong for
production, where each client would carry a real token instead.

Run it:
    .venv/bin/python -m lms.direct_mcp_server
"""

from __future__ import annotations

from datetime import date
from typing import Optional

from mcp.server.mcpserver import MCPServer
from sqlmodel import Session, select

from lms.app import leave_service
from lms.app.models import LeaveRequest, LeaveStatus, LeaveType, User, engine

mcp = MCPServer(
    name="leave-management",
    instructions=(
        "Tools for a company leave management system: check balances, list "
        "and apply for leave, cancel requests, and (for managers) approve or "
        "reject them. Always confirm exact dates with the user before "
        "applying or cancelling anything."
    ),
)


def _leave_row(session: Session, req: LeaveRequest) -> dict:
    lt = session.get(LeaveType, req.leave_type_id)
    return {
        "request_id": req.id,
        "leave_type": lt.code if lt else "?",
        "leave_type_name": lt.name if lt else "?",
        "start_date": req.start_date.isoformat(),
        "end_date": req.end_date.isoformat(),
        "days": req.days_count,
        "reason": req.reason,
        "status": req.status.value,
    }


@mcp.tool()
def whoami(user_id: int) -> dict:
    """Look up who a user id belongs to, and whether they are a manager."""
    with Session(engine) as s:
        user = s.get(User, user_id)
        if user is None:
            return {"ok": False, "error": f"No user with id {user_id}."}
        return {
            "ok": True,
            "user_id": user.id,
            "name": user.full_name,
            "email": user.email,
            "role": user.role.value,
        }


@mcp.tool()
def list_leave_types() -> list[dict]:
    """List the leave types that can be requested, with their allowances."""
    with Session(engine) as s:
        return [
            {
                "code": t.code,
                "name": t.name,
                "annual_allocation": t.annual_allocation,
                "requires_reason": t.requires_reason,
                "allows_half_day": t.allows_half_day,
                "uncapped": t.uncapped,
            }
            for t in s.exec(select(LeaveType)).all()
        ]


@mcp.tool()
def get_balances(user_id: int) -> list[dict]:
    """Show how much leave of each type a user has left this year."""
    with Session(engine) as s:
        out = []
        for t in s.exec(select(LeaveType)).all():
            bal = leave_service.get_balance(s, user_id, t.id, date.today().year)
            if bal is None:
                continue
            out.append(
                {
                    "leave_type": t.code,
                    "name": t.name,
                    "allocated": bal.allocated,
                    "used": bal.used,
                    "pending": bal.pending,
                    "available": "uncapped" if t.uncapped else bal.available,
                }
            )
        return out


@mcp.tool()
def list_leave_requests(user_id: int, status: Optional[str] = None) -> list[dict]:
    """List a user's leave requests, optionally filtered by status
    (pending, approved, rejected, cancelled)."""
    with Session(engine) as s:
        stmt = select(LeaveRequest).where(LeaveRequest.user_id == user_id)
        if status:
            stmt = stmt.where(LeaveRequest.status == LeaveStatus(status))
        rows = s.exec(stmt.order_by(LeaveRequest.start_date)).all()
        return [_leave_row(s, r) for r in rows]


@mcp.tool()
def list_holidays() -> list[dict]:
    """List this year's public holidays. These do not consume leave balance."""
    with Session(engine) as s:
        return [
            {"date": d.isoformat(), "weekday": d.strftime("%A")}
            for d in sorted(leave_service.get_holidays(s))
        ]


@mcp.tool()
def check_leave_request(
    user_id: int,
    leave_type: str,
    start_date: str,
    end_date: str,
    half_day: bool = False,
    reason: Optional[str] = None,
) -> dict:
    """Dry-run a leave request without submitting it.

    Returns the working-day count it would consume and any rule violations,
    so a request can be checked before the user is asked to commit to it.
    """
    with Session(engine) as s:
        lt = leave_service.get_leave_type(s, leave_type)
        if lt is None:
            return {"ok": False, "errors": [f"Unknown leave type '{leave_type}'."]}
        start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
        errors = leave_service.validate_leave_request(
            s, user_id, lt, start, end, half_day, reason
        )
        days = leave_service.calculate_working_days(
            start, end, half_day, leave_service.get_holidays(s)
        )
        return {
            "ok": not errors,
            "working_days": days,
            "errors": [e.message for e in errors],
        }


@mcp.tool()
def apply_for_leave(
    user_id: int,
    leave_type: str,
    start_date: str,
    end_date: str,
    reason: str,
    half_day: bool = False,
) -> dict:
    """Submit a leave request. Dates are DD-MM-YYYY.

    The reason must be the user's own words - do not invent one. Confirm the
    exact dates and type with the user before calling this.
    """
    with Session(engine) as s:
        lt = leave_service.get_leave_type(s, leave_type)
        if lt is None:
            return {"ok": False, "errors": [f"Unknown leave type '{leave_type}'."]}
        try:
            req = leave_service.apply_leave(
                s,
                user_id,
                lt,
                date.fromisoformat(start_date),
                date.fromisoformat(end_date),
                half_day,
                reason,
            )
        except leave_service.LeaveValidationError as exc:
            return {"ok": False, "errors": [e.message for e in exc.errors]}
        return {"ok": True, **_leave_row(s, req)}


@mcp.tool()
def cancel_leave_request(user_id: int, request_id: int) -> dict:
    """Cancel one of the user's own leave requests, refunding the balance.

    Only works while pending, or approved but not yet started.
    """
    with Session(engine) as s:
        try:
            req = leave_service.cancel_leave(s, user_id, request_id)
        except leave_service.LeaveValidationError as exc:
            return {"ok": False, "errors": [e.message for e in exc.errors]}
        return {"ok": True, **_leave_row(s, req)}


@mcp.tool()
def list_pending_approvals(manager_id: int) -> list[dict]:
    """List leave requests awaiting this manager's decision."""
    with Session(engine) as s:
        manager = s.get(User, manager_id)
        if manager is None or manager.role.value != "manager":
            return [{"error": f"User {manager_id} is not a manager."}]

        reports = s.exec(select(User).where(User.manager_id == manager_id)).all()
        by_id = {r.id: r for r in reports}
        if not by_id:
            return []

        rows = s.exec(
            select(LeaveRequest).where(
                LeaveRequest.user_id.in_(list(by_id)),
                LeaveRequest.status == LeaveStatus.pending,
            )
        ).all()
        return [
            {**_leave_row(s, r), "employee": by_id[r.user_id].full_name} for r in rows
        ]


@mcp.tool()
def decide_leave_request(
    manager_id: int, request_id: int, approve: bool, note: Optional[str] = None
) -> dict:
    """Approve or reject a pending request belonging to one of the manager's reports."""
    with Session(engine) as s:
        req = s.get(LeaveRequest, request_id)
        if req is None:
            return {"ok": False, "errors": [f"No leave request #{request_id}."]}

        employee = s.get(User, req.user_id)
        if employee is None or employee.manager_id != manager_id:
            return {
                "ok": False,
                "errors": [f"Request #{request_id} is not yours to decide."],
            }
        try:
            decided = leave_service.decide_leave(s, manager_id, request_id, approve, note)
        except leave_service.LeaveValidationError as exc:
            return {"ok": False, "errors": [e.message for e in exc.errors]}
        return {"ok": True, **_leave_row(s, decided), "employee": employee.full_name}


if __name__ == "__main__":
    mcp.run()
