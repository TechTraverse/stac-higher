import { useState } from "react";
import { useStore } from "@nanostores/react";
import { $catalogs, BUILT_IN_CATALOG_ID } from "@/stores/catalogStore";
import { datetimeLocalToRfc3339 } from "@/lib/datetime-local";
import { LocalTimeHint } from "@/components/shared/LocalTimeHint";
import { itemHref } from "@/lib/browse/paths";
import { useCollections } from "@/lib/query/collections";
import { SignInAction } from "@/components/auth/SignInAction";
import { loginHint } from "@/lib/stac-api/login-required";
import { useStacSearch } from "@/lib/query/search";
import type { StacSearchBody } from "@/lib/stac-api/types";
import { AppShell } from "@/components/layout/AppShell";
import { CatalogSelector } from "@/components/catalogs/CatalogSelector";
import { StacMap } from "@stac-higher/shared";
import { FootprintLayer } from "@stac-higher/shared";
import { ItemCard } from "@stac-higher/shared";
import { BboxInput } from "@stac-higher/shared";
import { ErrorState } from "@stac-higher/shared";
import { Button } from "@stac-higher/shared";
import { Input } from "@stac-higher/shared";
import { Textarea } from "@stac-higher/shared";
import { Label } from "@stac-higher/shared";
import { Badge } from "@stac-higher/shared";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@stac-higher/shared";
import { Skeleton } from "@stac-higher/shared";
import { Search, X } from "lucide-react";

