import { useEffect, useState } from "react";
import type { FormEvent } from "react";
import { api, ApiError } from "../api";
import type { LeaveTypeOut } from "../types";
import { testids } from "../testids";

export default function ApplyLeave() {
  const [types, setTypes] = useState<LeaveTypeOut[]>([]);
  const [leaveType, setLeaveType] = useState("");
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");
  const [halfDay, setHalfDay] = useState(false);
  const [reason, setReason] = useState("");
  const [errors, setErrors] = useState<string[]>([]);
  const [success, setSuccess] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    api.leaveTypes().then((t) => {
      setTypes(t);
      if (t.length) setLeaveType(t[0].code);
    });
  }, []);

  const selectedType = types.find((t) => t.code === leaveType);

  const onSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setErrors([]);
    setSuccess(null);
    setSubmitting(true);
    try {
      const req = await api.applyLeave({
        leave_type: leaveType,
        start_date: start,
        end_date: end,
        half_day: halfDay,
        reason: reason || undefined,
      });
      setSuccess(
        `Request #${req.id} submitted: ${req.days_count} day(s) of ${req.leave_type_name}, status ${req.status}.`
      );
      setStart("");
      setEnd("");
      setHalfDay(false);
      setReason("");
    } catch (err) {
      if (err instanceof ApiError) {
        setErrors(err.errors.map((e) => e.message));
      } else {
        setErrors(["Something went wrong."]);
      }
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div>
      <h2>Apply for leave</h2>
      <form className="apply-form" onSubmit={onSubmit}>
        <label htmlFor="leave-type">Leave type</label>
        <select
          id="leave-type"
          data-testid={testids.applyType}
          value={leaveType}
          onChange={(e) => setLeaveType(e.target.value)}
        >
          {types.map((t) => (
            <option key={t.code} value={t.code}>
              {t.name}
            </option>
          ))}
        </select>

        <label htmlFor="start">Start date</label>
        <input
          id="start"
          data-testid={testids.applyStart}
          type="date"
          value={start}
          onChange={(e) => setStart(e.target.value)}
          required
        />

        <label htmlFor="end">End date</label>
        <input
          id="end"
          data-testid={testids.applyEnd}
          type="date"
          value={end}
          onChange={(e) => setEnd(e.target.value)}
          required
        />

        {selectedType?.allows_half_day && (
          <label className="checkbox-row">
            <input
              data-testid={testids.applyHalfday}
              type="checkbox"
              checked={halfDay}
              onChange={(e) => setHalfDay(e.target.checked)}
            />
            Half day
          </label>
        )}

        <label htmlFor="reason">
          Reason {selectedType?.requires_reason ? "(required)" : "(optional)"}
        </label>
        <textarea
          id="reason"
          data-testid={testids.applyReason}
          value={reason}
          onChange={(e) => setReason(e.target.value)}
        />

        {errors.length > 0 && (
          <div className="error-banner" data-testid={testids.applyError}>
            {errors.map((m, i) => (
              <div key={i}>{m}</div>
            ))}
          </div>
        )}
        {success && (
          <div className="success-banner" data-testid={testids.applySuccess}>
            {success}
          </div>
        )}

        <button data-testid={testids.applySubmit} type="submit" disabled={submitting}>
          {submitting ? "Submitting…" : "Submit request"}
        </button>
      </form>
    </div>
  );
}
