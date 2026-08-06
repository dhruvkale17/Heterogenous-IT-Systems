import { useEffect, useState } from "react";
import { api } from "../api";
import type { LeaveRequestOut } from "../types";
import { testids } from "../testids";

export default function Approvals() {
  const [queue, setQueue] = useState<LeaveRequestOut[] | null>(null);

  const reload = () => api.approvalsQueue().then(setQueue);

  useEffect(() => {
    reload();
  }, []);

  const decide = async (id: number, approve: boolean) => {
    await api.decide(id, approve);
    reload();
  };

  return (
    <div>
      <h2>Pending approvals</h2>
      <table className="leave-table">
        <thead>
          <tr>
            <th>Employee</th>
            <th>Type</th>
            <th>Dates</th>
            <th>Days</th>
            <th>Reason</th>
            <th></th>
          </tr>
        </thead>
        <tbody>
          {queue?.map((r) => (
            <tr key={r.id} data-testid={testids.approvalRow(r.id)}>
              <td>{r.employee_name}</td>
              <td>{r.leave_type_name}</td>
              <td>
                {r.start_date}
                {r.start_date !== r.end_date ? ` → ${r.end_date}` : ""}
              </td>
              <td>{r.days_count}</td>
              <td>{r.reason || "—"}</td>
              <td>
                <button data-testid={testids.approvalApprove(r.id)} onClick={() => decide(r.id, true)}>
                  Approve
                </button>
                <button data-testid={testids.approvalReject(r.id)} onClick={() => decide(r.id, false)}>
                  Reject
                </button>
              </td>
            </tr>
          ))}
          {queue?.length === 0 && (
            <tr>
              <td colSpan={6}>Nothing pending.</td>
            </tr>
          )}
        </tbody>
      </table>
    </div>
  );
}
