/**
 * Every element the browser agent touches carries one of these data-testid
 * values. This file is the single source of truth for that contract - the
 * Playwright tools in agent/browser.py reference the same strings, so the
 * two sides can never silently drift apart.
 */

export const testids = {
  loginEmail: "login-email",
  loginPassword: "login-password",
  loginSubmit: "login-submit",
  loginError: "login-error",

  navDashboard: "nav-dashboard",
  navApply: "nav-apply",
  navMyLeaves: "nav-myleaves",
  navApprovals: "nav-approvals",
  navLogout: "nav-logout",
  navUserName: "nav-user-name",
  navUserEmail: "nav-user-email",
  navUserRole: "nav-user-role",

  applyType: "apply-type",
  applyStart: "apply-start",
  applyEnd: "apply-end",
  applyHalfday: "apply-halfday",
  applyReason: "apply-reason",
  applyValidate: "apply-validate",
  applyValidationResult: "apply-validation-result",
  applyValidationDays: "apply-validation-days",
  applyValidationError: "apply-validation-error",
  applySubmit: "apply-submit",
  applyError: "apply-error",
  applySuccess: "apply-success",

  balanceRow: (code: string) => `balance-row-${code}`,
  balanceAvailable: (code: string) => `balance-available-${code}`,

  leaveRow: (id: number) => `leave-row-${id}`,
  leaveStatus: (id: number) => `leave-status-${id}`,
  leaveCancel: (id: number) => `leave-cancel-${id}`,
  cancelConfirm: "cancel-confirm",
  cancelDialog: "cancel-dialog",
  cancelSuccess: "cancel-success",
  cancelError: "cancel-error",

  approvalRow: (id: number) => `approval-row-${id}`,
  approvalApprove: (id: number) => `approval-approve-${id}`,
  approvalReject: (id: number) => `approval-reject-${id}`,
  approvalNote: (id: number) => `approval-note-${id}`,
  approvalSuccess: "approval-success",
  approvalError: "approval-error",
  approvalStatusFilter: "approval-status-filter",
  approvalEmpty: "approval-empty",
  approvalStatus: (id: number) => `approval-status-${id}`,

  holidayList: "holiday-list",
  holidayRow: (day: string) => `holiday-row-${day}`,
  holidayEmpty: "holiday-empty",
  holidayLoading: "holiday-loading",
} as const;
