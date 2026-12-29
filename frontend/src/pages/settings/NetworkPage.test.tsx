import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import type { NetworkCheck } from "../../api";
import {
  exampleMe,
  FakeWebSocket,
  fakeBackend,
  json,
  mockSystemTheme,
  renderApp,
} from "../../test-utils";
import { findings } from "./networkFindings";
import { proxySnippet } from "./proxySnippets";

beforeEach(() => {
  mockSystemTheme(false);
});

const CHECK: NetworkCheck = {
  host: "vantage.example.com",
  host_listed: null,
  forwarded_proto: "https",
  proxy_address: "10.0.0.2",
  via_upstream_proxy: false,
  proxy_is_gateway: false,
  forwarded_for_count: 2,
  client_address: "10.0.0.2",
  websocket: null,
};

function networkBackend(environment: string[] = [], check: NetworkCheck = CHECK) {
  const state = { upstream_proxies: [] as string[], public_hosts: [] as string[] };
  const view = () => ({
    ...state,
    public_hosts_source: environment.length ? "environment" : "settings",
    environment_public_hosts: environment,
  });
  return fakeBackend({
    session: exampleMe("admin"),
    routes: {
      "GET /settings/network": () => json(view()),
      "PUT /settings/network": (body) => {
        const b = body as typeof state;
        if (b.upstream_proxies.includes("10.0.0.0/8")) {
          return json({ detail: "'10.0.0.0/8' is too wide" }, 422);
        }
        state.upstream_proxies = b.upstream_proxies.map((p) => `${p}/32`);
        state.public_hosts = b.public_hosts;
        return json(view());
      },
      "GET /settings/network/check": () => json(check),
    },
  });
}

describe("settings: network", () => {
  it("saves one entry per line and shows the saved values", async () => {
    const backend = networkBackend();
    renderApp("/settings/network", backend);
    fireEvent.change(await screen.findByLabelText("Your reverse proxy"), {
      target: { value: " 10.0.0.2 \n\n" },
    });
    fireEvent.change(screen.getByLabelText("Public host names"), {
      target: { value: "vantage.example.com\n10.0.0.5:8443" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => {
      const put = backend.fetch.mock.calls.find(([, init]) => init?.method === "PUT");
      expect(JSON.parse(String(put?.[1]?.body))).toEqual({
        upstream_proxies: ["10.0.0.2"],
        public_hosts: ["vantage.example.com", "10.0.0.5:8443"],
      });
    });
    await waitFor(() =>
      expect(screen.getByLabelText("Your reverse proxy")).toHaveValue("10.0.0.2/32"),
    );
  });

  it("shows why a save was refused", async () => {
    renderApp("/settings/network", networkBackend());
    fireEvent.change(await screen.findByLabelText("Your reverse proxy"), {
      target: { value: "10.0.0.0/8" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Not saved: '10.0.0.0/8' is too wide",
    );
  });

  it("keeps the saved list editable while the compose file's list is in effect", async () => {
    renderApp("/settings/network", networkBackend(["vantage.example.com"]));
    expect(await screen.findByTestId("env-hosts")).toHaveTextContent("vantage.example.com");
    expect(screen.getByLabelText("Public host names")).toBeEnabled();
    expect(screen.getByRole("note")).toHaveTextContent("takes over once you remove the variable");
  });

  it("checks the connection, live socket included", async () => {
    renderApp("/settings/network", networkBackend());
    fireEvent.click(await screen.findByRole("button", { name: "Check" }));
    const probe = await waitFor(() => {
      const socket = FakeWebSocket.instances.at(-1);
      if (!socket?.onopen || FakeWebSocket.instances.length < 2) throw new Error("no probe yet");
      return socket;
    });
    act(() => probe.open());
    const results = await screen.findByRole("list", { name: "Check results" });
    expect(results).toHaveTextContent("arrived from 10.0.0.2 with an X-Forwarded-For header");
    expect(results).toHaveTextContent("Live updates work");
    expect(probe.closed).toBe(true);
  });

  it("is not in a viewer's settings", async () => {
    const backend = fakeBackend({ session: exampleMe("viewer") });
    renderApp("/settings/network", backend);
    await screen.findByRole("heading", { level: 1 });
    expect(screen.queryByLabelText("Your reverse proxy")).not.toBeInTheDocument();
    expect(backend.fetch.mock.calls.some(([u]) => String(u).includes("/settings/network"))).toBe(
      false,
    );
  });
});

describe("network check findings", () => {
  const startedAt = Date.parse("2026-12-28T12:00:00Z");

  it("never suggests listing the Docker gateway", () => {
    const gateway = { ...CHECK, proxy_address: "192.168.255.241", proxy_is_gateway: true };
    const [unlisted] = findings({ check: gateway, websocketOk: true, startedAt });
    expect(unlisted?.ok).toBe(false);
    expect(unlisted?.text).toContain("Docker network's gateway");
    expect(unlisted?.text).toContain("Don't list it");
    const [listed] = findings({
      check: { ...gateway, via_upstream_proxy: true },
      websocketOk: true,
      startedAt,
    });
    expect(listed?.text).toContain("Remove it");
  });

  it("says when the request came straight to Vantage", () => {
    const [proxy, host] = findings({
      check: { ...CHECK, forwarded_for_count: 1, proxy_address: "192.0.2.10" },
      websocketOk: true,
      startedAt,
    });
    expect(proxy?.ok).toBe(true);
    expect(proxy?.text).toContain("No proxy in front");
    expect(host?.text).toContain("Any name is accepted");
  });

  it("names a refused handshake, else blames the missing upgrade", () => {
    const refused = findings({
      check: {
        ...CHECK,
        via_upstream_proxy: true,
        client_address: "192.0.2.10",
        websocket: {
          last_refusal_reason: "no session cookie",
          last_refusal_at: "2026-12-28T12:00:01Z",
          origin_host: "vantage.example.com",
          host: "10.0.0.5:8443",
        },
      },
      websocketOk: false,
      startedAt,
    });
    expect(refused[0]?.text).toContain("Vantage sees you as 192.0.2.10");
    expect(refused[2]?.text).toContain("refused: no session cookie");
    const old = findings({
      check: {
        ...CHECK,
        websocket: {
          last_refusal_reason: "no session cookie",
          last_refusal_at: "2026-12-28T11:00:00Z",
          origin_host: "",
          host: "",
        },
      },
      websocketOk: false,
      startedAt,
    });
    expect(old[2]?.text).toContain("doesn't pass WebSocket upgrades");
  });
});

describe("proxy snippets", () => {
  it("fills in the names, with placeholders when empty", () => {
    const caddy = proxySnippet("caddy", "vantage.example.com", "10.0.0.5").text;
    expect(caddy).toContain("reverse_proxy https://10.0.0.5:8443");
    expect(caddy).toContain("header_up Host {hostport}");
    const nginx = proxySnippet("nginx", "", "").text;
    expect(nginx).toContain("server_name vantage.example.com;");
    expect(nginx).toContain("proxy_set_header Upgrade $http_upgrade;");
    expect(proxySnippet("traefik", "dash.example.com", "").text).toContain(
      "Host(`dash.example.com`)",
    );
    expect(proxySnippet("npm", "", "10.0.0.7").text).toContain("Websockets support:    on");
  });
});
