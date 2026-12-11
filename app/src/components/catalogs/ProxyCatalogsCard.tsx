/**
 * /catalogs: the catalogs the server proxy may reach (#309). Unlike the list
 * above it (this browser's localStorage), this one is held on the server
 * (#265) and shared by everyone. Signed-in users see it; operators and admins
 * remove rows (the guard and the route enforce that regardless).
 */
import { useState } from "react";
import {
  Button,
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
  EmptyState,
  ErrorState,
  LoadingState,
  Timestamp,
} from "@stac-higher/shared";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Server, Trash2 } from "lucide-react";
import { toast } from "sonner";
import { ProxyCatalogApiError } from "@/lib/proxy/api";
import { REGISTRY_CACHE_TTL_MS } from "@/lib/proxy/constants";
import { targetInCatalog } from "@/lib/proxy/match"; // client-safe; not catalog-url.ts
import { useDeleteProxyCatalog, useProxyCatalogs } from "@/lib/proxy/queries";
import type { ProxyCatalog } from "@/lib/proxy/types";

/** Other registrations that still cover `c` after it is removed. */
function stillCoveredBy(c: ProxyCatalog, all: ProxyCatalog[]): ProxyCatalog[] {
  let url: URL;
  try {
    url = new URL(c.url);
  } catch {
    return [];
  }
  return all.filter((o) => o.id !== c.id && targetInCatalog(url, o.url));
}

const label = (c: ProxyCatalog) => c.name ?? c.url;

export function ProxyCatalogsCard({ canAct }: { canAct: boolean }) {
  const { data: catalogs, isLoading, isError, error, refetch } = useProxyCatalogs();
  const del = useDeleteProxyCatalog();
  const [target, setTarget] = useState<ProxyCatalog | null>(null);

  const covered = target ? stillCoveredBy(target, catalogs ?? []) : [];

  const confirm = () => {
    if (!target) return;
    const removing = target;
    del.mutate(removing.id, {
      onSuccess: () =>
        toast.success(`Removed ${label(removing)} from the server proxy`),
      onError: (err) => {
        if (err instanceof ProxyCatalogApiError && err.status === 404) {
          toast.info(`${label(removing)} was already removed`);
        } else {
          toast.error(`Remove failed: ${err.message}`);
        }
      },
    });
    setTarget(null);
  };

  return (
    <Card data-testid="proxy-catalogs-card">
      <CardHeader className="pb-3">
        <CardTitle className="flex items-center gap-2 text-lg">
          <Server className="h-5 w-5" />
          Server proxy catalogs
        </CardTitle>
        <CardDescription>
          Catalogs anyone signed in can browse with "Proxy through server" on.
          This list is kept on the server and shared by everyone; the list above
          is only in this browser.
        </CardDescription>
      </CardHeader>
      <CardContent>
        {isLoading ? (
          <LoadingState message="Loading server proxy catalogs…" />
        ) : isError ? (
          <ErrorState
            message={
              error instanceof Error ? error.message : "Failed to load catalogs"
            }
            onRetry={() => refetch()}
          />
        ) : !catalogs || catalogs.length === 0 ? (
          <EmptyState
            icon={Server}
            title="No catalogs registered for the server proxy"
            description={
              'An operator registers one by saving a catalog with "Proxy through server" on.'
            }
          />
        ) : (
          <ul className="space-y-2">
            {catalogs.map((c) => (
              <li
                key={c.id}
                data-testid={`proxy-catalog-row-${c.id}`}
                className="flex items-center justify-between gap-3 rounded-md border border-border p-3"
              >
                <div className="min-w-0">
                  <p className="text-sm font-medium">{label(c)}</p>
                  {c.name && (
                    <p className="break-all font-mono text-xs text-muted-foreground">
                      {c.url}
                    </p>
                  )}
                  <p className="text-xs text-muted-foreground">
                    Registered{" "}
                    <Timestamp value={c.created_at} precision="minute" />
                  </p>
                </div>
                {canAct && (
                  <Button
                    variant="ghost"
                    size="sm"
                    className="shrink-0 text-destructive"
                    aria-label={`Remove ${c.url} from the server proxy`}
                    onClick={() => setTarget(c)}
                  >
                    <Trash2 className="h-4 w-4" />
                  </Button>
                )}
              </li>
            ))}
          </ul>
        )}
      </CardContent>

      <Dialog
        open={target !== null}
        onOpenChange={(open) => {
          if (!open) setTarget(null);
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Remove from the server proxy?</DialogTitle>
            <DialogDescription>
              {target
                ? `The server proxy will stop reaching ${target.url} for everyone. Anyone browsing it with "Proxy through server" on will see "not allowed for the server proxy" until an operator registers it again; saving a catalog with that setting on registers it again. Catalogs saved in browsers are not changed. This server stops at once, any other within ${REGISTRY_CACHE_TTL_MS / 1000} seconds.`
                : ""}
            </DialogDescription>
          </DialogHeader>
          {target && covered.length > 0 && (
            <p
              data-testid="proxy-catalog-still-covered"
              className="text-sm text-muted-foreground"
            >
              {`${target.url} stays reachable through ${covered.map((o) => o.url).join(", ")}, which is also registered.`}
            </p>
          )}
          <DialogFooter>
            <Button variant="outline" onClick={() => setTarget(null)}>
              Cancel
            </Button>
            <Button
              variant="destructive"
              disabled={del.isPending}
              onClick={confirm}
            >
              Remove
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </Card>
  );
}
