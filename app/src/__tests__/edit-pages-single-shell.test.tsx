// @vitest-environment jsdom
/**
 * #307: an edit page mounts ONE application shell. Each `*FormPage` wraps
 * itself in a shell (it is the whole island on the "new" routes), so an edit
 * page that rendered it inside its own shell showed two top bars and gave the
 * form a second query client.
 */
import type { ReactNode } from "react";
import { describe, it, expect, vi, afterEach } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";

vi.mock("@/components/layout/AppShell", () => ({
  AppShell: ({ children }: { children: ReactNode }) => <div data-testid="shell">{children}</div>,
}));

// Each form module as the real one is shaped: a bare body, and a page that
// wraps that body in the shell.
vi.mock("@/components/collections/CollectionForm", async () => {
  const { AppShell } = await import("@/components/layout/AppShell");
  const CollectionFormInner = () => <div data-testid="form" />;
  return {
    CollectionFormInner,
    CollectionFormPage: () => <AppShell><CollectionFormInner /></AppShell>,
  };
});
vi.mock("@/components/items/ItemForm", async () => {
  const { AppShell } = await import("@/components/layout/AppShell");
  const ItemFormInner = () => <div data-testid="form" />;
  return { ItemFormInner, ItemFormPage: () => <AppShell><ItemFormInner /></AppShell> };
});
vi.mock("@/components/extensions/ExtensionForm", async () => {
  const { AppShell } = await import("@/components/layout/AppShell");
  const ExtensionFormInner = () => <div data-testid="form" />;
  return {
    ExtensionFormInner,
    ExtensionFormPage: () => <AppShell><ExtensionFormInner /></AppShell>,
  };
});

const loaded = { data: { id: "x" }, isLoading: false, error: null, refetch: vi.fn() };
vi.mock("@/lib/query/collections", () => ({ useCollection: () => loaded }));
vi.mock("@/lib/query/items", () => ({ useItem: () => loaded }));
vi.mock("@/lib/extensions/queries", () => ({ useExtension: () => loaded }));

import { CollectionEditPage } from "@/components/collections/CollectionEditPage";
import { ItemEditPage } from "@/components/items/ItemEditPage";
import { ExtensionEditPage } from "@/components/extensions/ExtensionEditPage";

afterEach(cleanup);

describe("edit pages mount one application shell (#307)", () => {
  it.each([
    ["collection", () => <CollectionEditPage collectionId="c" />],
    ["item", () => <ItemEditPage collectionId="c" itemId="i" />],
    ["extension", () => <ExtensionEditPage extensionId="e" />],
  ])("%s edit page", (_name, page) => {
    render(page());
    expect(screen.getByTestId("form")).toBeTruthy();
    expect(screen.getAllByTestId("shell")).toHaveLength(1);
  });
});
