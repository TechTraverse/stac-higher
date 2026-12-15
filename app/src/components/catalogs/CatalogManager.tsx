import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useStore } from "@nanostores/react";
import {
  $catalogs,
  addCatalog,
  updateCatalog,
  removeCatalog,
  type StacCatalog,
} from "@/stores/catalogStore";
import {
  isLoginRequired,
  isProxyNotRegistered,
  PROXY_NOT_REGISTERED_MESSAGE,
  PROXY_SIGN_IN_MESSAGE,
} from "@/lib/stac-api/client";
import { toastSignInRequired } from "@/components/auth/signInToast";
import { browseCollectionsPath } from "@/lib/browse/paths";
import { AppShell } from "@/components/layout/AppShell";
import { useAuthMe } from "@/lib/query/auth";
import { CatalogForm } from "./CatalogForm";
import { ProxyCatalogsCard } from "./ProxyCatalogsCard";
import { StacIndexImportDialog } from "./StacIndexImportDialog";
import { registerCatalogsForProxy } from "./proxyRegistration";
import { Button } from "@stac-higher/shared";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@stac-higher/shared";
import { Badge } from "@stac-higher/shared";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
  DialogFooter,
} from "@/components/ui/dialog";
import {
  Plus,
  Pencil,
  Trash2,
  CheckCircle2,
  XCircle,
  Loader2,
  Globe,
  Download,
} from "lucide-react";
import { toast } from "sonner";

function CatalogCard({
  catalog,
  onEdit,
  onDelete,
}: {
  catalog: StacCatalog;
  onEdit: () => void;
  onDelete: () => void;
}) {
  const [testing, setTesting] = useState(false);
  const [status, setStatus] = useState<"idle" | "ok" | "error">("idle");

  const testConnection = async () => {
    setTesting(true);
    setStatus("idle");
    try {
      const testUrl = catalog.url.replace(/\/+$/, "") + "/";
      const fetchUrl = catalog.proxy ? "/api/proxy" : testUrl;
      const fetchOptions: RequestInit = catalog.proxy
        ? {
            headers: { "X-Proxy-Target": testUrl },
          }
        : {};
      const res = await fetch(fetchUrl, fetchOptions);
      if (res.ok) {
        setStatus("ok");
        toast.success(`Connected to ${catalog.name}`);
      } else if (catalog.proxy && isLoginRequired(res)) {
        setStatus("error");
        toastSignInRequired(PROXY_SIGN_IN_MESSAGE);
      } else if (catalog.proxy && (await isProxyNotRegistered(res))) {
        setStatus("error");
        toast.error(PROXY_NOT_REGISTERED_MESSAGE);
      } else {
        setStatus("error");
        toast.error(`Failed: ${res.status} ${res.statusText}`);
      }
    } catch (err) {
      setStatus("error");
      toast.error(`Cannot reach ${catalog.url}`);
    }
    setTesting(false);
  };

  return (
    <Card
      className={catalog.builtIn ? "border-primary" : ""}
      data-testid={`catalog-card-${catalog.id}`}
    >
      <CardHeader className="pb-3">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2">
            <CardTitle className="text-base">{catalog.name}</CardTitle>
            {catalog.builtIn && <Badge variant="default">Platform</Badge>}
            {catalog.proxy && <Badge variant="secondary">Proxied</Badge>}
          </div>
          {!catalog.builtIn && (
            <div className="flex items-center gap-1">
              <Button variant="ghost" size="icon" onClick={onEdit} aria-label="Edit catalog">
                <Pencil className="h-4 w-4" />
              </Button>
              <Button variant="ghost" size="icon" onClick={onDelete} aria-label="Delete catalog">
                <Trash2 className="h-4 w-4 text-destructive" />
              </Button>
            </div>
          )}
        </div>
        <CardDescription className="font-mono text-xs">
          {catalog.url}
        </CardDescription>
      </CardHeader>
      <CardContent>
        <div className="flex items-center gap-2">
          {/* UI-10: there is no global "active catalog" any more. The
              built-in catalog IS the product surface; every other catalog is
              browsed read-only under its own route. */}
          <a
            href={
              catalog.builtIn ? "/collections" : browseCollectionsPath(catalog)
            }
          >
            <Button variant="outline" size="sm">
              {catalog.builtIn ? "Open products" : "Browse"}
            </Button>
          </a>
          <Button variant="outline" size="sm" onClick={testConnection} disabled={testing}>
            {testing ? (
              <Loader2 className="h-3.5 w-3.5 mr-1.5 animate-spin" />
            ) : status === "ok" ? (
              <CheckCircle2 className="h-3.5 w-3.5 mr-1.5 text-success" />
            ) : status === "error" ? (
              <XCircle className="h-3.5 w-3.5 mr-1.5 text-destructive" />
            ) : null}
            Test Connection
          </Button>
        </div>
      </CardContent>
    </Card>
  );
}

