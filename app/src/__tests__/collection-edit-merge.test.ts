import { describe, it, expect, vi } from "vitest";

// CollectionForm pulls in UI and map modules that don't run in jsdom; only
// its pure conversion functions are under test here.
vi.mock("@/components/layout/AppShell", () => ({
  AppShell: ({ children }: { children: unknown }) => children,
}));
vi.mock("@/components/layout/QueryProvider", () => ({
  QueryProvider: ({ children }: { children: unknown }) => children,
}));
vi.mock("@/components/extensions/ExtensionPicker", () => ({ ExtensionPicker: () => null }));
vi.mock("@/components/extensions/ExtensionFields", () => ({ ExtensionFields: () => null }));
vi.mock("@stac-higher/shared", () => ({
  JsonViewer: () => null,
  BboxInput: () => null,
  StacMap: () => null,
  ExtentLayer: () => null,
}));
vi.mock("@/lib/map/bbox", () => ({ bboxToLngLatBounds: vi.fn() }));
vi.mock("@nanostores/react", () => ({ useStore: vi.fn(() => ({ url: "http://localhost:8082" })) }));
vi.mock("@/stores/catalogStore", () => ({ $builtInCatalog: null }));
vi.mock("@/lib/query/collections", () => ({
  useCreateCollection: vi.fn(() => ({ mutate: vi.fn() })),
  useUpdateCollection: vi.fn(() => ({ mutate: vi.fn() })),
}));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

import {
  buildPreview,
  formToStacCollection,
  loadedAsForm,
  stacCollectionToForm,
} from "@/components/collections/CollectionForm";
import { collectionFormSchema, type CollectionFormData } from "@/lib/stac-api/schemas";
import { mergeCollectionEdit, sameJson } from "@/lib/stac-api/collectionEdit";
import type { StacCollection } from "@/lib/stac-api/types";

const DATACUBE = "https://stac-extensions.github.io/datacube/v2.2.0/schema.json";

function cubeAsset(version: string, times: string[]) {
  return {
    href: "s3://stac-higher-staging/assets/goes-cube/_cube/",
    type: "application/vnd.zarr+icechunk",
    roles: ["data"],
    version,
    "stac_higher:cube_sink_id": "sink-1",
    "stac_higher:time_values": times,
  };
}

/** A cube collection as Z-5's writer leaves it, with extension fields. */
function cubeCollection(): StacCollection {
  return {
    type: "Collection",
    stac_version: "1.1.0",
    stac_extensions: [DATACUBE],
    id: "goes-cube",
    title: "GOES C13 cube",
    description: "Rolling virtual cube",
    license: "proprietary",
    extent: {
      spatial: { bbox: [[-150, -60, -20, 60]] },
      temporal: { interval: [["2026-11-02T00:00:00Z", "2026-11-02T01:00:00Z"]] },
    },
    links: [],
    assets: {
      cube: cubeAsset("SNAP1", ["2026-11-02T00:00:00Z", "2026-11-02T01:00:00Z"]),
      thumbnail: {
        href: "https://example.com/thumb.png",
        type: "image/png",
        title: "Thumbnail",
        roles: ["thumbnail"],
        "file:size": 1234,
      } as never,
    },
    "cube:dimensions": {
      t: { type: "temporal", extent: ["2026-11-02T00:00:00Z", "2026-11-02T01:00:00Z"] },
      x: { type: "spatial", axis: "x", extent: [-5434894, 5434894] },
    },
    item_assets: { data: { type: "application/x-netcdf", roles: ["data"] } },
    renders: { c13: { assets: ["cube"], colormap_name: "greys" } },
  } as StacCollection;
}

/** Open the form on `original`, apply `change` to its values, submit. */
function editThroughForm(
  original: StacCollection,
  change: (form: CollectionFormData) => void,
): StacCollection {
  const form = stacCollectionToForm(original);
  change(form);
  const submitted = collectionFormSchema.parse(form) as CollectionFormData;
  return formToStacCollection(submitted, original.stac_version);
}

