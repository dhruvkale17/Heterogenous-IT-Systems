/**
 * Display formatting for dates.
 *
 * ISO (`YYYY-MM-DD`) remains the machine format everywhere - it is what the
 * API returns, what the date inputs use, and what the rows expose via
 * `data-start` / `data-end` for the browser agent to read. These helpers are
 * for human eyes only, so changing how a date *looks* can never break how a
 * tool *reads* it.
 */

const MONTHS = [
  "January", "February", "March", "April", "May", "June",
  "July", "August", "September", "October", "November", "December",
];

function parts(iso: string): { d: number; m: number; y: number } | null {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso ?? "");
  if (!match) return null;
  return { y: Number(match[1]), m: Number(match[2]) - 1, d: Number(match[3]) };
}

/** "2026-08-13" -> "13 August 2026" */
export function formatDate(iso: string): string {
  const p = parts(iso);
  if (!p) return iso;
  return `${p.d} ${MONTHS[p.m]} ${p.y}`;
}

/**
 * "2026-08-10", "2026-08-12" -> "10 – 12 August 2026"
 * Repeated month/year are collapsed so a range stays readable at a glance.
 */
export function formatDateRange(startIso: string, endIso: string): string {
  if (startIso === endIso) return formatDate(startIso);
  const a = parts(startIso);
  const b = parts(endIso);
  if (!a || !b) return `${formatDate(startIso)} – ${formatDate(endIso)}`;
  if (a.y === b.y && a.m === b.m) return `${a.d} – ${b.d} ${MONTHS[b.m]} ${b.y}`;
  if (a.y === b.y) return `${a.d} ${MONTHS[a.m]} – ${b.d} ${MONTHS[b.m]} ${b.y}`;
  return `${formatDate(startIso)} – ${formatDate(endIso)}`;
}
