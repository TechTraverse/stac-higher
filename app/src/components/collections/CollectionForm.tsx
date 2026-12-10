import { useState, useCallback, useMemo } from "react";
import { useForm, useFieldArray } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { useStore } from "@nanostores/react";
import { $builtInCatalog } from "@/stores/catalogStore";
import {
  useCreateCollection,
  useUpdateCollection,
} from "@/lib/query/collections";
import {
  collectionFormSchema,
  type CollectionFormData,
} from "@/lib/stac-api/schemas";
import type { StacCollection } from "@/lib/stac-api/types";
import { LocalTimeHint } from "@/components/shared/LocalTimeHint";
import { datetimeLocalToRfc3339, rfc3339ToDatetimeLocal } from "@/lib/datetime-local";
import { getCollection } from "@/lib/stac-api/collections";
import { mergeCollectionEdit } from "@/lib/stac-api/collectionEdit";
import { stripProxyDecoration } from "@/lib/stac-api/proxyDecoration";
import { panelProperties, type PanelSchema, type RegistryEntry } from "@/lib/stac-api/itemEdit";
import { useQueryClient } from "@tanstack/react-query";
import { useExtensions } from "@/lib/extensions/queries";
import { extensionSchemaKey, panelSchemaInfo } from "@/lib/extensions/panel-schema";
import type { PreparedExtensionSchema } from "@/lib/extensions/ref-resolve";
import { AppShell } from "@/components/layout/AppShell";
import { JsonViewer } from "@stac-higher/shared";
import { BboxInput } from "@stac-higher/shared";
import { StacMap } from "@stac-higher/shared";
import { ExtentLayer } from "@stac-higher/shared";
import { bboxToLngLatBounds } from "@/lib/map/bbox";
import type { MapMouseEvent } from "react-map-gl/maplibre";
import { Button } from "@stac-higher/shared";
import { Input } from "@stac-higher/shared";
import { Textarea } from "@stac-higher/shared";
import { Label } from "@stac-higher/shared";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@stac-higher/shared";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@stac-higher/shared";
import { Separator } from "@/components/ui/separator";
import { Badge } from "@stac-higher/shared";
import { ExtensionPicker } from "@/components/extensions/ExtensionPicker";
import { ExtensionFields } from "@/components/extensions/ExtensionFields";
import { ArrowLeft, Plus, Trash2, Save, X } from "lucide-react";
import { toast } from "sonner";

const COMMON_LICENSES = [
  "proprietary",
  "CC-BY-4.0",
  "CC-BY-SA-4.0",
  "CC0-1.0",
  "Apache-2.0",
  "MIT",
  "other",
];

const PROVIDER_ROLES = ["licensor", "producer", "processor", "host"] as const;

/** What decides which of a panel's fields are the extension's own (see `panelProperties`). */
export interface SummaryOptions {
  registry?: RegistryEntry[];
  /** The loaded schema of an extension, when cached (its keys allow-list the panel). */
  schema?: (url: string) => PanelSchema | undefined;
  /** The summaries the collection already stored (none for a new collection). */
  stored?: Record<string, unknown>;
  /** The keys a panel was seeded with (it only owns those). */
  seeded?: (url: string) => Set<string> | undefined;
}

export function formToStacCollection(
  data: CollectionFormData,
  stacVersion = "1.0.0",
  opts: SummaryOptions = {},
): StacCollection {
  const assets: Record<string, { href: string; type?: string; title?: string; description?: string; roles?: string[] }> = {};
  data.assets?.forEach(({ key, asset }) => {
    assets[key] = asset;
  });

  // Merge extension_properties (keyed by schema URL) into summaries, keeping
  // only the fields each extension owns: the panel also reports schema-envelope
  // keys and blank defaults nobody typed (#258).
  const extSummaries: Record<string, unknown> = {};
  Object.entries(data.extension_properties ?? {}).forEach(([url, props]) => {
    if (props && typeof props === "object") {
      Object.assign(
        extSummaries,
        panelProperties(url, props, {
          registry: opts.registry,
          schema: opts.schema?.(url),
          stored: opts.stored,
          seeded: opts.seeded?.(url),
        }),
      );
    }
  });

  return {
    type: "Collection",
    stac_version: stacVersion,
    id: data.id,
    title: data.title || undefined,
    description: data.description,
    license: data.license,
    extent: {
      spatial: { bbox: [data.spatial_bbox] },
      temporal: {
        interval: [
          [
            datetimeLocalToRfc3339(data.temporal_start),
            datetimeLocalToRfc3339(data.temporal_end),
          ],
        ],
      },
    },
    keywords: data.keywords?.filter(Boolean) || undefined,
    providers: data.providers?.filter((p) => p.name) || undefined,
    links: data.links ?? [],
    assets: Object.keys(assets).length > 0 ? assets : undefined,
    stac_extensions: data.stac_extensions?.length ? data.stac_extensions : undefined,
    summaries: Object.keys(extSummaries).length > 0 ? extSummaries : undefined,
  };
}

