import { test, expect, type APIRequestContext } from "@playwright/test";

test.describe("Proxy feature", () => {
  test.beforeEach(async ({ page }) => {
    await page.goto("/catalogs");
    await page.evaluate(() => localStorage.clear());
    await page.reload();
  });

  test("can add catalog with proxy enabled and see Proxied badge", async ({
    page,
  }) => {
    await page.getByRole("button", { name: "Add Catalog" }).click();

    await page.getByLabel("Name").fill("Proxied API");
    await page.getByLabel("URL").fill("http://localhost:8082");
    await page.getByLabel("Proxy through server").click();
    await page.getByRole("button", { name: "Add" }).click();

    const card = page
      .locator('[data-testid^="catalog-card-"]')
      .filter({ hasText: "Proxied API" });
    await expect(card).toBeVisible();
    await expect(card.getByText("Proxied", { exact: true })).toBeVisible();
  });

  test("catalog without proxy does not show Proxied badge", async ({
    page,
  }) => {
    await page.getByRole("button", { name: "Add Catalog" }).click();

    await page.getByLabel("Name").fill("Direct API");
    await page.getByLabel("URL").fill("http://localhost:8082");
    await page.getByRole("button", { name: "Add" }).click();

    const card = page
      .locator('[data-testid^="catalog-card-"]')
      .filter({ hasText: "Direct API" });
    await expect(card).toBeVisible();
    await expect(card.getByText("Proxied", { exact: true })).not.toBeVisible();
  });

  test("test connection works through proxy when backend is running", async ({
    page,
  }) => {
    await page.getByRole("button", { name: "Add Catalog" }).click();

    await page.getByLabel("Name").fill("Proxied Local");
    await page.getByLabel("URL").fill("http://localhost:8082");
    await page.getByLabel("Proxy through server").click();
    await page.getByRole("button", { name: "Add" }).click();

    const card = page
      .locator('[data-testid^="catalog-card-"]')
      .filter({ hasText: "Proxied Local" });
    await card.getByRole("button", { name: "Test Connection" }).click();

    await expect(
      page.getByText(/Connected to Proxied Local/),
    ).toBeVisible({ timeout: 10000 });
  });
});

test.describe("Server proxy catalogs (#309)", () => {
  const HOST_309 = "e2e-proxy-309.example.org";
  const URL_309 = `https://${HOST_309}/stac`;

  async function cleanup(request: APIRequestContext) {
    const { catalogs } = await (await request.get("/api/proxy-catalogs")).json();
    for (const c of catalogs as { id: string; url: string }[]) {
      // Exact host match: a prefix test would also match e2e-proxy-309.example.org.<anything>.
      if (new URL(c.url).hostname === HOST_309) {
        await request.delete(`/api/proxy-catalogs/${c.id}`);
      }
    }
  }
  test.beforeEach(async ({ request }) => cleanup(request));
  test.afterEach(async ({ request }) => cleanup(request));

  test("an operator removes a registered catalog and the proxy refuses it", async ({
    page,
    request,
  }) => {
    const created = await request.post("/api/proxy-catalogs", {
      data: { url: URL_309, name: "E2E 309" },
    });
    expect(created.status()).toBe(201);
    const { id } = await created.json();

    const target = { "X-Proxy-Target": `${URL_309}/collections` };
    const before = await request.get("/api/proxy", { headers: target });
    // Registered: the gate lets it through (the host does not exist, so the
    // fetch itself fails), i.e. anything but the not-registered refusal.
    expect(await before.text()).not.toContain("proxy_target_not_registered");

    await page.goto("/catalogs");
    const row = page.getByTestId(`proxy-catalog-row-${id}`);
    await expect(row).toContainText("E2E 309");
    await row.getByRole("button", { name: `Remove ${URL_309} from the server proxy` }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog).toContainText("for everyone");
    await dialog.getByRole("button", { name: "Remove" }).click();
    await expect(row).toHaveCount(0);

    const after = await request.get("/api/proxy", { headers: target });
    expect(after.status()).toBe(403);
    expect((await after.json()).code).toBe("proxy_target_not_registered");
  });
});
