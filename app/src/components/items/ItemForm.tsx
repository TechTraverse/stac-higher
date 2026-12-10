import { useEffect, useMemo, useRef, useState } from "react";
import { useForm, useFieldArray, Controller } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { useStore } from "@nanostores/react";
import { $builtInCatalog } from "@/stores/catalogStore";
import { useCreateItem, useUpdateItem } from "@/lib/query/items";
import { itemFormSchema, type ItemFormData } from "@/lib/stac-api/schemas";
import type { StacItem } from "@/lib/stac-api/types";
import { geometryToBbox } from "@/lib/map/bbox";
import { getItem } from "@/lib/stac-api/items";
import { useQueryClient } from "@tanstack/react-query";
import { useExtensions } from "@/lib/extensions/queries";
import {
  extensionSchemaKey,
  panelSchemaInfo,
} from "@/lib/extensions/panel-schema";
import type { PreparedExtensionSchema } from "@/lib/extensions/ref-resolve";
import {
  encodePropertyValue,
  extensionOwnedProperties,
  extensionPrefix,
  isExtensionProperty,
  reconcileExtensions,
  claimSchemaKeys,
  mergeItemEdit,
  panelProperties,
  type PanelSchema,
  type RegistryEntry,
} from "@/lib/stac-api/itemEdit";
import { stripProxyDecoration } from "@/lib/stac-api/proxyDecoration";
import { datetimeLocalToRfc3339, rfc3339ToDatetimeLocal } from "@/lib/datetime-local";
import { LocalTimeHint } from "@/components/shared/LocalTimeHint";
import { AppShell } from "@/components/layout/AppShell";
import { ItemGeometryEditor } from "./ItemGeometryEditor";
import { AssetUpload } from "./AssetUpload";
import { JsonViewer } from "@stac-higher/shared";
import { Button } from "@stac-higher/shared";
import { Input } from "@stac-higher/shared";
import { Label } from "@stac-higher/shared";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@stac-higher/shared";
import { Badge } from "@stac-higher/shared";
import { ExtensionPicker } from "@/components/extensions/ExtensionPicker";
import { ExtensionFields } from "@/components/extensions/ExtensionFields";
import { Plus, Trash2, Save, X } from "lucide-react";
import { toast } from "sonner";

export function formToStacItem(
  data: ItemFormData,
  collectionId: string,
  stacVersion = "1.0.0",
  opts: {
    registry?: RegistryEntry[];
    /** The loaded schema of an extension, when cached (its keys allow-list the panel). */
    schema?: (url: string) => PanelSchema | undefined;
    /** The properties the item already stored (none for a new item). */
    stored?: Record<string, unknown>;
    /** The keys a panel was seeded with (it only owns those, see `panelProperties`). */
    seeded?: (url: string) => Set<string> | undefined;
  } = {},
): StacItem {
  const assets: Record<string, { href: string; type?: string; title?: string; description?: string; roles?: string[] }> = {};
  data.assets?.forEach(({ key, asset }) => {
    // An empty optional input means "not set", not an empty string.
    const clean = { ...asset };
    for (const field of ["type", "title", "description"] as const) {
      if (clean[field] === "") delete clean[field];
    }
    assets[key] = clean;
  });

  const additionalProps: Record<string, unknown> = {};
  data.properties?.forEach(({ key, value }) => {
    if (key) {
      try {
        additionalProps[key] = JSON.parse(value);
      } catch {
        additionalProps[key] = value;
      }
    }
  });

  // Merge extension_properties (keyed by schema URL) into item properties
  const extProps: Record<string, unknown> = {};
  // Only extensions still on the item: removing one moves its values to the generic list (see reconcileExtensions).
  (data.stac_extensions ?? []).forEach((url) => {
    const props = data.extension_properties?.[url];
    if (props && typeof props === "object") {
      Object.assign(extProps, panelProperties(url, props, {
        registry: opts.registry,
        schema: opts.schema?.(url),
        stored: opts.stored,
        seeded: opts.seeded?.(url),
      }));
    }
  });

  const bbox = data.geometry ? geometryToBbox(data.geometry) : undefined;

  return {
    type: "Feature",
    stac_version: stacVersion,
    id: data.id,
    geometry: data.geometry,
    bbox: bbox ?? undefined,
    properties: {
      datetime: data.datetime ? datetimeLocalToRfc3339(data.datetime) : null,
      ...additionalProps,
      ...extProps,
    },
    links: [],
    assets,
    collection: collectionId,
    stac_extensions: data.stac_extensions?.length ? data.stac_extensions : undefined,
  };
}

