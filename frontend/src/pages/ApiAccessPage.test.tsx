import { fireEvent, screen, waitFor } from "@testing-library/react";
import type { ApiToken, ApiTokenCreate } from "../api";
import {
  EXAMPLE_CSRF,
  exampleMe,
  fakeBackend,
  json,
  mockSystemTheme,
  renderApp,
} from "../test-utils";

const PAGE = "/settings/api-access";
const ID = "00000000-0000-4000-8000-000000000001";
const token: ApiToken = {
  id: ID,
  name: "Inventory sync",
  scopes: ["devices"],
  created_at: "2026-01-01T00:00:00Z",
  last_used_at: null,
  expires_at: null,
};

beforeEach(() => {
  mockSystemTheme(false);
});

function click(name: string) {
  fireEvent.click(screen.getByRole("button", { name }));
}

function enter(field: string, value: string) {
  fireEvent.change(screen.getByLabelText(field), { target: { value } });
}

it("keeps the whole page, including the interactive reference, out of viewer settings", async () => {
  const backend = fakeBackend({ session: exampleMe("viewer") });
  renderApp(PAGE, backend);
  await screen.findByRole("heading", { name: "Admins only" });
  expect(screen.queryByText("API Access")).toBeNull();
  expect(screen.queryByText(/Interactive API reference/)).toBeNull();
  expect(backend.requests().some(({ route }) => route.includes("api-tokens"))).toBe(false);
});

it("requires explicit scopes, registers with CSRF, shows the secret once and caches only metadata", async () => {
  const saved: ApiToken[] = [];
  const backend = fakeBackend({
    session: exampleMe(),
    routes: {
      "GET /settings/api-tokens": () => json(saved),
      "POST /settings/api-tokens": (body) => {
        const { name, scopes, expires_at } = body as ApiTokenCreate;
        saved.push({ ...token, name, scopes, expires_at });
        return json(saved[0], 201);
      },
    },
  });
  const clipboard = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText: clipboard },
  });
  const { queryClient } = renderApp(PAGE, backend);
  await screen.findByText("No tokens yet.");
  expect(screen.getByRole("link", { name: "API Access" })).toHaveAttribute("aria-current", "page");
  expect(screen.getByText(/Restoring with the Vantage CLI removes all tokens/)).toBeInTheDocument();
  enter("Token name", "  Inventory sync  ");
  click("Create token");
  expect(await screen.findByRole("alert")).toHaveTextContent("select at least one");
  expect(backend.requests().some(({ route }) => route.startsWith("POST"))).toBe(false);
  fireEvent.click(screen.getByRole("checkbox", { name: /devices/ }));
  fireEvent.click(screen.getByRole("checkbox", { name: /sites/ }));
  const before = Date.now();
  click("Create token");
  await screen.findByRole("button", { name: "Copy token" });
  expect(backend.requests()).toContainEqual({
    route: "POST /settings/api-tokens",
    csrf: EXAMPLE_CSRF,
  });
  const req = backend.fetch.mock.calls.find(([, init]) => init?.method === "POST")?.[1];
  const body = JSON.parse(String(req?.body)) as ApiTokenCreate;
  expect(body.name).toBe(token.name);
  expect(body.scopes).toEqual(["devices", "sites"]);
  expect(Date.parse(body.expires_at ?? "") - before).toBeGreaterThanOrEqual(30 * 86_400_000);
  expect(Date.parse(body.expires_at ?? "") - Date.now()).toBeLessThanOrEqual(30 * 86_400_000);
  expect(body.token).toMatch(/^vnt_[a-f0-9]{64}$/);
  expect(screen.getByText(body.token)).toBeInTheDocument();
  click("Copy token");
  expect(clipboard).toHaveBeenCalledWith(body.token);
  await screen.findByText("Copied.");
  click("Dismiss");
  expect(await screen.findByRole("button", { name: "Revoke Inventory sync" })).toBeInTheDocument();
  expect(document.body.innerHTML).not.toContain(body.token);
  expect(
    JSON.stringify([localStorage, sessionStorage, queryClient.getQueriesData({})]),
  ).not.toContain(body.token);
  expect(queryClient.getMutationCache().getAll()).toHaveLength(0);
});

