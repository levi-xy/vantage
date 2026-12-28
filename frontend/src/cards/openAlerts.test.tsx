import { onlineManager } from "@tanstack/react-query";
import { act, screen, waitFor, within } from "@testing-library/react";
import { ALERTS_KEY, applyMessage } from "../app/live";
import { exampleInstance, INSTANCE_ID } from "../pages/devices/testFixtures";
import { exampleMe, fakeBackend, json, mockSystemTheme, renderApp } from "../test-utils";

beforeEach(() => mockSystemTheme(false));

const warnings = Array.from({ length: 200 }, (_, index) => ({
  id: 201 - index,
  rule_name: "High CPU",
  state: "firing",
  severity: "warning",
  instance_id: null,
  started_at: "2026-01-02T03:00:00Z",
  labels: {},
}));
const critical = {
  ...warnings[0],
  id: 1,
  rule_name: "Disk full",
  severity: "critical",
  instance_id: INSTANCE_ID,
  started_at: "2026-01-01T03:00:00Z",
};

function backendWithAlerts(page: (older: boolean) => Response) {
  return fakeBackend({
    session: exampleMe("viewer"),
    routes: {
      "GET /instances": () => json([exampleInstance()]),
      [`GET /instances/${INSTANCE_ID}`]: () => json(exampleInstance()),
      "GET /alerts/events": (_body, url) => {
        if (!url.includes("state=firing")) return json([]);
        return page(url.includes("before_id=2"));
      },
    },
  });
}

it("includes an older critical event in health, the tab count and its device's alerts", async () => {
  const backend = backendWithAlerts((older) => json(older ? [critical] : warnings));
  renderApp(`/devices/${INSTANCE_ID}`, backend);
  const region = await screen.findByRole("region", { name: "Open alerts" });
  expect(await within(region).findByText("Disk full")).toBeVisible();
  expect(await screen.findByRole("button", { name: /^Health: Critical/ })).toBeVisible();
  const nav = screen.getByRole("navigation", { name: "Main" });
  expect(within(nav).getByRole("link", { name: /^Alerts\W+201\s*open$/ })).toBeVisible();
});

it.each([
  ["/", "All clear", "Can't load alerts"],
  ["/alerts", /All clear\./, "Could not load the open alerts."],
  [`/devices/${INSTANCE_ID}`, "No open alerts", "Could not load the open alerts."],
] as const)(
  "withdraws the empty state on %s when the next refresh fails on page two",
  async (path, clear, error) => {
    let failed = false;
    const backend = backendWithAlerts((older) => {
      if (!failed) return json([]);
      return older ? json({}, 422) : json(warnings);
    });
    const { queryClient } = renderApp(path, backend);
    expect(await screen.findByText(clear)).toBeVisible();
    failed = true;
    await act(() => queryClient.invalidateQueries({ queryKey: ALERTS_KEY }));
    expect(await screen.findByText(error)).toBeVisible();
    expect(screen.queryByText(clear)).toBeNull();
    expect(await screen.findByRole("button", { name: /^Health: Warning/ })).toBeVisible();
    expect(queryClient.getQueryData([...ALERTS_KEY, "open"])).toEqual([]);
  },
);

function pendingRefresh() {
  let finish!: () => void;
  const pending = new Promise<[]>((resolve) => {
    finish = () => resolve([]);
  });
  return { pending, finish };
}

it("keeps a fresh empty result during a routine poll but checks again on an alert push", async () => {
  const backend = backendWithAlerts(() => json(warnings.slice(0, 1)));
  const { client, queryClient } = renderApp(`/devices/${INSTANCE_ID}`, backend);
  const region = await screen.findByRole("region", { name: "Open alerts" });
  expect(await within(region).findByText("No open alerts")).toBeVisible();
  const { pending, finish } = pendingRefresh();
  vi.spyOn(client, "openAlertEvents").mockReturnValue(pending);
  act(() => {
    void queryClient.refetchQueries({ queryKey: ALERTS_KEY });
  });
  expect(within(region).getByText("No open alerts")).toBeVisible();
  act(() => applyMessage(queryClient, JSON.stringify({ type: "alert_event" })));
  expect(await within(region).findByText("Loading…")).toBeVisible();
  expect(within(region).queryByText("No open alerts")).toBeNull();
  finish();
  expect(await within(region).findByText("No open alerts")).toBeVisible();
});

it("withholds an empty result while offline and until the resumed refresh succeeds", async () => {
  const { client, queryClient } = renderApp("/");
  expect(await screen.findByText("All clear")).toBeVisible();
  const { pending, finish } = pendingRefresh();
  const request = vi.spyOn(client, "openAlertEvents").mockReturnValueOnce(pending);
  try {
    onlineManager.setOnline(false);
    await act(() => queryClient.refetchQueries({ queryKey: ALERTS_KEY }));
    expect(await screen.findByText("Can't load alerts")).toBeVisible();
    expect(screen.queryByText("All clear")).toBeNull();
    expect(await screen.findByRole("button", { name: /^Health: Warning/ })).toBeVisible();
    act(() => onlineManager.setOnline(true));
    await waitFor(() => expect(request).toHaveBeenCalled());
    expect(screen.getByRole("button", { name: /^Health: Warning/ })).toBeVisible();
    expect(screen.queryByText("All clear")).toBeNull();
    finish();
    expect(await screen.findByText("All clear")).toBeVisible();
  } finally {
    onlineManager.setOnline(true);
    finish();
  }
});

it("a push during retry cannot restore All clear before the replacement request succeeds", async () => {
  const { client, queryClient } = renderApp("/");
  expect(await screen.findByText("All clear")).toBeVisible();
  const { pending, finish } = pendingRefresh();
  const request = vi
    .spyOn(client, "openAlertEvents")
    .mockRejectedValueOnce(new Error("unavailable"))
    .mockReturnValueOnce(pending);
  void queryClient.refetchQueries({ queryKey: ALERTS_KEY });
  expect(await screen.findByText("Can't load alerts")).toBeVisible();
  // Model the reset of retry state when a pending refresh is cancelled and replaced.
  await act(async () => {
    await queryClient.cancelQueries({ queryKey: ALERTS_KEY });
    applyMessage(queryClient, JSON.stringify({ type: "alert_event" }));
  });
  await waitFor(() => expect(request).toHaveBeenCalledTimes(2));
  expect(screen.getByRole("button", { name: /^Health: Warning/ })).toBeVisible();
  expect(screen.queryByText("All clear")).toBeNull();
  finish();
  expect(await screen.findByText("All clear")).toBeVisible();
});
