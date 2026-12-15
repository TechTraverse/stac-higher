/**
 * #309: the server-proxy catalog list on /catalogs: rows, read-only for
 * members, remove behind a confirmation that says it affects everyone.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, within } from "@testing-library/react";
import type { ProxyCatalog } from "@/lib/proxy/types";

const { useProxyCatalogsMock, deleteMutate } = vi.hoisted(() => ({
  useProxyCatalogsMock: vi.fn(),
  deleteMutate: vi.fn(),
}));
vi.mock("@/lib/proxy/queries", () => ({
  useProxyCatalogs: () => useProxyCatalogsMock(),
  useDeleteProxyCatalog: () => ({ mutate: deleteMutate, isPending: false }),
}));

import { ProxyCatalogsCard } from "@/components/catalogs/ProxyCatalogsCard";

const row = (n: number, url: string, name: string | null): ProxyCatalog => ({
  id: `3a9f1c2e-0000-4000-8000-0000000000d${n}`,
  url,
  name,
  created_by: "op-1",
  created_at: "2026-12-09T10:00:00.000Z",
});
const API = row(1, "https://stac.example.org/api", "Example API");
const ROOT = row(2, "https://stac.example.org", "Example root");
const OTHER = row(3, "https://planetarycomputer.example.com/api/stac/v1", "Other");

const loaded = (data: ProxyCatalog[]) => ({
  data,
  isLoading: false,
  isError: false,
  error: null,
  refetch: vi.fn(),
});

function openRemove(c: ProxyCatalog) {
  fireEvent.click(screen.getByRole("button", { name: `Remove ${c.url} from the server proxy` }));
  return screen.getByRole("dialog");
}

beforeEach(() => {
  useProxyCatalogsMock.mockReset();
  deleteMutate.mockReset();
});

describe("ProxyCatalogsCard", () => {
  it("lists every registered catalog with name, URL and registration time", () => {
    useProxyCatalogsMock.mockReturnValue(loaded([API, OTHER]));
    render(<ProxyCatalogsCard canAct />);
    const r = screen.getByTestId(`proxy-catalog-row-${API.id}`);
    expect(within(r).getByText("Example API")).toBeInTheDocument();
    expect(within(r).getByText(API.url)).toBeInTheDocument();
    expect(within(r).getByText("2026-12-09 10:00 UTC")).toBeInTheDocument();
    expect(screen.getByTestId(`proxy-catalog-row-${OTHER.id}`)).toBeInTheDocument();
  });

  it("is read-only for a member", () => {
    useProxyCatalogsMock.mockReturnValue(loaded([API]));
    render(<ProxyCatalogsCard canAct={false} />);
    expect(screen.queryByRole("button", { name: /Remove/ })).toBeNull();
  });

  it("removes only after a confirmation that says it affects everyone", () => {
    useProxyCatalogsMock.mockReturnValue(loaded([API, OTHER]));
    render(<ProxyCatalogsCard canAct />);
    const dialog = openRemove(API);
    expect(deleteMutate).not.toHaveBeenCalled();
    expect(
      within(dialog).getByText(/stop reaching https:\/\/stac\.example\.org\/api for everyone/),
    ).toBeInTheDocument();
    expect(within(dialog).getByText(/within 15 seconds/)).toBeInTheDocument();
    expect(within(dialog).queryByTestId("proxy-catalog-still-covered")).toBeNull();
    fireEvent.click(within(dialog).getByRole("button", { name: "Remove" }));
    expect(deleteMutate).toHaveBeenCalledTimes(1);
    expect(deleteMutate.mock.calls[0]![0]).toBe(API.id);
  });

  it("Cancel keeps the catalog", () => {
    useProxyCatalogsMock.mockReturnValue(loaded([API]));
    render(<ProxyCatalogsCard canAct />);
    fireEvent.click(within(openRemove(API)).getByRole("button", { name: "Cancel" }));
    expect(deleteMutate).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("warns when another registration still covers the catalog", () => {
    useProxyCatalogsMock.mockReturnValue(loaded([API, ROOT]));
    render(<ProxyCatalogsCard canAct />);
    const note = within(openRemove(API)).getByTestId("proxy-catalog-still-covered");
    expect(note).toHaveTextContent("https://stac.example.org");
  });

  it("shows an empty state", () => {
    useProxyCatalogsMock.mockReturnValue(loaded([]));
    render(<ProxyCatalogsCard canAct />);
    expect(screen.getByText("No catalogs registered for the server proxy")).toBeInTheDocument();
  });

  it("shows a load error with a retry", () => {
    const refetch = vi.fn();
    useProxyCatalogsMock.mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: true,
      error: new Error("db down"),
      refetch,
    });
    render(<ProxyCatalogsCard canAct />);
    expect(screen.getByText("db down")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Try Again/ }));
    expect(refetch).toHaveBeenCalled();
  });
});
