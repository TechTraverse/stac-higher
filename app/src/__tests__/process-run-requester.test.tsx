import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";

/**
 * #256: a test run is marked as one and names who clicked *Run once*. The
 * stored value is the IdP subject id; the viewer's own runs say "you".
 */

const { state } = vi.hoisted(() => ({ state: { runs: [] as unknown[] } }));

vi.mock("@/lib/processes/queries", () => ({
  useRuns: () => ({ data: state.runs, isLoading: false }),
  useRerunRun: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useCancelRun: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useHardwareProfiles: () => ({ data: undefined }),
}));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

import { RunsCard } from "@/components/processes/ProcessDetailPage";

const baseRun = {
  id: "run-0", process_id: "p1", source_id: null, revision_id: "rev-missing",
  status: "succeeded", attempts: 1, input_items: [], output_items: [],
  log_ref: null, error: null, rate_deferred_until: null, is_test: false,
  created_at: "2026-12-10T01:00:00Z", started_at: null, finished_at: null,
  phase: null, phase_detail: null, cancel_requested_at: null, requested_by: null,
};

function renderCard(viewerSub: string | null = "kc-viewer") {
  return render(
    <RunsCard
      id="p1"
      canMutate={false}
      isExtractor={false}
      revisions={[]}
      viewerSub={viewerSub}
    />,
  );
}

describe("RunRow test-run requester (#256)", () => {
  it("marks a test run and names its requester, with the id as the tooltip", () => {
    state.runs = [{ ...baseRun, is_test: true, requested_by: "kc-alice" }];
    renderCard();
    expect(screen.getByTestId("run-test")).toHaveTextContent("Test run");
    const requester = screen.getByTestId("run-requester");
    expect(requester).toHaveTextContent("requested by kc-alice");
    expect(within(requester).getByText("kc-alice")).toHaveAttribute("title", "kc-alice");
  });

  it("says you when the viewer requested it", () => {
    state.runs = [{ ...baseRun, is_test: true, requested_by: "kc-viewer" }];
    renderCard("kc-viewer");
    const requester = screen.getByTestId("run-requester");
    expect(requester).toHaveTextContent("requested by you");
    expect(within(requester).getByText("you")).toHaveAttribute("title", "kc-viewer");
  });

  it("names the id when the viewer is not known yet", () => {
    state.runs = [{ ...baseRun, is_test: true, requested_by: "kc-viewer" }];
    renderCard(null);
    expect(screen.getByTestId("run-requester")).toHaveTextContent("requested by kc-viewer");
  });

  it("still marks a test run whose request was pruned, without a requester", () => {
    state.runs = [{ ...baseRun, is_test: true, requested_by: null }];
    renderCard();
    expect(screen.getByTestId("run-test")).toHaveTextContent("Test run");
    expect(screen.queryByTestId("run-requester")).toBeNull();
  });

  it("shows neither on a triggered run", () => {
    state.runs = [{ ...baseRun }];
    renderCard();
    expect(screen.queryByTestId("run-test")).toBeNull();
    expect(screen.queryByTestId("run-requester")).toBeNull();
  });
});
