import { onlineManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import { ApiClient } from "../../api";
import type { Instance } from "../../api";
import { PlaceholderCard } from "../PlaceholderCard";
import { testInstance, vector } from "../testRender";
import { scrapeStates, shownState, useScrapeStatus } from "./scrapeStatus";

const client = new ApiClient({ fetch: vi.fn() });
vi.mock("../../app/session", () => ({
  useApiClient: () => client,
  useCanEditDashboards: () => true,
}));

const scrapeOnly = (state: Instance["status"]["state"], enabled = true): Instance => ({
  ...testInstance,
  enabled,
  status: { ...testInstance.status, state },
});

describe("scrape status", () => {
  it("uses Prometheus' up only for enabled instances the collector doesn't poll", () => {
    const scrape = scrapeStates(
      vector([
        [{ vantage_instance_id: "inst-1" }, "1"],
        [{ vantage_instance_id: "other" }, "0"],
      ]),
    );
    expect(scrape.get("other")).toBe("down");
    expect(shownState(scrapeOnly("unknown"), scrape)).toBe("up");
    expect(shownState(scrapeOnly("down"), scrape)).toBe("down"); // polled: backend wins
    expect(shownState(scrapeOnly("unknown", false), scrape)).toBe("unknown"); // disabled
    expect(shownState(scrapeOnly("unknown"), new Map())).toBe("unknown"); // no target yet
  });

  it("ignores absent and invalid observations instead of reporting a failed scrape", () => {
    const result = vector(
      ["", " ", "NaN", "+Inf", "-1", "2"].map((value) => [
        { vantage_instance_id: value || "empty" },
        value,
      ]),
    );
    result.series.push({ labels: { vantage_instance_id: "missing" }, values: [] });
    expect(scrapeStates(result).size).toBe(0);
  });

  it.each(["paused", "retrying"])(
    "keeps status unknown until a successful response after a %s refresh",
    async (scenario) => {
      const instance = scrapeOnly("unknown");
      const up = vector([[{ vantage_instance_id: instance.id }, "1"]]);
      let finish!: () => void;
      const response = new Promise<typeof up>((resolve) => {
        finish = () => resolve(up);
      });
      const query = vi.spyOn(client, "query").mockReset().mockResolvedValueOnce(up);
      if (scenario === "retrying") query.mockRejectedValueOnce(new Error("unavailable"));
      query.mockReturnValue(response);
      const cache = new QueryClient({ defaultOptions: { queries: { retry: 1, retryDelay: 0 } } });
      const online = onlineManager.isOnline();
      try {
        render(
          <QueryClientProvider client={cache}>
            <PlaceholderCard
              instance={instance}
              instanceId={instance.id}
              title="Card"
              settings={{}}
            />
          </QueryClientProvider>,
        );
        expect(await screen.findByText("UP")).toBeInTheDocument();
        if (scenario === "paused") onlineManager.setOnline(false);
        const refresh = cache.refetchQueries();
        expect(await screen.findByText("UNKNOWN")).toBeInTheDocument();
        if (scenario === "paused") {
          onlineManager.setOnline(true);
          await waitFor(() => expect(query).toHaveBeenCalledTimes(2));
        } else {
          await waitFor(() => expect(query).toHaveBeenCalledTimes(3));
          await act(() => cache.cancelQueries());
          await refresh;
          void cache.refetchQueries();
          await waitFor(() => expect(query).toHaveBeenCalledTimes(4));
        }
        expect(screen.getByText("UNKNOWN")).toBeInTheDocument();
        finish();
        expect(await screen.findByText("UP")).toBeInTheDocument();
      } finally {
        finish();
        onlineManager.setOnline(online);
        query.mockRestore();
      }
    },
  );

  it("shares recent target states and drops cached UP on a failed refresh until recovery", async () => {
    const instance = scrapeOnly("unknown");
    let rejectRetry!: (error: Error) => void;
    const retry = new Promise<never>((_, reject) => {
      rejectRetry = reject;
    });
    const query = vi
      .spyOn(client, "query")
      .mockResolvedValueOnce(vector([[{ vantage_instance_id: instance.id }, "1"]]))
      .mockRejectedValueOnce(new Error("unavailable"))
      .mockReturnValueOnce(retry)
      .mockResolvedValueOnce(vector([]))
      .mockResolvedValueOnce(vector([[{ vantage_instance_id: instance.id }, "0"]]));
    const cache = new QueryClient({ defaultOptions: { queries: { retry: 1, retryDelay: 0 } } });
    function Health() {
      const status = useScrapeStatus([instance]);
      return <span>{status.failed ? "failed" : shownState(instance, status.states)}</span>;
    }
    render(
      <QueryClientProvider client={cache}>
        <Health />
        <PlaceholderCard instance={instance} instanceId={instance.id} title="Card" settings={{}} />
      </QueryClientProvider>,
    );
    expect(await screen.findByText("UP")).toBeInTheDocument();
    expect(screen.getByText("up")).toBeInTheDocument();
    expect(query).toHaveBeenCalledTimes(1);

    const refresh = cache.refetchQueries();
    await waitFor(() => expect(query).toHaveBeenCalledTimes(3));
    expect(await screen.findByText("failed")).toBeInTheDocument();
    expect(screen.getByText("UNKNOWN")).toBeInTheDocument();
    await act(async () => {
      rejectRetry(new Error("still unavailable"));
      await refresh;
    });
    expect(screen.getByText("UNKNOWN")).toBeInTheDocument();

    await act(() => cache.refetchQueries());
    expect(await screen.findByText("unknown")).toBeInTheDocument();
    expect(screen.getByText("UNKNOWN")).toBeInTheDocument();

    await act(() => cache.refetchQueries());
    expect(await screen.findByText("DOWN")).toBeInTheDocument();
    expect(screen.getByText("down")).toBeInTheDocument();
    // Filter each target's actual sample timestamp before selecting any healthy target.
    const up = 'up{vantage_instance_id!=""}';
    expect(query).toHaveBeenCalledWith({
      query: `max by (vantage_instance_id) (${up} and (timestamp(${up}) <= time()) and (timestamp(${up}) > time() - 90))`,
    });
  });
});
