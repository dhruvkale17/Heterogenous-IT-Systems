import { useEffect, useState } from "react";
import { api, ApiError } from "../api";
import type { LeaveRequestOut } from "../types";
import { testids } from "../testids";
import { formatDateRange } from "../dates";

export default function Approvals() {
  const [queue, setQueue] = useState<LeaveRequestOut[] | null>(null);
  const [notes, setNotes] = useState<Record<number, string>>({});
  const [error, setError] = useState<string | null>(null);
  const [success, setSuccess] = useState<string | null>(null);
  // Defaults to the decision queue, which is why a manager comes here. The
  // page could previously show nothing else at all, so a manager could act on
  // a request but never look back at one.
  const [statusFilter, setStatusFilter] = useState("pending");

  const reload = (status = statusFilter) =>
    api.approvalsQueue(status).then(setQueue);

  useEffect(() => {
    setQueue(null);
    reload(statusFilter);
  }, [statusFilter]);

  // BUG-016: this used to be `await api.decide(...); reload();` with no
  // try/catch and no banner. A 422 (the request is no longer pending) or a
  // 403 (not your report) became an unhandled promise rejection: the row
  // simply stayed put and the manager was told nothing at all. Every other
  // mutation in this app reports its outcome in a banner; this one silently
  // swallowed it.
  const decide = async (id: number, approve: boolean) => {
    setError(null);
    setSuccess(null);
    try {
      await api.decide(id, approve, notes[id]?.trim() || undefined);
      setSuccess(`Request #${id} ${approve ? "approved" : "rejected"}.`);
      reload();
    } catch (err) {
      setError(
        err instanceof ApiError
          ? err.message
          : `Could not ${approve ? "approve" : "reject"} request #${id}.`,
      );
    }
  };

  return (
    <div>
      <h2>Team leave</h2>

      {/* The filter is a real control, not a convenience: the agent reads this
          page through the rendered UI, so a status it cannot select is a status
          it cannot report on. */}
      <label className="filter-row">
        Showing{" "}
        <select
          data-testid={testids.approvalStatusFilter}
          value={statusFilter}
          onChange={(e) => setStatusFilter(e.target.value)}
        >
          <option value="pending">awaiting my decision</option>
          <option value="active">pending or approved</option>
          <option value="approved">approved</option>
          <option value="rejected">rejected</option>
          <option value="cancelled">cancelled</option>
          <option value="all">everything</option>
        </select>
      </label>

      {error && (
        <div className="error-banner" data-testid={testids.approvalError}>
          {error}
        </div>
      )}
      {success && (
        <div className="success-banner" data-testid={testids.approvalSuccess}>
          {success}
        </div>
      )}

      <table className="leave-table">
        <thead>
          <tr>
            <th>#</th>
            <th>Employee</th>
            <th>Type</th>
            <th>Dates</th>
            <th>Days</th>
            <th>Reason</th>
            <th>Status</th>
            <th>Note</th>
            <th></th>
          </tr>
        </thead>
        <tbody>
          {queue?.map((r) => (
            // data-start/data-end carry machine-readable ISO dates so the
            // agent never has to parse the human-formatted cell text - the
            // same contract My Leaves uses.
            <tr
              key={r.id}
              data-testid={testids.approvalRow(r.id)}
              data-start={r.start_date}
              data-end={r.end_date}
            >
              <td>{r.id}</td>
              <td>{r.employee_name}</td>
              <td>{r.leave_type_name}</td>
              <td>
                {formatDateRange(r.start_date, r.end_date)}
                {r.half_day ? " (half day)" : ""}
              </td>
              <td>{r.days_count}</td>
              <td>{r.reason || "—"}</td>
              <td data-testid={testids.approvalStatus(r.id)}>{r.status}</td>
              <td>
                <input
                  data-testid={testids.approvalNote(r.id)}
                  placeholder="Optional note"
                  value={notes[r.id] ?? ""}
                  onChange={(e) =>
                    setNotes((prev) => ({ ...prev, [r.id]: e.target.value }))
                  }
                />
              </td>
              <td>
                {/* Only a pending request can be decided. Rendering the
                    buttons on a settled one would offer an action the API
                    answers with 422. */}
                {r.status === "pending" && (
                  <>
                    <button data-testid={testids.approvalApprove(r.id)} onClick={() => decide(r.id, true)}>
                      Approve
                    </button>
                    <button data-testid={testids.approvalReject(r.id)} onClick={() => decide(r.id, false)}>
                      Reject
                    </button>
                  </>
                )}
              </td>
            </tr>
          ))}
          {queue?.length === 0 && (
            <tr>
              <td colSpan={9} data-testid={testids.approvalEmpty}>
                {statusFilter === "pending"
                  ? "Nothing awaiting your decision."
                  : "No requests match that filter."}
              </td>
            </tr>
          )}
        </tbody>
      </table>
    </div>
  );
}
