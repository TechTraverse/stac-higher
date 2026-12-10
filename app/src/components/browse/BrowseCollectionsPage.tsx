import { useState } from "react";
import { useCollections } from "@/lib/query/collections";
import { AppShell } from "@/components/layout/AppShell";
import { CollectionCard } from "@stac-higher/shared";
import { LoadingState } from "@stac-higher/shared";
import { EmptyState } from "@stac-higher/shared";
import { ErrorState } from "@stac-higher/shared";
import { SignInAction } from "@/components/auth/SignInAction";
import { loginHint } from "@/lib/stac-api/login-required";
import { Input } from "@stac-higher/shared";
import { Layers, Search } from "lucide-react";
import { browseCollectionPath, browseTarget } from "@/lib/browse/paths";
import { BrowseFrame } from "./BrowseFrame";
import type { BrowseRouteProps } from "./types";
import { useBrowseCatalog } from "./useBrowseCatalog";

function BrowseCollectionsInner({ catalogId, src }: BrowseRouteProps) {
  const catalog = useBrowseCatalog(catalogId, src);
  // Links are props: they are built before BrowseFrame can early-return.
  const target = browseTarget(catalog, catalogId, src);
  const endpointUrl = catalog?.url ?? "";
  const { data, isLoading, error, refetch } = useCollections(endpointUrl);
  const [search, setSearch] = useState("");

  const collections = data?.collections ?? [];
  const q = search.toLowerCase();
  const filtered = search
    ? collections.filter(
        (c) =>
          c.id.toLowerCase().includes(q) ||
          (c.title ?? "").toLowerCase().includes(q) ||
          c.description.toLowerCase().includes(q),
      )
    : collections;

  return (
    <BrowseFrame
      catalog={catalog}
      src={src}
      breadcrumb={
        <>
          <a href="/catalogs" className="hover:text-foreground transition-colors">
            Catalogs
          </a>
          <span>/</span>
          <span className="text-foreground">{catalog?.name}</span>
        </>
      }
    >
      <div className="mb-6">
        <h1 className="text-2xl font-bold tracking-tight">Collections</h1>
        <p className="mt-1 text-sm text-muted-foreground">
          {collections.length} collection{collections.length !== 1 ? "s" : ""} in
          this catalog
          {data?.truncated && " (list may be incomplete: paging stopped early)"}
        </p>
      </div>

      {collections.length > 0 && (
        <div className="relative mb-6">
          <Search className="absolute left-3 top-1/2 -translate-y-1/2 h-4 w-4 text-muted-foreground" />
          <Input
            placeholder="Search collections..."
            className="pl-9"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
          />
        </div>
      )}

      {isLoading ? (
        <LoadingState />
      ) : error ? (
        <ErrorState
          message={
            error instanceof Error ? error.message : "Failed to load collections"
          }
          hint={loginHint(error)}
          action={<SignInAction error={error} />}
          onRetry={() => refetch()}
        />
      ) : filtered.length === 0 && search ? (
        <EmptyState
          icon={Search}
          title="No results"
          description={`No collections match "${search}"`}
        />
      ) : filtered.length === 0 ? (
        <EmptyState
          icon={Layers}
          title="No collections"
          description="This catalog does not expose any collections."
        />
      ) : (
        <div className="grid gap-4 md:grid-cols-2 lg:grid-cols-3">
          {filtered.map((collection) => (
            <CollectionCard
              key={collection.id}
              collection={collection}
              href={browseCollectionPath(target, collection.id)}
            />
          ))}
        </div>
      )}
    </BrowseFrame>
  );
}

export function BrowseCollectionsPage(props: BrowseRouteProps) {
  return (
    <AppShell title="Browse catalog">
      <BrowseCollectionsInner {...props} />
    </AppShell>
  );
}
