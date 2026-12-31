import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import type { ScanResult } from "../../api";
import { exampleMe, fakeBackend, json, mockSystemTheme, renderApp } from "../../test-utils";
import { FAKE_TYPE, INSTANCE_ID } from "./testFixtures";

beforeEach(() => {
  mockSystemTheme(false);
});

const RESULT: ScanResult = {
  network: "10.0.0.0/24",
  scanned: 254,
  skipped: 1,
  found: [
    { address: "10.0.0.10", name: "nas.example.internal", rtt_ms: 0.4, instances: [] },
    {
      address: "10.0.0.20",
      name: null,
      rtt_ms: 1.2,
      instances: [{ id: INSTANCE_ID, name: "nas-1" }],
    },
  ],
};

function backend(scan: () => Response = () => json(RESULT)) {
  return fakeBackend({
    session: exampleMe("admin"),
    routes: {
      "GET /integrations": () => json([FAKE_TYPE]),
      "GET /instances": () => json([]),
      "POST /discovery/scan": scan,
    },
  });
}

async function runScan(network: string) {
  fireEvent.click(await screen.findByText(/Find devices on a network/));
  fireEvent.change(screen.getByLabelText("Network"), { target: { value: network } });
  fireEvent.click(screen.getByRole("button", { name: "Scan" }));
  return screen.findByRole("list", { name: "Devices found" });
}

describe("add device: network scan", () => {
  it("lists who answered and fills the form from a found address", async () => {
    const fake = backend();
    renderApp("/devices/new", fake);
    const list = await runScan(" 10.0.0.0/24 ");
    const sent = fake.fetch.mock.calls.find(([u]) => String(u).includes("/discovery/scan"));
    expect(JSON.parse(String(sent?.[1]?.body))).toEqual({ network: "10.0.0.0/24" });
    expect(screen.getByText(/2 of 254 addresses in 10.0.0.0\/24 answered; 1 skipped/));
    expect(within(list).getByRole("link", { name: "nas-1" })).toHaveAttribute(
      "href",
      `/devices/${INSTANCE_ID}`,
    );

    fireEvent.click(within(list).getByRole("button", { name: "Add" }));
    expect(screen.getByText(/What kind of device is it/)).toHaveTextContent(
      "Adding 10.0.0.10 (nas.example.internal)",
    );
    fireEvent.click(screen.getByRole("button", { name: /Fake device/ }));
    expect(await screen.findByLabelText(/^Host/)).toHaveValue("10.0.0.10");
    expect(screen.getByLabelText(/^Name/)).toHaveValue("nas.example.internal");

    // Back out: the results are still there.
    fireEvent.click(screen.getByRole("button", { name: "Change type" }));
    fireEvent.click(screen.getByRole("button", { name: "Back to the scan" }));
    expect(screen.getByRole("list", { name: "Devices found" })).toBeVisible();
  });

  it("shows why a scan was refused", async () => {
    renderApp(
      "/devices/new",
      backend(() =>
        json({ detail: "this server may not send ping (ICMP)", reason: "icmp_unavailable" }, 503),
      ),
    );
    fireEvent.click(await screen.findByText(/Find devices on a network/));
    fireEvent.change(screen.getByLabelText("Network"), { target: { value: "10.0.0.0/24" } });
    fireEvent.click(screen.getByRole("button", { name: "Scan" }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("may not send ping"));
  });
});
