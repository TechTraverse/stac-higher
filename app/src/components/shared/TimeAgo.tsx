import { Timestamp } from "@stac-higher/shared";
import { timeAgo } from "@/components/monitoring/shared";

/**
 * A relative time ("5m ago"); hovering shows the exact time with its zone
 * (UTC, plus the local reading) per the one display convention (#268).
 */
export function TimeAgo({ value }: { value: string | null | undefined }) {
  return <Timestamp value={value}>{timeAgo(value)}</Timestamp>;
}
