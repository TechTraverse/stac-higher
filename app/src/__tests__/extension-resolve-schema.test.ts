import { describe, it, expect, vi, beforeEach } from "vitest";

const { getOrFetchSchema } = vi.hoisted(() => ({ getOrFetchSchema: vi.fn() }));
vi.mock("@/lib/extensions/schema-cache", () => ({ getOrFetchSchema }));

import { POST } from "@/pages/api/extensions/resolve-schema";

beforeEach(() => getOrFetchSchema.mockReset());

function ctx(auth: unknown) {
  const request = new Request("http://localhost:4321/api/extensions/resolve-schema", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ url: "http://example.com/schema.json" }),
  });
  return { request, locals: { auth } } as unknown as Parameters<typeof POST>[0];
}

describe("resolve-schema API route", () => {
  it("returns 401 for an anonymous caller without fetching", async () => {
    const res = await POST(ctx({ authenticated: false, mode: "oidc" }));
    expect(res.status).toBe(401);
    expect((await res.json()).code).toBe("unauthenticated");
    expect(getOrFetchSchema).not.toHaveBeenCalled();
  });

  it("serves the schema to an authenticated caller", async () => {
    getOrFetchSchema.mockResolvedValue({ type: "object" });
    const res = await POST(
      ctx({
        authenticated: true,
        mode: "oidc",
        identity: { sub: "u", roles: ["member"], groups: [] },
      }),
    );
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ type: "object" });
  });
});