describe("mergeCollectionEdit through the collection form (#102)", () => {
  it("editing the title keeps cube:dimensions, item_assets and renders byte for byte", () => {
    const original = cubeCollection();
    const edited = editThroughForm(original, (f) => {
      f.title = "Renamed";
    });

    const saved = mergeCollectionEdit({ loaded: loadedAsForm(original), edited, latest: original });

    expect(saved.title).toBe("Renamed");
    const raw = saved as unknown as Record<string, unknown>;
    const before = original as unknown as Record<string, unknown>;
    expect(JSON.stringify(raw["cube:dimensions"])).toBe(JSON.stringify(before["cube:dimensions"]));
    expect(JSON.stringify(raw.item_assets)).toBe(JSON.stringify(before.item_assets));
    expect(JSON.stringify(raw.renders)).toBe(JSON.stringify(before.renders));
    // Everything else is the stored document, unchanged.
    expect(sameJson({ ...raw, title: before.title }, before)).toBe(true);
  });

  it("a stale form does not roll back the cube asset, its time extent or the Datacube entry", () => {
    const original = cubeCollection();
    const edited = editThroughForm(original, (f) => {
      f.description = "Edited while the cube kept appending";
    });
    // The pipeline published twice while the form sat open.
    const latest = cubeCollection();
    latest.assets!.cube = cubeAsset("SNAP3", ["2026-11-02T00:00:00Z", "2026-11-02T02:00:00Z"]) as never;
    latest.extent.temporal = { interval: [["2026-11-02T00:00:00Z", "2026-11-02T02:00:00Z"]] };
    (latest as unknown as Record<string, unknown>)["cube:dimensions"] = { t: { type: "temporal" } };

    const saved = mergeCollectionEdit({ loaded: loadedAsForm(original), edited, latest });

    expect(saved.description).toBe("Edited while the cube kept appending");
    expect(saved.assets!.cube).toEqual(latest.assets!.cube);
    expect(saved.extent.temporal).toEqual(latest.extent.temporal);
    expect((saved as unknown as Record<string, unknown>)["cube:dimensions"]).toEqual({
      t: { type: "temporal" },
    });
    expect(saved.stac_extensions).toEqual([DATACUBE]);
  });

  it("the form cannot edit or delete a pipeline-owned asset", () => {
    const original = cubeCollection();
    const edited = editThroughForm(original, (f) => {
      f.assets = f.assets!.filter((a) => a.key !== "cube");
    });

    const saved = mergeCollectionEdit({ loaded: loadedAsForm(original), edited, latest: original });

    expect(saved.assets!.cube).toEqual(original.assets!.cube);
  });

  it("an edited asset keeps the fields the form doesn't know", () => {
    const original = cubeCollection();
    const edited = editThroughForm(original, (f) => {
      const thumb = f.assets!.find((a) => a.key === "thumbnail")!;
      thumb.asset.title = "Preview";
      thumb.asset.type = undefined;
    });

    const saved = mergeCollectionEdit({ loaded: loadedAsForm(original), edited, latest: original });

    expect(saved.assets!.thumbnail).toEqual({
      href: "https://example.com/thumb.png",
      title: "Preview",
      roles: ["thumbnail"],
      "file:size": 1234,
    });
  });

  it("a user's change wins over the stored value for the fields the form owns", () => {
    const original = cubeCollection();
    const edited = editThroughForm(original, (f) => {
      f.spatial_bbox = [-140, -50, -30, 50];
      f.keywords = ["goes"];
      f.stac_extensions = [];
      f.assets = f.assets!.filter((a) => a.key !== "thumbnail");
    });
    const latest = cubeCollection();
    latest.extent.temporal = { interval: [["2026-11-02T00:00:00Z", "2026-11-02T02:00:00Z"]] };

    const saved = mergeCollectionEdit({ loaded: loadedAsForm(original), edited, latest });

    expect(saved.extent.spatial).toEqual({ bbox: [[-140, -50, -30, 50]] });
    expect(saved.extent.temporal).toEqual(latest.extent.temporal); // not edited: stored wins
    expect(saved.keywords).toEqual(["goes"]);
    expect(saved.stac_extensions).toBeUndefined();
    expect(Object.keys(saved.assets!)).toEqual(["cube"]);
  });
});

