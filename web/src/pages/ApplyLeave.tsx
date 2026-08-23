import { useEffect, useState } from "react";
import type { FormEvent } from "react";
import { api, ApiError } from "../api";
import type { LeaveTypeOut, LeaveValidationOut } from "../types";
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
  const [validation, setValidation] = useState<LeaveValidationOut | null>(null);
  const [validating, setValidating] = useState(false);
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    api.leaveTypes().then((t) => {
      setTypes(t);
      if (t.length) setLeaveType(t[0].code);
    });
  }, []);

  const selectedType = types.find((t) => t.code === leaveType);

  const payload = () => ({
    leave_type: leaveType,
    start_date: start,
    end_date: end,
    half_day: halfDay,
    reason: reason || undefined,
  });

  const clearValidation = () => setValidation(null);

  const onValidate = async () => {
    setErrors([]);
    setSuccess(null);
    setValidation(null);
    setValidating(true);
    try {
      setValidation(await api.validateLeave(payload()));
    } catch (err) {
      setValidation({
        ok: false,
        days: 0,
        errors:
          err instanceof ApiError
            ? err.errors
            : [{ code: "UI_ERROR", field: "", message: "Could not check this request." }],
      });
    } finally {
      setValidating(false);
    }
  };

  const onSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setErrors([]);
    setSuccess(null);
    setValidation(null);
    setSubmitting(true);
    try {
      const req = await api.applyLeave(payload());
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
          onChange={(e) => {
            setLeaveType(e.target.value);
            setHalfDay(false);
            clearValidation();
          }}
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
          onChange={(e) => {
            setStart(e.target.value);
            clearValidation();
          }}
          required
        />

        <label htmlFor="end">End date</label>
        <input
          id="end"
          data-testid={testids.applyEnd}
          type="date"
          value={end}
          onChange={(e) => {
            setEnd(e.target.value);
            clearValidation();
          }}
          required
        />

        {selectedType?.allows_half_day && (
          <label className="checkbox-row">
            <input
              data-testid={testids.applyHalfday}
              type="checkbox"
              checked={halfDay}
              onChange={(e) => {
                setHalfDay(e.target.checked);
                clearValidation();
              }}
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
          onChange={(e) => {
            setReason(e.target.value);
            clearValidation();
          }}
        />

        {validation && (
          <div
            className={validation.ok ? "success-banner" : "error-banner"}
            data-testid={testids.applyValidationResult}
            data-validation-ok={validation.ok ? "true" : "false"}
          >
            {validation.ok ? (
              <div>
                Request is valid. It uses{" "}
                <span data-testid={testids.applyValidationDays}>{validation.days}</span> working
                day(s).
              </div>
            ) : (
              validation.errors.map((error, index) => (
                <div
                  key={`${error.code}-${index}`}
                  data-testid={testids.applyValidationError}
                  data-error-code={error.code}
                  data-error-field={error.field}
                  data-error-context={JSON.stringify(error.context || {})}
                >
                  {error.message}
                </div>
              ))
            )}
          </div>
        )}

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

        <button
          data-testid={testids.applyValidate}
          type="button"
          disabled={validating || submitting}
          onClick={onValidate}
        >
          {validating ? "Checking…" : "Check request"}
        </button>
        <button data-testid={testids.applySubmit} type="submit" disabled={submitting || validating}>
          {submitting ? "Submitting…" : "Submit request"}
        </button>
      </form>
    </div>
  );
}