function CatalogManagerInner() {
  const catalogs = useStore($catalogs);
  const queryClient = useQueryClient();
  const { data: me } = useAuthMe();
  const identity = me?.authenticated ? me.identity : null;
  const canAct =
    identity?.roles.some((r) => r === "operator" || r === "admin") ?? false;
  const [formOpen, setFormOpen] = useState(false);
  const [importOpen, setImportOpen] = useState(false);
  const [editing, setEditing] = useState<StacCatalog | undefined>();
  const [deleteTarget, setDeleteTarget] = useState<StacCatalog | null>(null);

  const handleAdd = (data: { name: string; url: string; proxy: boolean }) => {
    addCatalog({ ...data, isDefault: catalogs.length === 0 });
    toast.success(`Added catalog: ${data.name}`);
    if (data.proxy) void registerCatalogsForProxy(queryClient, [data]);
  };

  const handleEdit = (data: { name: string; url: string; proxy: boolean }) => {
    if (!editing) return;
    updateCatalog(editing.id, data);
    toast.success(`Updated catalog: ${data.name}`);
    // Every save with the proxy on, not only a change: a catalog saved in the
    // browser before #265 gets registered by an operator re-saving it. A
    // catalog that is already registered costs one list read and no toast.
    if (data.proxy) void registerCatalogsForProxy(queryClient, [data]);
    setEditing(undefined);
  };

  const handleDelete = () => {
    if (!deleteTarget) return;
    removeCatalog(deleteTarget.id);
    toast.success(`Removed catalog: ${deleteTarget.name}`);
    setDeleteTarget(null);
  };

  return (
    <>
      <main className="flex-1 p-6 max-w-4xl mx-auto w-full">
        <div className="flex items-center justify-between mb-6">
          <div>
            <h1 className="text-2xl font-bold">Catalogs</h1>
            <p className="text-sm text-muted-foreground mt-1">
              The platform catalog plus any external STAC APIs you browse
            </p>
          </div>
          <div className="flex items-center gap-2">
            {/* No CatalogSelector here since UI-10: the list IS the picker,
                and each card carries its own Browse link. */}
            <Button variant="outline" onClick={() => setImportOpen(true)}>
              <Download className="h-4 w-4 mr-1.5" />
              Import from StacIndex
            </Button>
            <Button onClick={() => setFormOpen(true)}>
              <Plus className="h-4 w-4 mr-1.5" />
              Add Catalog
            </Button>
          </div>
        </div>

        {catalogs.length === 0 ? (
          <Card className="border-dashed">
            <CardContent className="flex flex-col items-center justify-center py-12 text-center">
              <Globe className="h-12 w-12 text-muted-foreground mb-4" />
              <h3 className="text-lg font-medium mb-2">No catalogs configured</h3>
              <p className="text-sm text-muted-foreground mb-4 max-w-sm">
                Add a STAC catalog to get started browsing and managing your
                spatiotemporal data.
              </p>
              <div className="flex items-center gap-2">
                <Button variant="outline" onClick={() => setImportOpen(true)}>
                  <Download className="h-4 w-4 mr-1.5" />
                  Import from StacIndex
                </Button>
                <Button onClick={() => setFormOpen(true)}>
                  <Plus className="h-4 w-4 mr-1.5" />
                  Add Your First Catalog
                </Button>
              </div>
            </CardContent>
          </Card>
        ) : (
          <div className="grid gap-4">
            {catalogs.map((cat) => (
              <CatalogCard
                key={cat.id}
                catalog={cat}
                onEdit={() => {
                  setEditing(cat);
                }}
                onDelete={() => setDeleteTarget(cat)}
              />
            ))}
          </div>
        )}

        {identity && (
          <div className="mt-8">
            <ProxyCatalogsCard canAct={canAct} />
          </div>
        )}

        <CatalogForm
          open={formOpen}
          onOpenChange={setFormOpen}
          onSubmit={handleAdd}
        />

        <StacIndexImportDialog
          open={importOpen}
          onOpenChange={setImportOpen}
        />

        {editing && (
          <CatalogForm
            open={!!editing}
            onOpenChange={(open) => !open && setEditing(undefined)}
            onSubmit={handleEdit}
            initial={editing}
          />
        )}

        <Dialog open={!!deleteTarget} onOpenChange={(open) => !open && setDeleteTarget(null)}>
          <DialogContent>
            <DialogHeader>
              <DialogTitle>Delete Catalog</DialogTitle>
              <DialogDescription>
                Are you sure you want to remove "{deleteTarget?.name}"? This action
                cannot be undone.
              </DialogDescription>
            </DialogHeader>
            <DialogFooter>
              <Button variant="outline" onClick={() => setDeleteTarget(null)}>
                Cancel
              </Button>
              <Button variant="destructive" onClick={handleDelete}>
                Delete
              </Button>
            </DialogFooter>
          </DialogContent>
        </Dialog>
      </main>
    </>
  );
}

export function CatalogManagerPage() {
  return (
    <AppShell>
      <CatalogManagerInner />
    </AppShell>
  );
}
