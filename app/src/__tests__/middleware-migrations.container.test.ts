// Routes that read stac_higher tables must trigger the first-request
// migration in the middleware (#214: direct-mode uploads read
// collection_settings).
import type { APIContext } from "astro";
import { describe, expect, it, vi } from "vitest";

const migrate = vi.hoisted(() => vi.fn(async () => {}));
vi.mock("@/lib/db/migrate", () => ({ runMigrations: migrate }));

import { onRequest } from "@/middleware";

async function hit(path: string) {
  const url = new URL(path, "http://localhost:4321");
  const context = {
    url,
    request: new Request(url, { method: "GET" }),
    locals: {} as App.Locals,
    cookies: { get: () => undefined, set: () => {}, delete: () => {} },
  } as unknown as APIContext;
  await onRequest(context, async () => new Response("ok"));
}

describe("middleware first-request migration", () => {
  it("runs for /api/uploads (mint and poll)", async () => {
    migrate.mockClear();
    await hit("/api/uploads");
    await hit("/api/uploads/0d9c2f64-8f3a-4a5e-9b7d-1c2e3f405060");
    expect(migrate).toHaveBeenCalledTimes(2);
  });

  it("does not run for unrelated routes", async () => {
    migrate.mockClear();
    await hit("/api/health");
    expect(migrate).not.toHaveBeenCalled();
  });
});