/**
 * The document as the form saw it when it opened, built through the same
 * schema parse and conversion as a submit, so an untouched field compares
 * equal to what the submit produces (the baseline of `mergeCollectionEdit`).
 */
export function loadedAsForm(collection: StacCollection, opts: SummaryOptions = {}): StacCollection {
  const form = stacCollectionToForm(collection);
  const parsed = collectionFormSchema.safeParse(form);
  return formToStacCollection(
    parsed.success ? (parsed.data as CollectionFormData) : form,
    collection.stac_version,
    opts,
  );
}

/**
 * The sidebar's JSON: what a save would send (#124). Same schema parse and
 * summary filter as the submit; on an edit, merged into the document as
 * loaded, so it shows the keys the save keeps (`cube:dimensions`,
 * `item_assets`, ...). The save itself merges into a fresh re-read instead,
 * so a publish that lands while the form is open can still change it.
 */
export function buildPreview(
  values: CollectionFormData,
  existing: StacCollection | undefined,
  opts: SummaryOptions,
): StacCollection {
  const parsed = collectionFormSchema.safeParse(values);
  const edited = formToStacCollection(
    parsed.success ? (parsed.data as CollectionFormData) : values,
    existing?.stac_version,
    opts,
  );
  if (!existing) return edited;
  return mergeCollectionEdit({ loaded: loadedAsForm(existing, opts), edited, latest: existing });
}

export function stacCollectionToForm(collection: StacCollection): CollectionFormData {
  const bbox = collection.extent?.spatial?.bbox?.[0] ?? [0, 0, 0, 0];
  const interval = collection.extent?.temporal?.interval?.[0] ?? [null, null];

  return {
    id: collection.id,
    title: collection.title ?? "",
    description: collection.description,
    license: collection.license,
    spatial_bbox: bbox,
    temporal_start: rfc3339ToDatetimeLocal(interval[0]),
    temporal_end: rfc3339ToDatetimeLocal(interval[1]),
    keywords: collection.keywords ?? [],
    providers: collection.providers?.map((p) => ({
      name: p.name,
      description: p.description ?? "",
      roles: p.roles ?? [],
      url: p.url ?? "",
    })) ?? [],
    assets: collection.assets
      ? Object.entries(collection.assets).map(([key, asset]) => ({
          key,
          asset,
        }))
      : [],
    links: collection.links ?? [],
    stac_extensions: collection.stac_extensions ?? [],
    // Seed each extension schema URL with the collection summaries so RJSF
    // can display the correct values (it renders only keys defined in the schema)
    extension_properties: Object.fromEntries(
      (collection.stac_extensions ?? []).map((url) => [url, collection.summaries ?? {}]),
    ),
  };
}

interface CollectionFormInnerProps {
  existingCollection?: StacCollection;
}

/**
 * Copy noun. This form only ever writes to the built-in catalog (UI-10), so
 * the noun is fixed: a built-in-catalog collection IS a product (ADR 0017 §3).
 * External catalogs are read-only under `/catalogs/[catalogId]/collections`.
 */
const noun = { singular: "product", plural: "Products" };

