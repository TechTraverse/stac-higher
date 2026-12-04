import { formatLocalReading } from "@/lib/datetime-local";

/**
 * Beneath a UTC `datetime-local` input: the same instant in the browser's
 * local time and zone. Shared by the collection and item edit forms (#263).
 * Renders an empty line (keeps layout steady) when the value is empty or
 * not yet a complete date and time.
 */
export function LocalTimeHint({ value }: { value: string | null | undefined }) {
  const reading = formatLocalReading(value);
  return (
    <p className="min-h-4 text-xs text-muted-foreground" data-testid="local-time-hint">
      {reading ? `Local: ${reading}` : ""}
    </p>
  );
}