/**
 * The item as the form sees it on open: the baseline of `mergeItemEdit`. Goes
 * through the same schema parse and conversion as a submit.
 */
export function loadedAsForm(item: StacItem, collectionId: string): StacItem {
  const form = stacItemToForm(item);
  const parsed = itemFormSchema.safeParse(form);
  return formToStacItem(
    parsed.success ? (parsed.data as ItemFormData) : form,
    collectionId,
    item.stac_version,
    { stored: item.properties },
  );
}

export function stacItemToForm(item: StacItem): ItemFormData {
  const { datetime, start_datetime, end_datetime: _end, ...rest } = item.properties;

  // Stored instant -> the input's UTC value. The form has no inputs
  // for start/end_datetime: they are not listed below and the edit merge keeps
  // them as stored. An item with no `datetime` shows its start so the required
  // field is filled; saving without touching it keeps `datetime` null.
  const stored = datetime ?? start_datetime;
  const dtValue = stored ? rfc3339ToDatetimeLocal(String(stored)) : "";

  const extensions = item.stac_extensions ?? [];
  // Properties an extension claims live in its panel, not the generic list, so
  // each value has exactly one editor and the user's edit is the one saved.
  const properties = Object.entries(rest)
    .filter(([key]) => !key.startsWith("_") && !isExtensionProperty(extensions, key))
    .map(([key, value]) => ({
      key,
      value: encodePropertyValue(value),
    }));

  return {
    id: item.id,
    datetime: dtValue,
    geometry: item.geometry,
    properties,
    assets: Object.entries(item.assets).map(([key, asset]) => ({
      key,
      asset,
    })),
    stac_extensions: item.stac_extensions ?? [],
    // Seed each extension panel with only that extension's own properties
    // (RJSF renders the keys its schema defines and passes the rest through).
    // A URL whose prefix is not known yet (a registered extension, until the
    // registry loads) gets no panel here; `reconcileExtensions` seeds it later.
    extension_properties: Object.fromEntries(
      extensions
        .filter((url) => extensionPrefix(url) !== null)
        .map((url) => [url, extensionOwnedProperties(url, item.properties)]),
    ),
  };
}

interface ItemFormInnerProps {
  collectionId: string;
  existingItem?: StacItem;
}

