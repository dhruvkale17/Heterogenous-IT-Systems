import { useEffect, useState } from "react";
import { api, ApiError } from "../api";
import type { LeaveRequestOut } from "../types";
import { testids } from "../testids";
import { formatDateRange } from "../dates";

export default function MyLeaves() {
  const [leaves, setLeaves] = useState<LeaveRequestOut[] | null>(null);
  const [confirmId, setConfirmId] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [success, setSuccess] = useState<string | null>(null);

  const reload = () => api.leaves().then(setLeaves);

  useEffect(() => {
    reload();
  }, []);

  const doCancel = async (id: number) => {
    setError(null);
    setSuccess(null);
    try {
      await api.cancelLeave(id);
      setSuccess(`Request #${id} cancelled.`);
      setConfirmId(null);
      reload();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Could not cancel.");
    }
  };

  return (
    <div>
      <h2>My leave requests</h2>

      {error && (
        <div className="error-banner" data-testid={testids.cancelError}>
          {error}
        </div>
      )}
      {success && (
        <div className="success-banner" data-testid={testids.cancelSuccess}>
          {success}
        </div>
      )}

      <table className="leave-table">
        <thead>
          <tr>
            <th>#</th>
            <th>Type</th>
            <th>Dates</th>
            <th>Days</th>
            <th>Reason</th>
            <th>Status</th>
            <th></th>
          </tr>
        </thead>
        <tbody>
          {leaves?.map((r) => {
            const cancellable = r.status === "pending" || r.status === "approved";
            return (
              <tr
                key={r.id}
                data-testid={testids.leaveRow(r.id)}
                data-start={r.start_date}
                data-end={r.end_date}
              >
                <td>{r.id}</td>
                <td>{r.leave_type_name}</td>
                <td>
                  {formatDateRange(r.start_date, r.end_date)}
                  {r.half_day ? " (half day)" : ""}
                </td>
                <td>{r.days_count}</td>
                <td>{r.reason || "—"}</td>
                <td data-testid={testids.leaveStatus(r.id)}>{r.status}</td>
                <td>
                  {cancellable && (
                    <button
                      data-testid={testids.leaveCancel(r.id)}
                      onClick={() => setConfirmId(r.id)}
                    >
                      Cancel
                    </button>
                  )}
                </td>
              </tr>
            );
          })}
          {leaves?.length === 0 && (
            <tr>
              <td colSpan={7}>No leave requests yet.</td>
            </tr>
          )}
        </tbody>
      </table>

      {confirmId !== null && (
        <div className="modal-backdrop">
          <div className="modal" data-testid={testids.cancelDialog}>
            <p>Cancel leave request #{confirmId}?</p>
            <button data-testid={testids.cancelConfirm} onClick={() => doCancel(confirmId)}>
              Yes, cancel it
            </button>
            <button onClick={() => setConfirmId(null)}>Keep it</button>
          </div>
        </div>
      )}
    </div>
  );
}
