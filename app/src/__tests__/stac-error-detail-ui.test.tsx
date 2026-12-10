import { describe, it, expect, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { atom } from "nanostores";
import { ErrorState, StacApiError } from "@stac-higher/shared";
import { stacFetch } from "@/lib/stac-api/client";

vi.mock("@/stores/catalogStore", () => {
  const c = { id: "b", name: "T", url: "http://x", isDefault: true, builtIn: true };
  return { $builtInCatalog: atom(c), $catalogs: atom([c]) };
});

const body = {
  detail: [{ loc: ["body", "id"], msg: "Collection already exists", type: "value_error" }],
};

async function failing(): Promise<Error> {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      new Response(JSON.stringify(body), {
        status: 400,
        statusText: "Bad Request",
        headers: { "Content-Type": "application/json" },
      }),
    ),
  );
  try {
    await stacFetch("/collections", { method: "POST", body: {} });
  } catch (e) {
    return e as Error;
  }
  throw new Error("expected a throw");
}

describe("400 with a detail list", () => {
  it("renders the field and the reason in the shared error panel", async () => {
    const err = await failing();
    expect(err).toBeInstanceOf(StacApiError);
    render(<ErrorState message={err.message} />);
    expect(screen.getByText(/id: Collection already exists/)).toBeTruthy();
  });

  it("puts the field and reason in the toast text call sites build from err.message", async () => {
    const err = await failing();
    // Call sites do toast.error(`Create failed: ${err.message}`).
    expect(`Create failed: ${err.message}`).toContain("id: Collection already exists");
  });

  it("renders server text as text, never HTML", async () => {
    render(<ErrorState message={new StacApiError("e", 400, "<img src=x onerror=alert(1)>").message} />);
    expect(document.querySelector("img")).toBeNull();
  });

  it("keeps a gateway's HTML error page out of the message", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response("<html><body><h1>502 Bad Gateway</h1></body></html>", {
          status: 502,
          statusText: "Bad Gateway",
          headers: { "Content-Type": "text/html" },
        }),
      ),
    );
    await expect(stacFetch("/collections")).rejects.toThrow(
      /^STAC API error: 502 Bad Gateway$/,
    );
  });

  it("keeps a plain-text error body", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response("upstream timed out", { status: 504, statusText: "Gateway Timeout" }),
      ),
    );
    await expect(stacFetch("/collections")).rejects.toThrow(
      "STAC API error: 504 Gateway Timeout: upstream timed out",
    );
  });
});
