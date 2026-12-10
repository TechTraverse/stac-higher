import type { ReactNode } from "react";
import { exactTimeTitle, formatUtc, type TimePrecision } from "@shared/lib/time-display";

interface TimestampProps {
  /** An RFC 3339 instant (or a date), as stored. */
  value: string | null | undefined;
  /** Default `second`. */
  precision?: TimePrecision;
  /**
   * Shown instead of the UTC reading (e.g. a relative "5m ago"); the tooltip
   * still carries the exact time with its zone.
   */
  children?: ReactNode;
  /** Text for an empty or unparseable value. Default: the stored value or "N/A". */
  fallback?: ReactNode;
  className?: string;
}

/**
 * A read-only time: UTC with an explicit `UTC` label, the stored string and the
 * local reading in the tooltip (#268). The one way the app displays a time.
 */
export function Timestamp({ value, precision, children, fallback, className }: TimestampProps) {
  const utc = formatUtc(value, precision);
  if (!utc) return <span className={className}>{children ?? fallback ?? (value || "N/A")}</span>;
  return (
    <time dateTime={value ?? undefined} title={exactTimeTitle(value)} className={className}>
      {children ?? utc}
    </time>
  );
}