/** The form without the shell: an edit page mounts it inside its own. */
export function CollectionFormInner({ existingCollection: shownCollection }: CollectionFormInnerProps) {
  // What the login proxy added on read is not the collection's (#259).
  const existingCollection = useMemo(
    () => (shownCollection ? stripProxyDecoration(shownCollection) : undefined),
    [shownCollection],
  );
  const catalog = useStore($builtInCatalog);
  const endpointUrl = catalog?.url ?? "";
  const isEdit = !!existingCollection;

  const createMutation = useCreateCollection(endpointUrl);
  const updateMutation = useUpdateCollection(endpointUrl);

  const { data: registry } = useExtensions();
  const queryClient = useQueryClient();
  // The panels are seeded with the stored summaries for the extensions the
  // collection had when the form opened; one added later starts empty.
  const seededUrls = new Set(
    Object.keys(existingCollection ? stacCollectionToForm(existingCollection).extension_properties ?? {} : {}),
  );
  const summaryOpts = (): SummaryOptions => ({
    registry,
    schema: (url) =>
      panelSchemaInfo(queryClient.getQueryData<PreparedExtensionSchema>(extensionSchemaKey(url))),
    stored: existingCollection?.summaries,
    seeded: (url) =>
      seededUrls.has(url) ? new Set(Object.keys(existingCollection?.summaries ?? {})) : new Set<string>(),
  });

  const form = useForm<CollectionFormData>({
    resolver: zodResolver(collectionFormSchema) as any,
    defaultValues: existingCollection
      ? stacCollectionToForm(existingCollection)
      : {
          id: "",
          title: "",
          description: "",
          license: "proprietary",
          spatial_bbox: [-180, -90, 180, 90],
          temporal_start: "",
          temporal_end: "",
          keywords: [],
          providers: [],
          assets: [],
          links: [],
        },
  });

  const {
    register,
    handleSubmit,
    watch,
    setValue,
    formState: { errors, isSubmitting },
  } = form;

  const providers = useFieldArray({ control: form.control, name: "providers" });
  const assets = useFieldArray({ control: form.control, name: "assets" });

  const [bboxCorner, setBboxCorner] = useState<[number, number] | null>(null);
  const [bboxDrawing, setBboxDrawing] = useState(false);

  const handleBboxMapClick = useCallback(
    (e: MapMouseEvent) => {
      if (!bboxDrawing) return;
      const lngLat: [number, number] = [e.lngLat.lng, e.lngLat.lat];
      if (!bboxCorner) {
        setBboxCorner(lngLat);
      } else {
        const [minLng, maxLng] =
          bboxCorner[0] < lngLat[0]
            ? [bboxCorner[0], lngLat[0]]
            : [lngLat[0], bboxCorner[0]];
        const [minLat, maxLat] =
          bboxCorner[1] < lngLat[1]
            ? [bboxCorner[1], lngLat[1]]
            : [lngLat[1], bboxCorner[1]];
        setValue("spatial_bbox", [minLng, minLat, maxLng, maxLat]);
        setBboxCorner(null);
        setBboxDrawing(false);
      }
    },
    [bboxDrawing, bboxCorner, setValue],
  );

  const watchAll = watch();
  const previewCollection = buildPreview(watchAll, existingCollection, summaryOpts());

  const onSubmit = async (data: CollectionFormData) => {
    const opts = summaryOpts();
    const collection = formToStacCollection(
      data,
      existingCollection?.stac_version,
      opts,
    );

    if (isEdit) {
      // A full-document PUT: re-read the stored document and merge, so fields
      // the form doesn't own (cube:dimensions, item_assets, a pipeline's
      // asset) survive and a stale form can't roll another writer back (#102).
      let latest: StacCollection;
      try {
        latest = await getCollection(data.id, endpointUrl);
      } catch (err) {
        toast.error(
          `Update failed: could not re-read the ${noun.singular}: ${(err as Error).message}`,
        );
        return;
      }
      const merged = mergeCollectionEdit({
        loaded: loadedAsForm(existingCollection, opts),
        edited: collection,
        latest,
      });
      updateMutation.mutate(
        { collectionId: data.id, data: merged },
        {
          onSuccess: () => {
            toast.success("Collection updated");
            window.location.href = `/collections/${encodeURIComponent(data.id)}`;
          },
          onError: (err) => toast.error(`Update failed: ${err.message}`),
        },
      );
    } else {
      createMutation.mutate(collection, {
        onSuccess: () => {
          toast.success("Collection created");
          window.location.href = `/collections/${encodeURIComponent(data.id)}`;
        },
        onError: (err) => toast.error(`Create failed: ${err.message}`),
      });
    }
  };

  return (
    <>
      <main className="flex-1 p-6 max-w-6xl mx-auto w-full">
        <div className="flex items-center gap-2 mb-4 text-sm text-muted-foreground">
          <a href="/collections" className="hover:text-foreground transition-colors inline-flex items-center gap-1">
            <ArrowLeft className="h-3.5 w-3.5" />
            {noun.plural}
          </a>
          <span>/</span>
          <span className="text-foreground">
            {isEdit ? `Edit ${existingCollection.id}` : `New ${noun.singular}`}
          </span>
        </div>

        <h1 className="mb-6 text-2xl font-bold tracking-tight">
          {isEdit ? `Edit ${noun.singular}` : `Create ${noun.singular}`}
        </h1>

        <div className="grid gap-6 lg:grid-cols-[1fr_400px]">
          <form onSubmit={handleSubmit(onSubmit)} noValidate className="space-y-6">
            <Card>
              <CardHeader>
                <CardTitle className="text-base">Basic Information</CardTitle>
              </CardHeader>
              <CardContent className="space-y-4">
                <div className="space-y-2">
                  <Label htmlFor="id">Collection ID</Label>
                  <Input
                    id="id"
                    {...register("id")}
                    disabled={isEdit}
                    placeholder="my-collection"
                  />
                  {errors.id && (
                    <p className="text-xs text-destructive">{errors.id.message}</p>
                  )}
                </div>
                <div className="space-y-2">
                  <Label htmlFor="title">Title</Label>
                  <Input
                    id="title"
                    {...register("title")}
                    placeholder="My Collection"
                  />
                </div>
                <div className="space-y-2">
                  <Label htmlFor="description">Description</Label>
                  <Textarea
                    id="description"
                    {...register("description")}
                    placeholder="A detailed description of this collection..."
                    rows={4}
                  />
                  {errors.description && (
                    <p className="text-xs text-destructive">
                      {errors.description.message}
                    </p>
                  )}
                </div>
                <div className="space-y-2">
                  <Label>License</Label>
                  <Select
                    value={watchAll.license}
                    onValueChange={(v) => setValue("license", v)}
                  >
                    <SelectTrigger>
                      <SelectValue placeholder="Select license" />
                    </SelectTrigger>
                    <SelectContent>
                      {COMMON_LICENSES.map((l) => (
                        <SelectItem key={l} value={l}>
                          {l}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                  {errors.license && (
                    <p className="text-xs text-destructive">
                      {errors.license.message}
                    </p>
                  )}
                </div>
              </CardContent>
            </Card>

            <Card>
              <CardHeader className="flex-row items-center justify-between space-y-0">
                <CardTitle className="text-base">Spatial Extent</CardTitle>
                <Button
                  type="button"
                  variant={bboxDrawing ? "default" : "outline"}
                  size="sm"
                  onClick={() => {
                    setBboxDrawing(!bboxDrawing);
                    setBboxCorner(null);
                  }}
                >
                  {bboxDrawing ? "Cancel Draw" : "Draw on Map"}
                </Button>
              </CardHeader>
              <CardContent className="space-y-3">
                <div className="h-[250px] rounded-lg overflow-hidden border border-border relative">
                  {bboxDrawing && (
                    <div className="absolute bottom-2 left-2 z-10 bg-background/90 backdrop-blur rounded-md border border-border px-3 py-1.5 text-xs text-muted-foreground">
                      {!bboxCorner
                        ? "Click first corner of bounding box"
                        : "Click opposite corner to finish"}
                    </div>
                  )}
                  <StacMap
                    initialBounds={bboxToLngLatBounds(watchAll.spatial_bbox)}
                    onClick={handleBboxMapClick}
                  >
                    <ExtentLayer bbox={watchAll.spatial_bbox} />
                  </StacMap>
                </div>
                <BboxInput
                  value={watchAll.spatial_bbox}
                  onChange={(bbox) => setValue("spatial_bbox", bbox)}
                />
                {errors.spatial_bbox && (
                  <p className="text-xs text-destructive mt-2">
                    {errors.spatial_bbox.message}
                  </p>
                )}
              </CardContent>
            </Card>

            <Card>
              <CardHeader>
                <CardTitle className="text-base">Temporal Extent</CardTitle>
              </CardHeader>
              <CardContent className="space-y-4">
                <div className="grid grid-cols-2 gap-4">
                  <div className="space-y-2">
                    <Label htmlFor="temporal_start">Start Date (UTC)</Label>
                    <Input
                      id="temporal_start"
                      type="datetime-local"
                      {...register("temporal_start")}
                    />
                    <LocalTimeHint value={watchAll.temporal_start} />
                    {errors.temporal_start && (
                      <p className="text-xs text-destructive">
                        {errors.temporal_start.message}
                      </p>
                    )}
                  </div>
                  <div className="space-y-2">
                    <Label htmlFor="temporal_end">End Date (UTC)</Label>
                    <Input
                      id="temporal_end"
                      type="datetime-local"
                      {...register("temporal_end")}
                    />
                    <LocalTimeHint value={watchAll.temporal_end} />
                    {errors.temporal_end && (
                      <p className="text-xs text-destructive">
                        {errors.temporal_end.message}
                      </p>
                    )}
                    <p className="text-xs text-muted-foreground">
                      Times are UTC. Leave blank for ongoing collections
                    </p>
                  </div>
                </div>
              </CardContent>
            </Card>

            <Card>
              <CardHeader className="flex-row items-center justify-between space-y-0">
                <CardTitle className="text-base">Providers</CardTitle>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={() =>
                    providers.append({ name: "", description: "", roles: [], url: "" })
                  }
                >
                  <Plus className="h-3.5 w-3.5 mr-1" />
                  Add
                </Button>
              </CardHeader>
              <CardContent className="space-y-4">
                {providers.fields.length === 0 && (
                  <p className="text-sm text-muted-foreground">No providers added.</p>
                )}
                {providers.fields.map((field, index) => (
                  <div key={field.id} className="space-y-3 p-3 rounded-lg border border-border">
                    <div className="flex items-center justify-between">
                      <Label className="text-xs font-medium">
                        Provider {index + 1}
                      </Label>
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon"
                        className="h-7 w-7"
                        onClick={() => providers.remove(index)}
                        aria-label="Remove provider"
                      >
                        <Trash2 className="h-3.5 w-3.5 text-destructive" />
                      </Button>
                    </div>
                    <div className="grid grid-cols-2 gap-3">
                      <div className="space-y-1">
                        <Label className="text-xs">Name</Label>
                        <Input
                          {...register(`providers.${index}.name`)}
                          placeholder="Organization name"
                        />
                      </div>
                      <div className="space-y-1">
                        <Label className="text-xs">URL</Label>
                        <Input
                          {...register(`providers.${index}.url`)}
                          placeholder="https://..."
                        />
                      </div>
                    </div>
                    <div className="space-y-1">
                      <Label className="text-xs">Roles</Label>
                      <div className="flex gap-2 flex-wrap">
                        {PROVIDER_ROLES.map((role) => {
                          const currentRoles = watchAll.providers?.[index]?.roles ?? [];
                          const checked = currentRoles.includes(role);
                          return (
                            <label key={role} className="flex items-center gap-1.5 text-xs cursor-pointer">
                              <input
                                type="checkbox"
                                checked={checked}
                                onChange={(e) => {
                                  const next = e.target.checked
                                    ? [...currentRoles, role]
                                    : currentRoles.filter((r) => r !== role);
                                  setValue(`providers.${index}.roles`, next);
                                }}
                                className="rounded"
                              />
                              {role}
                            </label>
                          );
                        })}
                      </div>
                    </div>
                  </div>
                ))}
              </CardContent>
            </Card>

            <Card>
              <CardHeader className="flex-row items-center justify-between space-y-0">
                <CardTitle className="text-base">Assets</CardTitle>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={() =>
                    assets.append({
                      key: "",
                      asset: { href: "", type: "", title: "", roles: [] },
                    })
                  }
                >
                  <Plus className="h-3.5 w-3.5 mr-1" />
                  Add
                </Button>
              </CardHeader>
              <CardContent className="space-y-4">
                {assets.fields.length === 0 && (
                  <p className="text-sm text-muted-foreground">No assets added.</p>
                )}
                {assets.fields.map((field, index) => (
                  <div key={field.id} className="space-y-3 p-3 rounded-lg border border-border">
                    <div className="flex items-center justify-between">
                      <Label className="text-xs font-medium">
                        Asset {index + 1}
                      </Label>
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon"
                        className="h-7 w-7"
                        onClick={() => assets.remove(index)}
                        aria-label="Remove asset"
                      >
                        <Trash2 className="h-3.5 w-3.5 text-destructive" />
                      </Button>
                    </div>
                    <div className="grid grid-cols-2 gap-3">
                      <div className="space-y-1">
                        <Label className="text-xs">Key</Label>
                        <Input
                          {...register(`assets.${index}.key`)}
                          placeholder="thumbnail"
                        />
                      </div>
                      <div className="space-y-1">
                        <Label className="text-xs">Title</Label>
                        <Input
                          {...register(`assets.${index}.asset.title`)}
                          placeholder="Asset title"
                        />
                      </div>
                    </div>
                    <div className="space-y-1">
                      <Label className="text-xs">URL</Label>
                      <Input
                        {...register(`assets.${index}.asset.href`)}
                        placeholder="https://..."
                      />
                    </div>
                    <div className="space-y-1">
                      <Label className="text-xs">Media Type</Label>
                      <Input
                        {...register(`assets.${index}.asset.type`)}
                        placeholder="image/png"
                      />
                    </div>
                  </div>
                ))}
              </CardContent>
            </Card>

            <Card>
              <CardHeader>
                <CardTitle className="text-base">Extensions</CardTitle>
              </CardHeader>
              <CardContent className="space-y-3">
                <ExtensionPicker
                  value={watchAll.stac_extensions ?? []}
                  onChange={(urls) => setValue("stac_extensions", urls)}
                />
                {(watchAll.stac_extensions ?? []).length > 0 && (
                  <div className="flex flex-wrap gap-2">
                    {(watchAll.stac_extensions ?? []).map((url) => (
                      <Badge
                        key={url}
                        variant="secondary"
                        className="text-xs font-mono max-w-xs truncate gap-1 pr-1"
                      >
                        <span className="truncate">{url}</span>
                        <button
                          type="button"
                          onClick={() =>
                            setValue(
                              "stac_extensions",
                              (watchAll.stac_extensions ?? []).filter(
                                (u) => u !== url,
                              ),
                            )
                          }
                          className="ml-0.5 shrink-0 rounded-full hover:bg-muted-foreground/20"
                          aria-label="Remove extension"
                        >
                          <X className="h-3 w-3" />
                        </button>
                      </Badge>
                    ))}
                  </div>
                )}
              </CardContent>
            </Card>

            {(watchAll.stac_extensions ?? []).length > 0 && (
              <ExtensionFields
                schemaUrls={watchAll.stac_extensions ?? []}
                value={watchAll.extension_properties ?? {}}
                onChange={(data) => setValue("extension_properties", data)}
              />
            )}

            <div className="flex items-center gap-3">
              <Button type="submit" disabled={isSubmitting}>
                <Save className="h-4 w-4 mr-1.5" />
                {isSubmitting
                  ? "Saving..."
                  : isEdit
                    ? "Update Collection"
                    : `Create ${noun.singular}`}
              </Button>
              <a href="/collections">
                <Button type="button" variant="outline">
                  Cancel
                </Button>
              </a>
            </div>
          </form>

          <div className="hidden lg:block">
            <div className="sticky top-20">
              <JsonViewer data={previewCollection} title="JSON Preview" defaultOpen />
            </div>
          </div>
        </div>
      </main>
    </>
  );
}

export function CollectionFormPage({
  existingCollection,
}: {
  existingCollection?: StacCollection;
}) {
  return (
    <AppShell>
      <CollectionFormInner existingCollection={existingCollection} />
    </AppShell>
  );
}
