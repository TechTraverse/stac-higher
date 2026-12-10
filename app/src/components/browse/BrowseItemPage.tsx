import { useStore } from "@nanostores/react";
import { $catalogs } from "@/stores/catalogStore";
import { useItem } from "@/lib/query/items";
import { AppShell } from "@/components/layout/AppShell";
import { ItemDetailView } from "@/components/items/ItemDetailView";
import { ErrorState } from "@stac-higher/shared";
import { SignInAction } from "@/components/auth/SignInAction";
import { loginHint } from "@/lib/stac-api/login-required";
import { Skeleton } from "@stac-higher/shared";
import { Badge } from "@stac-higher/shared";
import {
  browseCollectionPath,
  browseCollectionsPath,
  browseItemsPath,
  browseTarget,
  resolveItemLink,
} from "@/lib/browse/paths";
import { BrowseFrame } from "./BrowseFrame";
import type { BrowseRouteProps } from "./types";
import { useBrowseCatalog } from "./useBrowseCatalog";

function BrowseItemInner({
  catalogId,
  collectionId,
  itemId,
  src,
}: BrowseRouteProps & { collectionId: string; itemId: string }) {
  const catalog = useBrowseCatalog(catalogId, src);
  const catalogs = useStore($catalogs);
  // Links are props: they are built before BrowseFrame can early-return.
  const target = browseTarget(catalog, catalogId, src);
  const endpointUrl = catalog?.url ?? "";
  const { data: item, isLoading, error, refetch } = useItem(
    endpointUrl,
    collectionId,
    itemId,
  );

  const breadcrumb = (
    <>
      <a href="/catalogs" className="hover:text-foreground transition-colors">
        Catalogs
      </a>
      <span>/</span>
      <a
        href={browseCollectionsPath(target)}
        className="hover:text-foreground transition-colors"
      >
        {catalog?.name}
      </a>
      <span>/</span>
      <a
        href={browseCollectionPath(target, collectionId)}
        className="hover:text-foreground transition-colors"
      >
        {collectionId}
      </a>
      <span>/</span>
      <a
        href={browseItemsPath(target, collectionId)}
        className="hover:text-foreground transition-colors"
      >
        Items
      </a>
      <span>/</span>
      <span className="text-foreground">{itemId}</span>
    </>
  );

  return (
    <BrowseFrame catalog={catalog} src={src} breadcrumb={breadcrumb}>
      {isLoading ? (
        <div className="space-y-6">
          <Skeleton className="h-8 w-48" />
          <Skeleton className="h-10 w-80" />
          <Skeleton className="h-32 w-full rounded-lg" />
        </div>
      ) : error || !item ? (
        <ErrorState
          message={error instanceof Error ? error.message : "Item not found"}
          hint={loginHint(error)}
          action={<SignInAction error={error} />}
          onRetry={() => refetch()}
        />
      ) : (
        <>
          <div className="mb-6">
            <h1 className="text-2xl font-bold">{item.id}</h1>
            <div className="flex items-center gap-2 mt-1">
              <Badge variant="outline">
                {item.geometry?.type ?? "No geometry"}
              </Badge>
              <Badge variant="secondary">STAC {item.stac_version}</Badge>
            </div>
          </div>
          <ItemDetailView
            item={item}
            resolveLink={(link) => resolveItemLink(link, catalog, catalogs)}
          />
        </>
      )}
    </BrowseFrame>
  );
}

export function BrowseItemPage(
  props: BrowseRouteProps & { collectionId: string; itemId: string },
) {
  return (
    <AppShell title="Browse catalog">
      <BrowseItemInner {...props} />
    </AppShell>
  );
}
