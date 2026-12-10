import { test, expect, type APIRequestContext } from "@playwright/test";

/**
 * /search e2e (#231): a CQL2 text filter must run. The catalog only accepts a
 * text filter as `GET /search?filter=...&filter-lang=cql2-text`; a POST body
 * with text answers 400. Needs the Docker backend (:8082) like map.spec.
 *
 * Fixtures are created through the ADR 0008 BFF and removed before and after.
 */
const COLLECTION_ID = "e2e-search";

const collectionBody = {
  id: COLLECTION_ID,
  type: "Collection",
  stac_version: "1.0.0",
  description: "Search e2e fixture",
  license: "proprietary",
  extent: {
    spatial: { bbox: [[-180, -90, 180, 90]] },
    temporal: { interval: [[null, null]] },
  },
  links: [],
};

const item = (id: string, cloud: number) => ({
  type: "Feature",
  stac_version: "1.0.0",
  id,
  collection: COLLECTION_ID,
  geometry: {
    type: "Polygon",
    coordinates: [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]],
  },
  bbox: [0, 0, 1, 1],
  properties: { datetime: "2024-01-01T00:00:00Z", "eo:cloud_cover": cloud },
  links: [],
  assets: {},
});

async function deleteFixtures(request: APIRequestContext) {
  for (const id of ["e2e-search-clear", "e2e-search-cloudy"]) {
    await request.delete(`/api/catalog/collections/${COLLECTION_ID}/items/${id}`);
  }
  await request.delete(`/api/catalog/collections/${COLLECTION_ID}`);
}

test.describe("Search page", () => {
  test.beforeAll(async ({ request }) => {
    await deleteFixtures(request);
    const created = await request.post("/api/catalog/collections", {
      data: collectionBody,
    });
    expect(created.ok()).toBeTruthy();
    for (const [id, cloud] of [
      ["e2e-search-clear", 5],
      ["e2e-search-cloudy", 80],
    ] as const) {
      const res = await request.post(
        `/api/catalog/collections/${COLLECTION_ID}/items`,
        { data: item(id, cloud) },
      );
      expect(res.ok()).toBeTruthy();
    }
  });

  test.afterAll(async ({ request }) => {
    await deleteFixtures(request);
  });

  test("runs a CQL2 text filter and returns only the matching items", async ({
    page,
  }) => {
    await page.goto("/search");
    await page.getByText(COLLECTION_ID, { exact: true }).click();

    // Second "Enable" checkbox on the page is the CQL2 filter's (bbox is first).
    await page.getByRole("checkbox").nth(1).check();
    await page.getByPlaceholder(/eo:cloud_cover/).fill("eo:cloud_cover < 20");

    const request = page.waitForResponse(
      (r) => r.url().includes("/search?") && r.url().includes("filter-lang=cql2-text"),
    );
    await page.getByRole("button", { name: "Search", exact: true }).click();
    expect((await request).ok()).toBeTruthy();

    await expect(page.getByText("e2e-search-clear")).toBeVisible();
    await expect(page.getByText("e2e-search-cloudy")).toHaveCount(0);
  });
});
