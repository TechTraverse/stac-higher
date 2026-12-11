/**
 * #312: a search the catalog rejects because of its filter is not retried and
 * reads as one sentence with the catalog's reason: "The filter is invalid: …"
 * for a 400/422, "The catalog could not run this filter: …" for an explained
 * 500 (which may be a timeout, so it must not claim the filter is invalid).
 * Everything else keeps the app's default retry and the client's message.
 */
import { describe, it, expect, vi } from "vitest";

vi.mock("@/lib/stac-api/client", () => ({ stacFetch: vi.fn() }));

import { StacApiError } from "@stac-higher/shared";
import { isFilterRejection, searchErrorMessage } from "@/lib/stac-api/search";
import { searchRetry } from "@/lib/query/search";
import { createLoginRequiredError } from "@/lib/stac-api/login-required";
import type { StacSearchBody } from "@/lib/stac-api/types";

const withFilter = {
  limit: 50,
  filter: "id LIKE",
  "filter-lang": "cql2-text",
} as unknown as StacSearchBody;
const noFilter: StacSearchBody = { limit: 50, collections: ["c1"] };

const reason = "argument of AND must be type boolean, not type text";
const pgstac500 = () =>
  new StacApiError(
    "STAC API error: 500 Internal Server Error",
    500,
    reason,
    "DatatypeMismatchError",
  );
const plain = (status: number, text: string, detail?: unknown) =>
  new StacApiError(`STAC API error: ${status} ${text}`, status, detail);

describe("isFilterRejection", () => {
  it("is true for a catalog-explained 500 on a filtered search", () => {
    expect(isFilterRejection(pgstac500(), withFilter)).toBe(true);
  });

  it("is true for a 400 or 422 on a filtered search, with or without a body", () => {
    expect(isFilterRejection(plain(400, "Bad Request", "bad filter"), withFilter)).toBe(true);
    expect(isFilterRejection(plain(400, "Bad Request"), withFilter)).toBe(true);
    expect(isFilterRejection(plain(422, "Unprocessable Entity"), withFilter)).toBe(true);
  });

  it("is false for a 500 the catalog did not explain", () => {
    expect(isFilterRejection(plain(500, "Internal Server Error"), withFilter)).toBe(false);
    expect(isFilterRejection(plain(500, "Internal Server Error", "boom"), withFilter)).toBe(false);
  });

  it("is false for auth, not-found, timeout, rate-limit and gateway statuses", () => {
    for (const s of [401, 403, 404, 408, 429, 502, 503, 504]) {
      expect(isFilterRejection(plain(s, "x"), withFilter)).toBe(false);
    }
  });

  it("is false for a network failure", () => {
    expect(isFilterRejection(new TypeError("Failed to fetch"), withFilter)).toBe(false);
  });

  it("is false without a filter", () => {
    expect(isFilterRejection(pgstac500(), noFilter)).toBe(false);
    expect(isFilterRejection(plain(400, "Bad Request"), noFilter)).toBe(false);
    expect(isFilterRejection(pgstac500(), null)).toBe(false);
  });
});

describe("searchErrorMessage", () => {
  it("says the catalog could not run the filter for an explained 500", () => {
    expect(searchErrorMessage(pgstac500(), withFilter)).toBe(
      "The catalog could not run this filter: argument of AND must be type boolean, not type text.",
    );
  });

  it("says the filter is invalid for a 400 or 422", () => {
    expect(
      searchErrorMessage(plain(400, "Bad Request", "bad filter syntax"), withFilter),
    ).toBe("The filter is invalid: bad filter syntax.");
    expect(
      searchErrorMessage(plain(422, "Unprocessable Entity", "bad filter"), withFilter),
    ).toBe("The filter is invalid: bad filter.");
  });

  it("formats a validation list and does not double the full stop", () => {
    const err = plain(400, "Bad Request", [
      { loc: ["query", "filter"], msg: "Invalid CQL2." },
    ]);
    expect(searchErrorMessage(err, withFilter)).toBe(
      "The filter is invalid: filter: Invalid CQL2.",
    );
    const err500 = new StacApiError("x", 500, "canceling statement.", "QueryCanceledError");
    expect(searchErrorMessage(err500, withFilter)).toBe(
      "The catalog could not run this filter: canceling statement.",
    );
  });

  it("says so without a reason when the catalog gave none", () => {
    expect(searchErrorMessage(plain(400, "Bad Request"), withFilter)).toBe(
      "The filter is invalid: the catalog rejected it (HTTP 400) without giving a reason.",
    );
  });

  it("leaves every other error's message alone", () => {
    const gateway = plain(502, "Bad Gateway");
    expect(searchErrorMessage(gateway, withFilter)).toBe(gateway.message);
    expect(searchErrorMessage(pgstac500(), noFilter)).toBe(
      "STAC API error: 500 Internal Server Error: argument of AND must be type boolean, not type text",
    );
    expect(searchErrorMessage("weird", withFilter)).toBe("Search failed");
    expect(searchErrorMessage("weird", withFilter, "Loading more results failed")).toBe(
      "Loading more results failed",
    );
  });
});

describe("searchRetry", () => {
  it("does not retry a filter rejection", () => {
    expect(searchRetry(withFilter)(0, pgstac500())).toBe(false);
    expect(searchRetry(withFilter)(0, plain(400, "Bad Request"))).toBe(false);
  });

  it("keeps the app default for everything else: one retry", () => {
    expect(searchRetry(withFilter)(0, plain(503, "Service Unavailable"))).toBe(true);
    expect(searchRetry(withFilter)(1, plain(503, "Service Unavailable"))).toBe(false);
    expect(searchRetry(withFilter)(0, new TypeError("Failed to fetch"))).toBe(true);
    expect(searchRetry(noFilter)(0, pgstac500())).toBe(true);
    expect(searchRetry(noFilter)(0, plain(400, "Bad Request"))).toBe(true);
  });

  it("keeps the default's refusals", () => {
    expect(searchRetry(withFilter)(0, createLoginRequiredError())).toBe(false);
  });
});
