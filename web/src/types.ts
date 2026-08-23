export type Role = "employee" | "manager";
export type LeaveStatus = "pending" | "approved" | "rejected" | "cancelled";

export interface UserOut {
  id: number;
  email: string;
  full_name: string;
  role: Role;
}

export interface BalanceOut {
  code: string;
  name: string;
  allocated: number;
  used: number;
  pending: number;
  available: number;
  uncapped: boolean;
}

export interface LeaveRequestOut {
  id: number;
  leave_type: string;
  leave_type_name: string;
  start_date: string;
  end_date: string;
  half_day: boolean;
  days_count: number;
  reason: string | null;
  status: LeaveStatus;
  employee_name?: string | null;
  decision_note?: string | null;
}

export interface HolidayOut {
  day: string;
  name: string;
}

export interface LeaveTypeOut {
  code: string;
  name: string;
  requires_reason: boolean;
  allows_half_day: boolean;
}

export interface ApiErrorDetail {
  code: string;
  field: string;
  message: string;
  context?: Record<string, unknown>;
}

export interface LeaveValidationOut {
  ok: boolean;
  errors: ApiErrorDetail[];
  days: number;
}

export class ApiError extends Error {
  errors: ApiErrorDetail[];
  status: number;
  constructor(status: number, errors: ApiErrorDetail[]) {
    super(errors.map((e) => e.message).join(" "));
    this.status = status;
    this.errors = errors;
  }
}