/** The form without the shell: an edit page mounts it inside its own. */
export function ItemFormInner({ collectionId, existingItem: shownItem }: ItemFormInnerProps) {
  // What the login proxy added on read is not the item's (#259): the form
  // neither shows it nor saves it.
  const existingItem = useMemo(
    () => (shownItem ? stripProxyDecoration(shownItem) : undefined),
    [shownItem],
  );
  const catalog = useStore($builtInCatalog);
  const endpointUrl = catalog?.url ?? "";
  const isEdit = !!existingItem;

  const createMutation = useCreateItem(endpointUrl, collectionId);
  const updateMutation = useUpdateItem(endpointUrl, collectionId);

  // The baseline of the save merge, fixed when the form opens: a background
  // refetch of the item must not change it under the user's edits.
  const [loaded] = useState(() =>
    existingItem ? loadedAsForm(existingItem, collectionId) : null,
  );

  const form = useForm<ItemFormData>({
    resolver: zodResolver(itemFormSchema) as any,
    defaultValues: existingItem
      ? stacItemToForm(existingItem)
      : {
          id: "",
          datetime: rfc3339ToDatetimeLocal(new Date().toISOString()).slice(0, 16),
          geometry: null,
          properties: [],
          assets: [],
        },
  });

  const {
    register,
    handleSubmit,
    watch,
    setValue,
    getValues,
    control,
    formState: { errors, isSubmitting },
  } = form;

  const properties = useFieldArray({ control, name: "properties" });
  const assets = useFieldArray({ control, name: "assets" });

  // Property rows are validated by Zod with no input of their own to hang the
  // message on, so list them (an invisible failure makes Update do nothing).
  const propertyErrors = (
    Array.isArray(errors.properties)
      ? errors.properties.flatMap((row, i) =>
          row
            ? [row.key?.message, row.value?.message]
                .filter(Boolean)
                .map((m) => `Property ${i + 1}: ${m}`)
            : [],
        )
      : []
  ).concat(errors.properties?.message ? [errors.properties.message] : []);

  const { data: registry } = useExtensions();
  const registryRef = useRef(registry);
  registryRef.current = registry;
  const queryClient = useQueryClient();
  /** The panel's cached schema (set once its panel has loaded it). */
  const schemaOf = (url: string) =>
    panelSchemaInfo(queryClient.getQueryData<PreparedExtensionSchema>(extensionSchemaKey(url)));
  const buildOpts = {
    get registry() {
      return registryRef.current;
    },
    schema: schemaOf,
    stored: existingItem?.properties,
    seeded: (url: string) => seededRef.current[url] ?? new Set<string>(),
  };

  // The keys each panel was seeded with: a panel owns (and may overwrite) only
  // those, so a schema default it shows for anything else never beats the
  // item's stored value.
  const seededRef = useRef<Record<string, Set<string>>>(
    Object.fromEntries(
      Object.entries(
        (existingItem ? stacItemToForm(existingItem).extension_properties : {}) ?? {},
      ).map(([url, props]) => [url, new Set(Object.keys(props ?? {}))]),
    ),
  );
  const recordSeeds = (
    before: Record<string, Record<string, unknown>>,
    after: Record<string, Record<string, unknown>>,
  ) => {
    for (const url of Object.keys(after)) {
      if (!(url in before)) seededRef.current[url] = new Set(Object.keys(after[url] ?? {}));
    }
    for (const url of Object.keys(seededRef.current)) {
      if (!(url in after)) delete seededRef.current[url];
    }
  };

  /** A panel's schema loaded: it now owns every key the schema defines. */
  const claimFor = (url: string) => {
    const info = schemaOf(url);
    if (!info) return;
    const next = claimSchemaKeys({
      url,
      schema: info,
      properties: getValues("properties") ?? [],
      extensionProperties: getValues("extension_properties") ?? {},
    });
    if (!next.claimed.length) return;
    seededRef.current[url] = new Set([...(seededRef.current[url] ?? []), ...next.claimed]);
    properties.replace(next.properties);
    setValue("extension_properties", next.extensionProperties);
  };

  /** Re-home properties for a new extension list (see `reconcileExtensions`). */
  const applyExtensions = (urls: string[], previous: string[]) => {
    const next = reconcileExtensions({
      urls,
      previous,
      properties: getValues("properties") ?? [],
      extensionProperties: getValues("extension_properties") ?? {},
      registry: registryRef.current,
      schema: schemaOf,
      stored: existingItem?.properties,
    });
    recordSeeds(getValues("extension_properties") ?? {}, next.extensionProperties);
    setValue("stac_extensions", urls);
    properties.replace(next.properties);
    setValue("extension_properties", next.extensionProperties);
  };
  const changeExtensions = (urls: string[]) =>
    applyExtensions(urls, getValues("stac_extensions") ?? []);

  // Registered extensions have no known prefix until the registry loads; seed
  // their panels then (panels that already exist are left alone).
  useEffect(() => {
    if (!registry) return;
    const urls = getValues("stac_extensions") ?? [];
    if (urls.length) applyExtensions(urls, urls);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [registry]);

  const watchAll = watch();
  const formItem = formToStacItem(
    watchAll,
    collectionId,
    existingItem?.stac_version,
    buildOpts,
  );
  // An edit previews the same merge the save sends, so an untouched value
  // (a time with a fraction or an offset, which the form's datetime-local
  // value cannot hold) shows as stored (#268).
  const previewItem =
    existingItem && loaded
      ? mergeItemEdit({ loaded, edited: formItem, latest: existingItem })
      : formItem;

  const onSubmit = async (data: ItemFormData) => {
    const item = formToStacItem(data, collectionId, existingItem?.stac_version, buildOpts);

    if (existingItem) {
      // A full-document PUT: re-read the stored item and merge, so links, a
      // time range and properties the form never showed survive (#229).
      let latest: StacItem;
      try {
        latest = await getItem(collectionId, data.id, endpointUrl);
      } catch (err) {
        toast.error(`Update failed: could not re-read the item: ${(err as Error).message}`);
        return;
      }
      const merged = mergeItemEdit({
        loaded: loaded!,
        edited: item,
        latest,
      });
      updateMutation.mutate(
        { itemId: data.id, data: merged },
        {
          onSuccess: () => {
            toast.success("Item updated");
            window.location.href = `/collections/${encodeURIComponent(collectionId)}/items/${encodeURIComponent(data.id)}`;
          },
          onError: (err) => toast.error(`Update failed: ${err.message}`),
        },
      );
    } else {
      createMutation.mutate(item, {
        onSuccess: () => {
          toast.success("Item created");
          window.location.href = `/collections/${encodeURIComponent(collectionId)}/items/${encodeURIComponent(data.id)}`;
        },
        onError: (err) => toast.error(`Create failed: ${err.message}`),
      });
    }
  };

  return (
    <>
      <main className="flex-1 p-6 max-w-6xl mx-auto w-full">
        <div className="flex items-center gap-2 mb-4 text-sm text-muted-foreground">
          <a href="/collections" className="hover:text-foreground transition-colors">
            Products
          </a>
          <span>/</span>
          <a
            href={`/collections/${encodeURIComponent(collectionId)}`}
            className="hover:text-foreground transition-colors"
          >
            {collectionId}
          </a>
          <span>/</span>
          <a
            href={`/collections/${encodeURIComponent(collectionId)}/items`}
            className="hover:text-foreground transition-colors"
          >
            Items
          </a>
          <span>/</span>
          <span className="text-foreground">
            {isEdit ? `Edit ${existingItem.id}` : "New Item"}
          </span>
        </div>

        <h1 className="text-2xl font-bold mb-6">
          {isEdit ? "Edit Item" : "Create Item"}
        </h1>

        <div className="grid gap-6 lg:grid-cols-[1fr_400px]">
          <form noValidate onSubmit={handleSubmit(onSubmit)} className="space-y-6">
            <Card>
              <CardHeader>
                <CardTitle className="text-base">Basic Information</CardTitle>
              </CardHeader>
              <CardContent className="space-y-4">
                <div className="space-y-2">
                  <Label htmlFor="item-id">Item ID</Label>
                  <Input
                    id="item-id"
                    {...register("id")}
                    disabled={isEdit}
                    placeholder="my-item-001"
                  />
                  {errors.id && (
                    <p className="text-xs text-destructive">{errors.id.message}</p>
                  )}
                </div>
                <div className="space-y-2">
                  <Label htmlFor="item-datetime">Datetime (UTC)</Label>
                  <Input
                    id="item-datetime"
                    type="datetime-local"
                    {...register("datetime")}
                  />
                  <LocalTimeHint value={watch("datetime")} />
                  {errors.datetime && (
                    <p className="text-xs text-destructive">
                      {errors.datetime.message}
                    </p>
                  )}
                </div>
                <div className="text-xs text-muted-foreground">
                  Collection:{" "}
                  <span className="font-mono">{collectionId}</span>
                </div>
              </CardContent>
            </Card>

            <Card>
              <CardHeader>
                <CardTitle className="text-base">Geometry</CardTitle>
              </CardHeader>
              <CardContent>
                <Controller
                  control={control}
                  name="geometry"
                  render={({ field }) => (
                    <ItemGeometryEditor
                      value={field.value}
                      onChange={field.onChange}
                    />
                  )}
                />
              </CardContent>
            </Card>

            <Card>
              <CardHeader className="flex-row items-center justify-between space-y-0">
                <CardTitle className="text-base">Properties</CardTitle>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={() => properties.append({ key: "", value: "" })}
                >
                  <Plus className="h-3.5 w-3.5 mr-1" />
                  Add
                </Button>
              </CardHeader>
              <CardContent className="space-y-3">
                {propertyErrors.map((message, i) => (
                  <p key={i} className="text-xs text-destructive" role="alert">
                    {message}
                  </p>
                ))}
                {properties.fields.length === 0 && (
                  <p className="text-sm text-muted-foreground">
                    No additional properties. Datetime is already included.
                  </p>
                )}
                {properties.fields.map((field, index) => (
                  <div key={field.id} className="flex items-start gap-2">
                    <div className="flex-1 space-y-1">
                      <Input
                        {...register(`properties.${index}.key`)}
                        placeholder="Property name"
                        className="text-xs"
                      />
                    </div>
                    <div className="flex-1 space-y-1">
                      <Input
                        {...register(`properties.${index}.value`)}
                        placeholder="Value"
                        className="text-xs"
                      />
                    </div>
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon"
                      className="h-9 w-9 shrink-0"
                      onClick={() => properties.remove(index)}
                      aria-label="Remove property"
                    >
                      <Trash2 className="h-3.5 w-3.5 text-destructive" />
                    </Button>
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
                          placeholder="data"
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
                      <div className="flex items-center justify-between">
                        <Label className="text-xs">URL</Label>
                        <AssetUpload
                          collection={collectionId}
                          itemId={watchAll.id ?? ""}
                          onUploaded={({ href, filename, contentType }) => {
                            setValue(`assets.${index}.asset.href`, href, {
                              shouldValidate: true,
                              shouldDirty: true,
                            });
                            if (!watch(`assets.${index}.asset.type`) && contentType) {
                              setValue(`assets.${index}.asset.type`, contentType);
                            }
                            if (!watch(`assets.${index}.key`)) {
                              setValue(`assets.${index}.key`, filename, {
                                shouldValidate: true,
                                shouldDirty: true,
                              });
                            }
                          }}
                        />
                      </div>
                      <Input
                        {...register(`assets.${index}.asset.href`)}
                        placeholder="https://... or upload a file"
                      />
                    </div>
                    <div className="space-y-1">
                      <Label className="text-xs">Media Type</Label>
                      <Input
                        {...register(`assets.${index}.asset.type`)}
                        placeholder="image/tiff"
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
                  onChange={changeExtensions}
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
                            changeExtensions(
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
                onSchema={claimFor}
              />
            )}

            <div className="flex items-center gap-3">
              <Button type="submit" disabled={isSubmitting}>
                <Save className="h-4 w-4 mr-1.5" />
                {isSubmitting
                  ? "Saving..."
                  : isEdit
                    ? "Update Item"
                    : "Create Item"}
              </Button>
              <a href={`/collections/${encodeURIComponent(collectionId)}/items`}>
                <Button type="button" variant="outline">
                  Cancel
                </Button>
              </a>
            </div>
          </form>

          <div className="hidden lg:block">
            <div className="sticky top-20">
              <JsonViewer data={previewItem} title="JSON Preview" defaultOpen />
            </div>
          </div>
        </div>
      </main>
    </>
  );
}

export function ItemFormPage({
  collectionId,
  existingItem,
}: {
  collectionId: string;
  existingItem?: StacItem;
}) {
  return (
    <AppShell>
      <ItemFormInner collectionId={collectionId} existingItem={existingItem} />
    </AppShell>
  );
}