describe("mergeCollectionEdit", () => {
  const base: StacCollection = {
    type: "Collection",
    stac_version: "1.0.0",
    id: "c",
    description: "d",
    license: "MIT",
    extent: { spatial: { bbox: [[0, 0, 1, 1]] }, temporal: { interval: [[null, null]] } },
    links: [],
  };

  it("keeps a Datacube entry another writer added after the user changed the extension list", () => {
    const loaded = { ...base, stac_extensions: ["https://a/schema.json"] };
    const edited = { ...base, stac_extensions: ["https://b/schema.json"] };
    const latest = { ...base, stac_extensions: ["https://a/schema.json", DATACUBE] };

    const saved = mergeCollectionEdit({ loaded, edited, latest });

    expect(saved.stac_extensions).toEqual(["https://b/schema.json", DATACUBE]);
  });

  it("keeps an asset another writer added while the form was open", () => {
    const latest = { ...base, assets: { extra: { href: "https://x/y.tif" } } };

    const saved = mergeCollectionEdit({ loaded: base, edited: { ...base, title: "T" }, latest });

    expect(saved.assets).toEqual({ extra: { href: "https://x/y.tif" } });
    expect(saved.title).toBe("T");
  });

  it("clearing an optional field removes it", () => {
    const loaded = { ...base, title: "Old" };
    const edited = { ...base, title: undefined };

    const saved = mergeCollectionEdit({ loaded, edited, latest: loaded });

    expect("title" in saved).toBe(false);
  });
});

describe("mergeCollectionEdit — summaries per key (#258)", () => {
  const col = (summaries?: Record<string, unknown>) =>
    ({
      type: "Collection",
      stac_version: "1.0.0",
      id: "c",
      description: "d",
      license: "x",
      extent: { spatial: { bbox: [[0, 0, 1, 1]] }, temporal: { interval: [[null, null]] } },
      links: [],
      ...(summaries ? { summaries } : {}),
    }) as unknown as StacCollection;
  const stored = {
    "eo:cloud_cover": { minimum: 0, maximum: 50 },
    "eo:bands": [{ name: "B1" }],
    platform: ["a"],
  };

  it("keeps summaries the form never built when one is edited", () => {
    const saved = mergeCollectionEdit({
      loaded: col({ "eo:bands": stored["eo:bands"] }),
      edited: col({ "eo:bands": [{ name: "B2" }] }),
      latest: col(stored),
    });
    expect(saved.summaries).toEqual({ ...stored, "eo:bands": [{ name: "B2" }] });
  });

  it("removes a key the user cleared and leaves the others", () => {
    const saved = mergeCollectionEdit({
      loaded: col(stored),
      edited: col({ platform: ["a"] }),
      latest: col(stored),
    });
    expect(saved.summaries).toEqual({ platform: ["a"] });
  });

  it("an untouched form keeps the latest summaries, even ones the form lacks", () => {
    const saved = mergeCollectionEdit({ loaded: col(), edited: col(), latest: col(stored) });
    expect(saved.summaries).toEqual(stored);
  });

  it("drops summaries when every key is removed", () => {
    const saved = mergeCollectionEdit({
      loaded: col({ platform: ["a"] }),
      edited: col(),
      latest: col({ platform: ["a"] }),
    });
    expect("summaries" in saved).toBe(false);
  });
});

