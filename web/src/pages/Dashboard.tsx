import { useEffect, useState } from "react";
import { api } from "../api";
import type { BalanceOut, HolidayOut, LeaveRequestOut } from "../types";
import { testids } from "../testids";
import { formatDateRange } from "../dates";

export default function Dashboard() {
  const [balances, setBalances] = useState<BalanceOut[] | null>(null);
  const [upcoming, setUpcoming] = useState<LeaveRequestOut[] | null>(null);
  const [holidays, setHolidays] = useState<HolidayOut[] | null>(null);

  useEffect(() => {
    api.balances().then(setBalances);
    api.leaves().then((rows) => {
      const today = new Date().toISOString().slice(0, 10);
      setUpcoming(
        rows
          .filter((r) => r.status !== "cancelled" && r.status !== "rejected" && r.end_date >= today)
          .sort((a, b) => a.start_date.localeCompare(b.start_date))
      );
    });
    api.holidays().then(setHolidays);
  }, []);

  return (
    <div>
      <h2>Your balances</h2>
      <div className="balance-grid">
        {balances?.map((b) => (
          <div className="balance-card" key={b.code} data-testid={testids.balanceRow(b.code)}>
            <div className="balance-name">{b.name}</div>
            <div className="balance-available" data-testid={testids.balanceAvailable(b.code)}>
              {b.uncapped ? "Uncapped" : `${b.available}`}
            </div>
            {!b.uncapped && (
              <div className="balance-detail">
                {b.used} used · {b.pending} pending · {b.allocated} allocated
              </div>
            )}
          </div>
        ))}
        {balances === null && <div>Loading…</div>}
      </div>

      <h2>Upcoming leave</h2>
      <table className="leave-table">
        <thead>
          <tr>
            <th>Type</th>
            <th>Dates</th>
            <th>Days</th>
            <th>Status</th>
          </tr>
        </thead>
        <tbody>
          {upcoming?.map((r) => (
            <tr
              key={r.id}
              data-testid={testids.leaveRow(r.id)}
              data-start={r.start_date}
              data-end={r.end_date}
            >
              <td>{r.leave_type_name}</td>
              <td>{formatDateRange(r.start_date, r.end_date)}</td>
              <td>{r.days_count}</td>
              <td data-testid={testids.leaveStatus(r.id)}>{r.status}</td>
            </tr>
          ))}
          {upcoming?.length === 0 && (
            <tr>
              <td colSpan={4}>No upcoming leave.</td>
            </tr>
          )}
        </tbody>
      </table>

      <h2>Public holidays</h2>
      <table className="leave-table" data-testid={testids.holidayList}>
        <thead>
          <tr>
            <th>Date</th>
            <th>Holiday</th>
          </tr>
        </thead>
        <tbody>
          {holidays?.map((holiday) => (
            <tr key={holiday.day} data-testid={testids.holidayRow(holiday.day)}>
              <td>{holiday.day}</td>
              <td>{holiday.name}</td>
            </tr>
          ))}
          {holidays?.length === 0 && (
            <tr data-testid={testids.holidayEmpty}>
              <td colSpan={2}>No public holidays are configured.</td>
            </tr>
          )}
          {holidays === null && (
            <tr data-testid={testids.holidayLoading}>
              <td colSpan={2}>Loading…</td>
            </tr>
          )}
        </tbody>
      </table>
    </div>
  );
}
