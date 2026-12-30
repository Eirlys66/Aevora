import type { ReadingInvitation } from "../../api/readingInvitations";

export type LedgerDirection = "all" | "received" | "sent";

export interface InvitationCounts {
  all: number;
  pending: number;
  later: number;
  accepted: number;
  declined: number;
}

export const EMPTY_COUNTS: InvitationCounts = {
  all: 0,
  pending: 0,
  later: 0,
  accepted: 0,
  declined: 0,
};

export const PAGE_SIZE = 100;

export function mergeUniqueInvitations(
  existing: ReadingInvitation[],
  incoming: ReadingInvitation[],
): ReadingInvitation[] {
  const seen = new Set(existing.map((it) => it.id));
  const out = [...existing];
  for (const it of incoming) {
    if (!seen.has(it.id)) {
      seen.add(it.id);
      out.push(it);
    }
  }
  return out;
}

export function groupInvitationsByMonth(
  items: ReadingInvitation[],
): Array<{ label: string; rows: ReadingInvitation[] }> {
  const out: Array<{ label: string; rows: ReadingInvitation[] }> = [];
  const seen = new Map<string, ReadingInvitation[]>();
  for (const inv of items) {
    const label = inv.year_month || "未知月份";
    let bucket = seen.get(label);
    if (!bucket) {
      bucket = [];
      seen.set(label, bucket);
      out.push({ label, rows: bucket });
    }
    bucket.push(inv);
  }
  return out;
}