describe("mergeCollectionEdit — login-proxy additions (#259)", () => {
  const base: StacCollection = {
    type: "Collection",
    stac_version: "1.0.0",
    id: "c",
    description: "d",
    license: "MIT",
    extent: { spatial: { bbox: [[0, 0, 1, 1]] }, temporal: { interval: [[null, null]] } },
    links: [],
  };
  const AUTH = "https://stac-extensions.github.io/authentication/v1.1.0/schema.json";
  const OIDC = {
    type: "openIdConnect",
    openIdConnectUrl: "http://localhost:8180/realms/r/.well-known/openid-configuration",
  };

  it("an edit onto a decorated re-read stores neither the extension nor auth:schemes", () => {
    const latest = {
      ...base,
      stac_extensions: [AUTH],
      "auth:schemes": { oidc: OIDC },
    } as unknown as StacCollection;
    const saved = mergeCollectionEdit({ loaded: base, edited: { ...base, title: "T" }, latest });
    expect(saved).toEqual({ ...base, stac_extensions: [], title: "T" });
  });

  it("an owner's own schemes survive", () => {
    const mine = { basic: { type: "http", scheme: "basic" } };
    const latest = {
      ...base,
      stac_extensions: [AUTH],
      "auth:schemes": { ...mine, oidc: OIDC },
    } as unknown as StacCollection;
    const saved = mergeCollectionEdit({ loaded: base, edited: base, latest });
    expect((saved as unknown as Record<string, unknown>)["auth:schemes"]).toEqual(mine);
    expect(saved.stac_extensions).toEqual([AUTH]);
  });
});

describe("mergeCollectionEdit — links and providers per entry (#124)", () => {
  const PROCESSING = { "processing:level": "L2", "processing:facility": "NOAA" };
  const providerA = { name: "NOAA", roles: ["producer" as const], url: "https://noaa.gov", ...PROCESSING };
  const providerB = { name: "ACME", description: "Host", roles: ["host" as const] };
  const authLink = {
    href: "https://example.com/data",
    rel: "data",
    type: "application/json",
    "auth:refs": ["basic"],
  };
  const postLink = {
    href: "https://example.com/search",
    rel: "search",
    method: "POST",
    body: { collections: ["c"] },
    merge: true,
  };

  function withEntries(): StacCollection {
    return {
      type: "Collection",
      stac_version: "1.0.0",
      id: "c",
      description: "d",
      license: "MIT",
      extent: { spatial: { bbox: [[0, 0, 1, 1]] }, temporal: { interval: [[null, null]] } },
      providers: [providerA, providerB],
      links: [authLink, postLink] as never,
    } as StacCollection;
  }

  // Copies throughout: the form takes `links` by reference, so editing it in
  // place would also edit the "stored" document.
  const save = (
    original: StacCollection,
    change: (f: CollectionFormData) => void,
    latest = structuredClone(original),
  ) =>
    mergeCollectionEdit({
      loaded: loadedAsForm(structuredClone(original)),
      edited: editThroughForm(structuredClone(original), change),
      latest,
    });

  it("editing one provider keeps the unknown fields of every provider", () => {
    const original = withEntries();
    const saved = save(original, (f) => {
      f.providers![1].description = "Hosting";
    });

    expect(saved.providers).toEqual([providerA, { ...providerB, description: "Hosting" }]);
  });

  it("an edited provider keeps its own unknown fields and the user can clear a field", () => {
    const original = withEntries();
    const saved = save(original, (f) => {
      f.providers![0].url = "";
      f.providers![0].description = "Agency";
    });

    const { url: _url, ...rest } = providerA;
    expect(saved.providers![0]).toEqual({ ...rest, description: "Agency" });
  });

  it("doesn't write the form's blank defaults onto an edited provider", () => {
    const original = withEntries();
    const saved = save(original, (f) => {
      f.providers![1].name = "ACME Corp";
    });

    // providerB stored no url; the form shows "" and must not save it.
    expect(saved.providers![1]).toEqual({ ...providerB, name: "ACME Corp" });
  });

  it("removing, adding and reordering providers follows the form", () => {
    const original = withEntries();
    const removed = save(original, (f) => {
      f.providers = f.providers!.filter((p) => p.name !== "ACME");
    });
    expect(removed.providers).toEqual([providerA]);

    const added = save(original, (f) => {
      f.providers!.push({ name: "New", description: "", roles: [], url: "" });
    });
    expect(added.providers).toEqual([providerA, providerB, { name: "New" }]);

    const reordered = save(original, (f) => {
      f.providers!.reverse();
    });
    expect(reordered.providers).toEqual([providerB, providerA]);
  });

  it("removing every provider drops the key", () => {
    const saved = save(withEntries(), (f) => {
      f.providers = [];
    });
    expect("providers" in saved).toBe(false);
  });

  it("an untouched provider takes another writer's change; one they added is kept", () => {
    const original = withEntries();
    const latest = withEntries();
    latest.providers = [
      { ...providerA, "processing:level": "L3" } as never,
      providerB,
      { name: "Late", roles: ["processor"] },
    ];
    const saved = save(
      original,
      (f) => {
        f.providers![1].description = "Hosting";
      },
      latest,
    );

    expect(saved.providers).toEqual([
      latest.providers[0],
      { ...providerB, description: "Hosting" },
      { name: "Late", roles: ["processor"] },
    ]);
  });

  it("an untouched list is the stored list, byte for byte", () => {
    const original = withEntries();
    const latest = withEntries();
    latest.providers = [{ ...providerA, "processing:level": "L3" } as never];
    const saved = save(original, (f) => {
      f.title = "T";
    }, latest);

    expect(saved.providers).toBe(latest.providers);
    expect(saved.links).toBe(latest.links);
  });

  it("an edited link keeps method, body, merge and auth:refs on every link", () => {
    const original = withEntries();
    const saved = save(original, (f) => {
      f.links![0].title = "Data";
    });

    expect(saved.links).toEqual([{ ...authLink, title: "Data" }, postLink]);
  });

  it("a link whose href the user changed is matched by position", () => {
    const original = withEntries();
    const saved = save(original, (f) => {
      f.links![1].href = "https://example.com/v2/search";
    });

    expect(saved.links).toEqual([authLink, { ...postLink, href: "https://example.com/v2/search" }]);
  });
});

