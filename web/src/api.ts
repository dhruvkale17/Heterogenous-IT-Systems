import { ApiError } from "./types";
import type {
  BalanceOut,
  HolidayOut,
  LeaveRequestOut,
  LeaveTypeOut,
  LeaveValidationOut,
  UserOut,
} from "./types";

// The browser agent drives this SPA from Playwright, possibly on a different
// origin than the API, so every request must carry cookies explicitly.
const BASE_URL = import.meta.env.VITE_API_URL || "http://localhost:8010";

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${BASE_URL}${path}`, {
    ...init,
    credentials: "include",
    headers: {
      "Content-Type": "application/json",
      ...(init?.headers || {}),
    },
  });

  if (!res.ok) {
    let errors = [{ code: "HTTP_ERROR", field: "", message: `Request failed (${res.status})` }];
    try {
      const body = await res.json();
      if (body?.detail?.errors) errors = body.detail.errors;
      else if (body?.detail) errors = [{ code: "ERROR", field: "", message: String(body.detail) }];
    } catch {
      /* non-JSON error body, keep the default */
    }
    throw new ApiError(res.status, errors);
  }
  if (res.status === 204) return undefined as T;
  return res.json();
}

export const api = {
  login: (email: string, password: string) =>
    request<UserOut>("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ email, password }),
    }),
  logout: () => request<{ ok: boolean }>("/api/auth/logout", { method: "POST" }),
  me: () => request<UserOut>("/api/auth/me"),

  balances: () => request<BalanceOut[]>("/api/balances"),
  leaveTypes: () => request<LeaveTypeOut[]>("/api/leave-types"),
  holidays: () => request<HolidayOut[]>("/api/holidays"),

  leaves: (status?: string) =>
    request<LeaveRequestOut[]>(`/api/leaves${status ? `?status=${status}` : ""}`),
  validateLeave: (payload: {
    leave_type: string;
    start_date: string;
    end_date: string;
    half_day?: boolean;
    reason?: string;
  }) =>
    request<LeaveValidationOut>("/api/leaves/validate", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  applyLeave: (payload: {
    leave_type: string;
    start_date: string;
    end_date: string;
    half_day?: boolean;
    reason?: string;
  }) =>
    request<LeaveRequestOut>("/api/leaves", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  cancelLeave: (id: number) =>
    request<LeaveRequestOut>(`/api/leaves/${id}/cancel`, { method: "POST" }),

  approvalsQueue: (status?: string) =>
    request<LeaveRequestOut[]>(
      `/api/approvals${status ? `?status=${encodeURIComponent(status)}` : ""}`,
    ),
  decide: (id: number, approve: boolean, note?: string) =>
    request<LeaveRequestOut>(`/api/approvals/${id}/decide`, {
      method: "POST",
      body: JSON.stringify({ approve, note }),
    }),
};

export { ApiError };
