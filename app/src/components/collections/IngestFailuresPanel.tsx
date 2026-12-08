/**
 * #75: an ingest association's files that ran out of retries, and the two
 * ways out — Retry (back into the pipeline with a fresh budget) and Dismiss
 * (park as `abandoned`: nothing retries it, no alert counts it; it comes
 * back only if its source bytes change). Renders nothing while the
 * association has no failed and no dismissed files.
 *
 * Retry and dismiss need operator+; a member's click gets the API's 403 as
 * a toast, as Redeliver does on the delivery side.
 */
import { useState } from "react";
import { Badge, Button } from "@stac-higher/shared";
import { Ban, RotateCcw } from "lucide-react";
import { toast } from "sonner";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { useIngestFiles, useMoveIngestFiles } from "@/lib/associations/queries";
import type { IngestFileMove } from "@/lib/associations/ingest-status";
import type {
  IngestFile,
  IngestFileSelection,
  ListableIngestStatus,
} from "@/lib/associations/types";

interface IngestFailuresPanelProps {
  collectionId: string;
  associationId: string;
  /** A disabled association is not polled: the verbs are refused (409). */
  enabled: boolean;
}

const DONE: Record<IngestFileMove, (n: number) => string> = {
  retry: (n) => `${n} file${n === 1 ? "" : "s"} queued for retry`,
  dismiss: (n) => `${n} file${n === 1 ? "" : "s"} dismissed`,
};

export function IngestFailuresPanel({
  collectionId,
  associationId,
  enabled,
}: IngestFailuresPanelProps) {
  const [status, setStatus] = useState<ListableIngestStatus>("failed");
  const [confirmDismiss, setConfirmDismiss] = useState<{
    selection: IngestFileSelection;
    label: string;
  } | null>(null);
  const failed = useIngestFiles(collectionId, associationId, "failed");
  const dismissed = useIngestFiles(collectionId, associationId, "abandoned");
  const move = useMoveIngestFiles(collectionId, associationId);

  const failedTotal = failed.data?.pages[0]?.total ?? 0;
  const dismissedTotal = dismissed.data?.pages[0]?.total ?? 0;
  if (failedTotal === 0 && dismissedTotal === 0) return null;

  const shown = status === "failed" ? failed : dismissed;
  const files = shown.data?.pages.flatMap((p) => p.files) ?? [];
  const busy = move.isPending || !enabled;

  const run = (m: IngestFileMove, selection: IngestFileSelection) => {
    move.mutate(
      { move: m, selection },
      {
        onSuccess: (n) => toast.success(DONE[m](n)),
        onError: (err) => toast.error(err.message),
        onSettled: () => setConfirmDismiss(null),
      },
    );
  };

  return (
    <div className="space-y-2" data-testid="ingest-failures">
      <div className="flex flex-wrap items-center gap-1.5">
        <Button
          variant={status === "failed" ? "secondary" : "ghost"}
          size="sm"
          className="h-6 px-2 text-xs"
          onClick={() => setStatus("failed")}
        >
          {failedTotal} failed
        </Button>
        {dismissedTotal > 0 && (
          <Button
            variant={status === "abandoned" ? "secondary" : "ghost"}
            size="sm"
            className="h-6 px-2 text-xs"
            onClick={() => setStatus("abandoned")}
          >
            {dismissedTotal} dismissed
          </Button>
        )}
        {status === "failed" && failedTotal > 0 && (
          <div className="ml-auto flex items-center gap-1.5">
            <Button
              variant="outline"
              size="sm"
              className="h-6 px-2 text-xs"
              disabled={busy}
              onClick={() => run("retry", { all: true })}
            >
              <RotateCcw className="h-3 w-3 mr-1" />
              Retry all
            </Button>
            <Button
              variant="outline"
              size="sm"
              className="h-6 px-2 text-xs"
              disabled={busy}
              onClick={() =>
                setConfirmDismiss({
                  selection: { all: true },
                  label: `all ${failedTotal} failed file${failedTotal === 1 ? "" : "s"}`,
                })
              }
            >
              <Ban className="h-3 w-3 mr-1" />
              Dismiss all
            </Button>
          </div>
        )}
      </div>
      {!enabled && status === "failed" && (
        <p className="text-xs text-muted-foreground">
          Enable the association to retry or dismiss its files.
        </p>
      )}
      {files.length > 0 && (
        <ul className="divide-y rounded-md border text-sm">
          {files.map((f) => (
            <FileRow
              key={f.id}
              file={f}
              busy={busy}
              onRetry={() => run("retry", { file_ids: [f.id] })}
              onDismiss={() =>
                setConfirmDismiss({ selection: { file_ids: [f.id] }, label: f.source_path })
              }
            />
          ))}
        </ul>
      )}
      {shown.hasNextPage && (
        <Button
          variant="ghost"
          size="sm"
          className="h-6 px-2 text-xs"
          disabled={shown.isFetchingNextPage}
          onClick={() => shown.fetchNextPage()}
        >
          Load more
        </Button>
      )}

      <Dialog
        open={confirmDismiss !== null}
        onOpenChange={(open) => !open && setConfirmDismiss(null)}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Dismiss {confirmDismiss?.label}?</DialogTitle>
            <DialogDescription>
              Dismissed files are not retried and raise no alert. A file comes
              back only if its source bytes change.
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="ghost" onClick={() => setConfirmDismiss(null)}>
              Cancel
            </Button>
            <Button
              variant="destructive"
              disabled={move.isPending}
              onClick={() => confirmDismiss && run("dismiss", confirmDismiss.selection)}
            >
              Dismiss
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

function FileRow({
  file: f,
  busy,
  onRetry,
  onDismiss,
}: {
  file: IngestFile;
  busy: boolean;
  onRetry: () => void;
  onDismiss: () => void;
}) {
  return (
    <li className="px-3 py-1.5 space-y-0.5">
      <div className="flex items-center gap-2">
        <span className="font-mono truncate flex-1" title={f.source_path}>
          {f.source_path}
        </span>
        <Badge variant="outline" className="text-xs" title="Ledger version">
          v{f.version}
        </Badge>
        {f.status === "failed" && (
          <>
            <Button
              variant="outline"
              size="sm"
              className="h-6 px-2 text-xs"
              disabled={busy}
              onClick={onRetry}
            >
              Retry
            </Button>
            <Button
              variant="ghost"
              size="sm"
              className="h-6 px-2 text-xs"
              disabled={busy}
              onClick={onDismiss}
            >
              Dismiss
            </Button>
          </>
        )}
      </div>
      {f.reason && (
        <p className="text-xs text-muted-foreground truncate" title={f.reason}>
          {f.reason}
        </p>
      )}
    </li>
  );
}