it("does not reveal the generated value on failure, even if an error echoes input", async () => {
  let body: ApiTokenCreate | undefined;
  const backend = fakeBackend({
    session: exampleMe(),
    routes: {
      "POST /settings/api-tokens": (data) => {
        body = data as ApiTokenCreate;
        return json({ detail: body.token }, 422);
      },
    },
  });
  renderApp(PAGE, backend);
  await screen.findByText("No tokens yet.");
  enter("Token name", token.name);
  enter("Expires in", "0");
  fireEvent.click(screen.getByRole("checkbox", { name: /status/ }));
  click("Create token");
  expect(await screen.findByRole("alert")).toHaveTextContent("Check the token name");
  expect(body?.expires_at).toBeNull();
  expect(document.body.innerHTML).not.toContain("vnt_");
});

it("shows metadata in the configured zone and revokes with CSRF only after confirmation", async () => {
  let saved = [token];
  const backend = fakeBackend({
    session: exampleMe(),
    routes: {
      "GET /settings/time": () => json({ timezone: "Europe/Berlin" }),
      "GET /settings/api-tokens": () => json(saved),
      [`DELETE /settings/api-tokens/${ID}`]: () => {
        saved = [];
        return new Response(null, { status: 204 });
      },
    },
  });
  renderApp(PAGE, backend);
  await screen.findByText("2026-01-01 01:00:00");
  click("Revoke Inventory sync");
  click("Cancel");
  expect(backend.requests().some(({ route }) => route.startsWith("DELETE"))).toBe(false);
  click("Revoke Inventory sync");
  click("Confirm revocation");
  await screen.findByText("No tokens yet.");
  expect(backend.requests()).toContainEqual({
    route: `DELETE /settings/api-tokens/${ID}`,
    csrf: EXAMPLE_CSRF,
  });
});

it("tries only the documented endpoints using a bearer header and no session or cache", async () => {
  const { backend } = renderApp(PAGE);
  await screen.findByText("No tokens yet.");
  click("Interactive API reference");
  for (const path of [
    "/status",
    "/devices",
    "/devices/{id}",
    "/devices/{id}/metrics",
    "/alerts",
    "/sites",
  ]) {
    enter("Endpoint", path);
    if (path.includes("{id}")) enter("Device ID", ID);
    expect(screen.getByLabelText("Bearer token")).toHaveAttribute("type", "password");
    enter("Bearer token", "example-token");
    click("Send request");
    expect(screen.getByLabelText("Bearer token")).toHaveValue("");
    expect(await screen.findByLabelText("API response")).toHaveTextContent("HTTP 200");
    expect(backend.fetch).toHaveBeenCalledWith(`/api/v1/external${path.replace("{id}", ID)}`, {
      method: "GET",
      credentials: "omit",
      mode: "same-origin",
      redirect: "error",
      cache: "no-store",
      headers: { Accept: "application/json", Authorization: "Bearer example-token" },
    });
  }
  expect(JSON.stringify([localStorage, sessionStorage])).not.toContain("example-token");
});

it("rejects path injection and handles an invalid token without ending the session or showing error bodies", async () => {
  const backend = fakeBackend({
    session: exampleMe(),
    routes: {
      "GET /external/status": () => json({ detail: "example-token" }, 401),
    },
  });
  const { client } = renderApp(PAGE, backend);
  await screen.findByText("No tokens yet.");
  click("Interactive API reference");
  enter("Endpoint", "/devices/{id}");
  enter("Device ID", "../../settings/api-tokens");
  enter("Bearer token", "example-token");
  click("Send request");
  expect(await screen.findByRole("alert")).toHaveTextContent("UUID");
  await expect(client.externalGet("/../me" as "/status", "", "example-token")).rejects.toThrow();
  expect(backend.requests().some(({ route }) => route.includes("/external/"))).toBe(false);
  enter("Endpoint", "/status");
  enter("Bearer token", "example-token");
  click("Send request");
  await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("401"));
  expect(document.body.innerHTML).not.toContain("example-token");
  expect(client.hasSession).toBe(true);
});