describe("buildPreview — the sidebar shows what will be saved (#124)", () => {
  it("on an edit, shows the merge: the user's change plus the keys the form doesn't build", () => {
    const original = cubeCollection();
    const values = stacCollectionToForm(structuredClone(original));
    values.title = "Renamed";

    const preview = buildPreview(values, original, {});

    expect(preview).toEqual(
      mergeCollectionEdit({
        loaded: loadedAsForm(original),
        edited: editThroughForm(structuredClone(original), (f) => {
          f.title = "Renamed";
        }),
        latest: original,
      }),
    );
    const raw = preview as unknown as Record<string, unknown>;
    expect(preview.title).toBe("Renamed");
    expect(raw["cube:dimensions"]).toEqual((original as unknown as Record<string, unknown>)["cube:dimensions"]);
    expect(raw.item_assets).toBeDefined();
    expect(preview.assets!.cube).toEqual(original.assets!.cube);
  });

  it("an untouched edit form previews the stored document", () => {
    const original = cubeCollection();
    const preview = buildPreview(stacCollectionToForm(structuredClone(original)), original, {});
    expect(sameJson(preview, original)).toBe(true);
  });

  it("on create, shows the form's document", () => {
    const values = stacCollectionToForm(cubeCollection());
    expect(buildPreview(values, undefined, {})).toEqual(
      formToStacCollection(collectionFormSchema.parse(values) as CollectionFormData, "1.0.0"),
    );
  });

  it("still renders while a field is invalid mid-edit", () => {
    const original = cubeCollection();
    const values = stacCollectionToForm(structuredClone(original));
    values.description = "";
    values.title = "Half";

    const preview = buildPreview(values, original, {});

    expect(preview.title).toBe("Half");
    expect((preview as unknown as Record<string, unknown>)["cube:dimensions"]).toBeDefined();
  });
});
