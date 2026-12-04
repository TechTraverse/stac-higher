/**
 * A truncated collections result must not be cached as a settled answer
 * (#230): it is refetched on the next mount so a transient failure heals.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createElement, type ReactNode } from "react";

const getCollections = vi.fn();
vi.mock("@/lib/stac-api/collections", () => ({
  getCollections: (...a: unknown[]) => getCollections(...a),
  getCollection: vi.fn(),
  createCollection: vi.fn(),
  updateCollection: vi.fn(),
  deleteCollection: vi.fn(),
}));

import { useCollections } from "@/lib/query/collections";

function setup() {
  const client = new QueryClient({
    defaultOptions: { queries: { staleTime: 30_000, retry: false } },
  });
  const wrapper = ({ children }: { children: ReactNode }) =>
    createElement(QueryClientProvider, { client }, children);
  return wrapper;
}

beforeEach(() => getCollections.mockReset());

describe("useCollections staleness", () => {
  it("refetches a truncated result on the next mount", async () => {
    getCollections.mockResolvedValue({ collections: [], links: [], truncated: true });
    const wrapper = setup();
    const a = renderHook(() => useCollections("http://x"), { wrapper });
    await waitFor(() => expect(a.result.current.isSuccess).toBe(true));
    a.unmount();
    renderHook(() => useCollections("http://x"), { wrapper });
    await waitFor(() => expect(getCollections).toHaveBeenCalledTimes(2));
  });

  it("does not refetch a complete result within the default staleTime", async () => {
    getCollections.mockResolvedValue({ collections: [], links: [] });
    const wrapper = setup();
    const a = renderHook(() => useCollections("http://x"), { wrapper });
    await waitFor(() => expect(a.result.current.isSuccess).toBe(true));
    a.unmount();
    const b = renderHook(() => useCollections("http://x"), { wrapper });
    await waitFor(() => expect(b.result.current.isSuccess).toBe(true));
    expect(getCollections).toHaveBeenCalledTimes(1);
  });
});