function SearchInner() {
  // Search browses ANY catalog, so it owns its selection (UI-10): one island,
  // so local state is enough — and deliberately not persisted, so a search
  // against someone else's catalog can never leak into the product surfaces.
  const catalogs = useStore($catalogs);
  const [catalogId, setCatalogId] = useState(BUILT_IN_CATALOG_ID);
  const catalog =
    catalogs.find((c) => c.id === catalogId) ??
    catalogs.find((c) => c.id === BUILT_IN_CATALOG_ID) ??
    null;
  const endpointUrl = catalog?.url ?? "";
  const { data: collectionsData } = useCollections(endpointUrl);
  const collections = collectionsData?.collections ?? [];

  const [selectedCollections, setSelectedCollections] = useState<string[]>([]);
  const [bbox, setBbox] = useState<number[]>([-180, -90, 180, 90]);
  const [useBbox, setUseBbox] = useState(false);
  const [datetimeStart, setDatetimeStart] = useState("");
  const [datetimeEnd, setDatetimeEnd] = useState("");
  const [cqlFilter, setCqlFilter] = useState("");
  const [useCql, setUseCql] = useState(false);
  const [searchParams, setSearchParams] = useState<StacSearchBody | null>(null);
  const [selectedItemId, setSelectedItemId] = useState<string | undefined>();

  const {
    data: searchData,
    isLoading,
    error,
    refetch,
    hasNextPage,
    isFetchingNextPage,
    fetchNextPage,
  } = useStacSearch(endpointUrl, searchParams);

  const handleSearch = () => {
    const params: StacSearchBody = { limit: 50 };

    if (selectedCollections.length > 0) {
      params.collections = selectedCollections;
    }

    if (useBbox && bbox.length === 4) {
      params.bbox = bbox;
    }

    if (datetimeStart || datetimeEnd) {
      // The inputs hold UTC (same as the edit forms): exact RFC 3339, no zone shift.
      const start = datetimeLocalToRfc3339(datetimeStart) ?? "..";
      const end = datetimeLocalToRfc3339(datetimeEnd) ?? "..";
      params.datetime = `${start}/${end}`;
    }

    if (useCql && cqlFilter.trim()) {
      params.filter = cqlFilter.trim() as unknown as Record<string, unknown>;
      params["filter-lang"] = "cql2-text";
    }

    setSearchParams(params);
  };

  const handleClear = () => {
    setSelectedCollections([]);
    setBbox([-180, -90, 180, 90]);
    setUseBbox(false);
    setDatetimeStart("");
    setDatetimeEnd("");
    setCqlFilter("");
    setUseCql(false);
    setSearchParams(null);
    setSelectedItemId(undefined);
  };

  const toggleCollection = (id: string) => {
    setSelectedCollections((prev) =>
      prev.includes(id) ? prev.filter((c) => c !== id) : [...prev, id],
    );
  };

  const items = searchData?.pages.flatMap((p) => p.features ?? []) ?? [];
  const firstPage = searchData?.pages[0];
  const matched = firstPage?.numberMatched ?? firstPage?.context?.matched;

  // A different catalog has different collection ids, so nothing the user
  // picked or ran against the old one carries over: otherwise the old query
  // re-runs against the new catalog.
  const handleCatalogChange = (id: string) => {
    if (id === catalogId) return;
    setCatalogId(id);
    setSelectedCollections([]);
    setSearchParams(null);
    setSelectedItemId(undefined);
  };

  return (
    <>
      <main className="flex-1 flex flex-col lg:flex-row lg:overflow-hidden lg:min-h-0">
        <div className="w-full lg:w-[380px] shrink-0 lg:border-r border-b lg:border-b-0 border-border lg:overflow-y-auto p-4 space-y-4">
          {/* The CatalogSelector left the app shell in UI-2 — search is
              catalog-context, so the selector renders here, bound to this
              page's own selection (UI-10). */}
          <CatalogSelector value={catalog?.id ?? ""} onChange={handleCatalogChange} />

          <div className="flex items-center justify-between">
            <h2 className="text-lg font-semibold">Search</h2>
            {searchParams && (
              <Button variant="ghost" size="sm" onClick={handleClear}>
                <X className="h-3.5 w-3.5 mr-1" />
                Clear
              </Button>
            )}
          </div>

          <Card>
            <CardHeader className="pb-2">
              <CardTitle className="text-sm">Collections</CardTitle>
            </CardHeader>
            <CardContent>
              {collections.length === 0 ? (
                <p className="text-xs text-muted-foreground">No collections available</p>
              ) : (
                <div className="flex flex-wrap gap-1.5">
                  {collections.map((c) => (
                    <Badge
                      key={c.id}
                      variant={
                        selectedCollections.includes(c.id)
                          ? "default"
                          : "outline"
                      }
                      className="cursor-pointer text-xs"
                      onClick={() => toggleCollection(c.id)}
                    >
                      {c.title || c.id}
                    </Badge>
                  ))}
                </div>
              )}
            </CardContent>
          </Card>

          <Card>
            <CardHeader className="pb-2">
              <CardTitle className="text-sm">Temporal Range</CardTitle>
            </CardHeader>
            <CardContent className="space-y-3">
              <div className="space-y-1">
                <Label htmlFor="search-datetime-start" className="text-xs">
                  Start (UTC)
                </Label>
                <Input
                  id="search-datetime-start"
                  type="datetime-local"
                  value={datetimeStart}
                  onChange={(e) => setDatetimeStart(e.target.value)}
                />
                <LocalTimeHint value={datetimeStart} />
              </div>
              <div className="space-y-1">
                <Label htmlFor="search-datetime-end" className="text-xs">
                  End (UTC)
                </Label>
                <Input
                  id="search-datetime-end"
                  type="datetime-local"
                  value={datetimeEnd}
                  onChange={(e) => setDatetimeEnd(e.target.value)}
                />
                <LocalTimeHint value={datetimeEnd} />
              </div>
            </CardContent>
          </Card>

          <Card>
            <CardHeader className="pb-2">
              <div className="flex items-center justify-between">
                <CardTitle className="text-sm">Spatial Filter (Bbox)</CardTitle>
                <label className="flex items-center gap-1.5 text-xs cursor-pointer">
                  <input
                    type="checkbox"
                    checked={useBbox}
                    onChange={(e) => setUseBbox(e.target.checked)}
                    className="rounded"
                  />
                  Enable
                </label>
              </div>
            </CardHeader>
            {useBbox && (
              <CardContent>
                <BboxInput value={bbox} onChange={setBbox} />
              </CardContent>
            )}
          </Card>

          <Card>
            <CardHeader className="pb-2">
              <div className="flex items-center justify-between">
                <CardTitle className="text-sm">CQL2 Filter</CardTitle>
                <label className="flex items-center gap-1.5 text-xs cursor-pointer">
                  <input
                    type="checkbox"
                    checked={useCql}
                    onChange={(e) => setUseCql(e.target.checked)}
                    className="rounded"
                  />
                  Enable
                </label>
              </div>
            </CardHeader>
            {useCql && (
              <CardContent>
                <Textarea
                  value={cqlFilter}
                  onChange={(e) => setCqlFilter(e.target.value)}
                  placeholder={'e.g. eo:cloud_cover < 20'}
                  rows={3}
                  className="font-mono text-xs"
                />
                <p className="text-[10px] text-muted-foreground mt-1.5">
                  CQL2-Text expression for property filtering
                </p>
              </CardContent>
            )}
          </Card>

          <Button className="w-full" onClick={handleSearch}>
            <Search className="h-4 w-4 mr-1.5" />
            Search
          </Button>

          {searchParams && (
            <div className="space-y-2">
              <div className="flex items-center justify-between">
                <h3 className="text-sm font-medium">
                  Results
                  {matched !== undefined &&
                    ` (${items.length} of ${matched} loaded)`}
                </h3>
              </div>

              {isLoading ? (
                <div className="space-y-2">
                  {Array.from({ length: 3 }).map((_, i) => (
                    <Skeleton key={i} className="h-20" />
                  ))}
                </div>
              ) : error && items.length === 0 ? (
                <ErrorState
                  message={
                    error instanceof Error
                      ? error.message
                      : "Search failed"
                  }
                  hint={loginHint(error)}
                  action={<SignInAction error={error} />}
                  onRetry={() => refetch()}
                />
              ) : items.length === 0 ? (
                <p className="text-sm text-muted-foreground text-center py-4">
                  No items found matching your criteria.
                </p>
              ) : (
                <div className="space-y-2">
                  {items.map((item) => (
                    <div
                      key={item.id}
                      onMouseEnter={() => setSelectedItemId(item.id)}
                      onMouseLeave={() => setSelectedItemId(undefined)}
                    >
                      <ItemCard
                        item={item}
                        collectionId={item.collection ?? "unknown"}
                        href={itemHref(
                          catalog,
                          item.collection ?? "unknown",
                          item.id,
                        )}
                      />
                    </div>
                  ))}
                  {error && (
                    <p role="alert" className="text-xs text-destructive">
                      {error instanceof Error ? error.message : "Loading more results failed"}
                    </p>
                  )}
                  {hasNextPage && (
                    <Button
                      variant="outline"
                      size="sm"
                      className="w-full"
                      disabled={isFetchingNextPage}
                      onClick={() => fetchNextPage()}
                    >
                      {isFetchingNextPage ? "Loading..." : "Load more"}
                    </Button>
                  )}
                </div>
              )}
            </div>
          )}
        </div>

        <div className="h-[400px] lg:h-auto lg:flex-1 relative">
          <StacMap className="h-full w-full">
            {items.length > 0 && (
              <FootprintLayer items={items} selectedId={selectedItemId} />
            )}
          </StacMap>
        </div>
      </main>
    </>
  );
}

export function SearchPageComponent() {
  return (
    <AppShell>
      <SearchInner />
    </AppShell>
  );
}
