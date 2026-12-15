/** #309: /catalogs shows the server-proxy list to signed-in users only;
 * remove rights follow the operator/admin role. */
import { describe, it, expect, vi, beforeAll } from "vitest";
import { render, screen } from "@testing-library/react";
import { atom } from "nanostores";

const auth = vi.hoisted(() => ({ value: null as unknown }));

vi.mock("@/components/layout/AppShell", async () => {
  const { QueryProvider } = await import("@/components/layout/QueryProvider");
  return {
    AppShell: ({ children }: { children: React.ReactNode }) => (
      <QueryProvider>{children}</QueryProvider>
    ),
  };
});
vi.mock("@/lib/query/auth", () => ({ useAuthMe: () => ({ data: auth.value }) }));
vi.mock("@/stores/catalogStore", () => ({
  $catalogs: atom([]),
  $builtInCatalog: atom(null),
  addCatalog: vi.fn(),
  updateCatalog: vi.fn(),
  removeCatalog: vi.fn(),
}));
vi.mock("@/components/catalogs/StacIndexImportDialog", () => ({
  StacIndexImportDialog: () => null,
}));
vi.mock("@/components/catalogs/ProxyCatalogsCard", () => ({
  ProxyCatalogsCard: ({ canAct }: { canAct: boolean }) => (
    <div data-testid="proxy-catalogs-card" data-can-act={String(canAct)} />
  ),
}));

import { CatalogManagerPage } from "@/components/catalogs/CatalogManager";

beforeAll(() => {
  window.matchMedia =
    window.matchMedia ||
    ((() => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() })) as unknown as typeof window.matchMedia);
});

const signedIn = (roles: string[]) => ({
  authenticated: true,
  mode: "oidc",
  identity: { sub: "u", email: null, name: null, groups: [], roles },
});

describe("CatalogManager: server proxy catalogs (#309)", () => {
  it.each([
    ["operator", "true"],
    ["admin", "true"],
    ["member", "false"],
  ])("shows the list to a %s (can remove: %s)", (role, canAct) => {
    auth.value = signedIn([role]);
    render(<CatalogManagerPage />);
    expect(screen.getByTestId("proxy-catalogs-card")).toHaveAttribute("data-can-act", canAct);
  });

  it("hides it from a signed-out visitor", () => {
    auth.value = { authenticated: false, mode: "oidc", identity: null };
    render(<CatalogManagerPage />);
    expect(screen.queryByTestId("proxy-catalogs-card")).toBeNull();
  });
});
