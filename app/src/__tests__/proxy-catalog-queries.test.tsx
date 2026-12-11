/** #309: the client DELETE for a registered proxy catalog and its hook. */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { renderHook, act } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { proxyCatalogKeys } from "@/lib/query/keys";
import { ProxyCatalogApiError, deleteProxyCatalog } from "@/lib/proxy/api";
import { useDeleteProxyCatalog } from "@/lib/proxy/queries";

const fetchMock = vi.fn();
vi.stubGlobal("fetch", fetchMock);

const ID = "3a9f1c2e-0000-4000-8000-0000000000d1";
const json = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

function setup() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const invalidate = vi.spyOn(client, "invalidateQueries");
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return { invalidate, wrapper };
}

beforeEach(() => fetchMock.mockReset());

describe("deleteProxyCatalog (client)", () => {
  it("sends DELETE to the row, same-origin, as JSON", async () => {
    fetchMock.mockResolvedValue(json(200, { deleted: true }));
    await deleteProxyCatalog(ID);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe(`/api/proxy-catalogs/${ID}`);
    expect(init).toMatchObject({ method: "DELETE", credentials: "same-origin" });
    expect(init.headers["Content-Type"]).toBe("application/json");
  });

  it("throws ProxyCatalogApiError with the server's status and message", async () => {
    fetchMock.mockResolvedValue(json(404, { error: "Catalog not found" }));
    const err = await deleteProxyCatalog(ID).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ProxyCatalogApiError);
    expect((err as ProxyCatalogApiError).status).toBe(404);
    expect((err as ProxyCatalogApiError).message).toBe("Catalog not found");
  });
});

describe("useDeleteProxyCatalog", () => {
  it.each([
    [200, { deleted: true }],
    [404, { error: "Catalog not found" }],
  ])("refreshes the list after a %s", async (status, body) => {
    fetchMock.mockResolvedValue(json(status, body));
    const { invalidate, wrapper } = setup();
    const { result } = renderHook(() => useDeleteProxyCatalog(), { wrapper });
    await act(async () => {
      await result.current.mutateAsync(ID).catch(() => {});
    });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: proxyCatalogKeys.all() });
  });
});
