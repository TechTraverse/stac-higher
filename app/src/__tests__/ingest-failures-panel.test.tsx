/**
 * #75: the failed-files panel on an ingest card — list, retry, dismiss
 * (with a confirm), the dismissed view and the disabled-association state.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, within } from "@testing-library/react";
import type { IngestFile, IngestFileListing } from "@/lib/associations/types";

const { useIngestFilesMock, moveMutate, fetchNextPage } = vi.hoisted(() => ({
  useIngestFilesMock: vi.fn(),
  moveMutate: vi.fn(),
  fetchNextPage: vi.fn(),
}));

vi.mock("@/lib/associations/queries", () => ({
  useIngestFiles: (_c: string, _a: string, status: string) => useIngestFilesMock(status),
  useMoveIngestFiles: () => ({ mutate: moveMutate, isPending: false }),
}));

import { IngestFailuresPanel } from "@/components/collections/IngestFailuresPanel";

const COLLECTION = "sentinel-2";
const ASSOC_ID = "3a9f1c2e-0000-4000-8000-0000000000a1";

function file(n: number, overrides: Partial<IngestFile> = {}): IngestFile {
  return {
    id: `3a9f1c2e-0000-4000-8000-00000000000${n}`,
    source_path: `goes/file-${n}.nc`,
    version: 1,
    status: "failed",
    retries: 3,
    reason: `run exited ${n}`,
    updated_at: "2026-12-08T10:00:00.000Z",
    extract_run_id: null,
    ...overrides,
  };
}

function result(listing: IngestFileListing, hasNextPage = false) {
  return {
    data: { pages: [listing] },
    hasNextPage,
    isFetchingNextPage: false,
    fetchNextPage,
  };
}

function lists(failed: IngestFile[], dismissed: IngestFile[] = [], more = false) {
  useIngestFilesMock.mockImplementation((status: string) =>
    status === "failed"
      ? result({ files: failed, total: failed.length, next_cursor: more ? "c" : null }, more)
      : result({ files: dismissed, total: dismissed.length, next_cursor: null }),
  );
}

function renderPanel(enabled = true) {
  return render(
    <IngestFailuresPanel
      collectionId={COLLECTION}
      associationId={ASSOC_ID}
      enabled={enabled}
    />,
  );
}

beforeEach(() => {
  useIngestFilesMock.mockReset();
  moveMutate.mockReset();
  fetchNextPage.mockReset();
});

describe("IngestFailuresPanel", () => {
  it("renders nothing when there are no failed or dismissed files", () => {
    lists([]);
    const { container } = renderPanel();
    expect(container).toBeEmptyDOMElement();
  });

  it("lists failed files with their reason", () => {
    lists([file(1), file(2)]);
    renderPanel();
    expect(screen.getByText("2 failed")).toBeInTheDocument();
    expect(screen.getByText("goes/file-1.nc")).toBeInTheDocument();
    expect(screen.getByText("run exited 2")).toBeInTheDocument();
  });

  it("retries one file, and retries all", () => {
    const one = file(1);
    lists([one, file(2)]);
    renderPanel();
    const row = screen.getByText("goes/file-1.nc").closest("li")!;
    fireEvent.click(within(row).getByRole("button", { name: "Retry" }));
    expect(moveMutate.mock.calls[0]![0]).toEqual({
      move: "retry",
      selection: { file_ids: [one.id] },
    });
    fireEvent.click(screen.getByRole("button", { name: /Retry all/ }));
    expect(moveMutate.mock.calls[1]![0]).toEqual({
      move: "retry",
      selection: { all: true },
    });
  });

  it("dismisses only after the confirm", () => {
    const one = file(1);
    lists([one]);
    renderPanel();
    const row = screen.getByText("goes/file-1.nc").closest("li")!;
    fireEvent.click(within(row).getByRole("button", { name: "Dismiss" }));
    expect(moveMutate).not.toHaveBeenCalled();
    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByText(/Dismiss goes\/file-1\.nc\?/)).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("button", { name: "Dismiss" }));
    expect(moveMutate.mock.calls[0]![0]).toEqual({
      move: "dismiss",
      selection: { file_ids: [one.id] },
    });
  });

  it("confirms Dismiss all with the count", () => {
    lists([file(1), file(2)]);
    renderPanel();
    fireEvent.click(screen.getByRole("button", { name: /Dismiss all/ }));
    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByText(/all 2 failed files/)).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("button", { name: "Dismiss" }));
    expect(moveMutate.mock.calls[0]![0]).toEqual({
      move: "dismiss",
      selection: { all: true },
    });
  });

  it("shows dismissed files read-only", () => {
    lists([], [file(3, { status: "abandoned" })]);
    renderPanel();
    fireEvent.click(screen.getByRole("button", { name: "1 dismissed" }));
    expect(screen.getByText("goes/file-3.nc")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.queryByRole("button", { name: /Retry all/ })).toBeNull();
  });

  it("disables the verbs on a disabled association", () => {
    lists([file(1)]);
    renderPanel(false);
    expect(screen.getByText(/Enable the association/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Retry all/ })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Retry" })).toBeDisabled();
  });

  it("loads the next page", () => {
    lists([file(1)], [], true);
    renderPanel();
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(fetchNextPage).toHaveBeenCalled();
  });
});
