// Typed client for the Vantage backend. The browser talks only to the backend
// (AGENTS.md hard rule 4), so every request goes to a same-origin /api/v1 path.

import type {
  ApiToken,
  ApiTokenCreate,
  AlertEvent,
  AlertEventQuery,
  AlertRule,
  AlertRuleInput,
  AlertTemplate,
  AuditEntry,
  AuditQuery,
  PrometheusAuthUpdate,
  PrometheusProbe,
  PrometheusSettings,
  TimeSettings,
  CardSpec,
  NowPlaying,
  Channel,
  ChannelCreate,
  ChannelTestResult,
  ChannelUpdate,
  Credentials,
  SetupRequest,
  Dashboard,
  DashboardCreate,
  DashboardLayout,
  DashboardSummary,
  DashboardUpdate,
  DeliveryStatusSummary,
  Instance,
  InstanceCreate,
  InstanceTest,
  InstanceUpdate,
  IntegrationInfo,
  About,
  Me,
  PasswordChange,
  QueryRequest,
  QueryResult,
  Role,
  SetupStatus,
  TestResult,
  UserCreate,
  UserInfo,
} from "./types";
import type { MapDocument, NetworkMap, NetworkMapSummary } from "./mapTypes";

export const API_BASE = "/api/v1";
export const CSRF_HEADER = "X-CSRF-Token";

export const EXTERNAL_PATHS = [
  "/status",
  "/devices",
  "/devices/{id}",
  "/devices/{id}/metrics",
  "/alerts",
  "/sites",
] as const;

type Method = "GET" | "POST" | "PUT" | "PATCH" | "DELETE";

/** A non-2xx response, or a request that never got one. */
export class ApiError extends Error {
  /** HTTP status; 0 when the request failed before a response arrived. */
  readonly status: number;
  /** The body's machine-readable `reason`, when it has one (e.g. "setup_code_invalid"). */
  readonly reason: string | undefined;

  constructor(status: number, message: string, reason?: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.reason = reason;
  }
}

export interface ApiClientOptions {
  fetch?: typeof fetch;
  /**
   * Called whenever the backend answers 401 (no session, or it expired), except on a
   * login attempt: there a 401 means wrong credentials, and the login form reports it.
   */
  onUnauthorized?: () => void;
}

/**
 * `POST /query` calls this client runs at once; the rest wait in order. The backend
 * answers 429 past four per session (backend/app/query/proxy.py), and a dashboard asks
 * for many cards at the same moment.
 */
export const MAX_QUERIES_IN_FLIGHT = 4;

// A 401 from these paths is a failed credential check, not an ended session, so it
// doesn't notify the unauthorized listeners (which send the user to the login page).
const CREDENTIAL_PATHS: ReadonlySet<string> = new Set(["/auth/login"]);

/** Turn FastAPI's `{"detail": ...}` error body into one readable line. */
function errorMessage(body: unknown, fallback: string): string {
  if (typeof body !== "object" || body === null || !("detail" in body)) return fallback;
  const { detail } = body;
  if (typeof detail === "string" && detail) return detail;
  if (Array.isArray(detail)) {
    const msgs = detail
      .map((d: unknown) =>
        typeof d === "object" && d !== null && "msg" in d && typeof d.msg === "string" ? d.msg : "",
      )
      .filter(Boolean);
    if (msgs.length) return msgs.join("; ");
  }
  return fallback;
}

/** The `reason` code some error bodies carry next to `detail`. */
function errorReason(body: unknown): string | undefined {
  if (typeof body !== "object" || body === null || !("reason" in body)) return undefined;
  return typeof body.reason === "string" ? body.reason : undefined;
}

export class ApiClient {
  readonly #fetch: typeof fetch;
  readonly #unauthorizedListeners = new Set<() => void>();
  // In memory only: never written to localStorage/sessionStorage (AGENTS.md frontend rules).
  #csrfToken: string | null = null;
  #queriesRunning = 0;
  readonly #queryWaiters: (() => void)[] = [];

  constructor(options: ApiClientOptions = {}) {
    this.#fetch = options.fetch ?? ((input, init) => globalThis.fetch(input, init));
    if (options.onUnauthorized) this.#unauthorizedListeners.add(options.onUnauthorized);
  }

  /** Like the `onUnauthorized` option, added later. Returns a function that removes it. */
  addUnauthorizedListener(listener: () => void): () => void {
    this.#unauthorizedListeners.add(listener);
    return () => {
      this.#unauthorizedListeners.delete(listener);
    };
  }

  /** Whether a session's CSRF token is held (set by setup, login and me). */
  get hasSession(): boolean {
    return this.#csrfToken !== null;
  }

  /** Low-level request. `path` is relative to /api/v1 and must start with a single "/". */
  async request<T>(method: Method, path: string, body?: unknown, signal?: AbortSignal): Promise<T> {
    if (!path.startsWith("/") || path.startsWith("//") || path.includes("://")) {
      throw new Error(`API path must be relative to ${API_BASE}`);
    }
    const headers: Record<string, string> = { Accept: "application/json" };
    if (body !== undefined) headers["Content-Type"] = "application/json";
    if (method !== "GET" && this.#csrfToken !== null) headers[CSRF_HEADER] = this.#csrfToken;

    let response: Response;
    try {
      response = await this.#fetch(API_BASE + path, {
        method,
        signal,
        headers,
        body: body === undefined ? undefined : JSON.stringify(body),
        // The session is an httpOnly cookie: sent to our own origin, never anywhere else.
        credentials: "same-origin",
        cache: "no-store",
        // The API never redirects; refuse to follow one rather than carry the cookie along.
        redirect: "error",
      });
    } catch {
      throw new ApiError(0, "Could not reach the Vantage backend");
    }

    if (response.status === 401) {
      // Always: whatever session this token belonged to is no longer usable.
      this.#csrfToken = null;
      if (!CREDENTIAL_PATHS.has(path)) {
        for (const listener of [...this.#unauthorizedListeners]) listener();
      }
    }
    if (response.status === 204) {
      return undefined as T;
    }
    const data: unknown = await response.json().catch(() => null);
    if (!response.ok) {
      throw new ApiError(
        response.status,
        errorMessage(data, `Request failed (${response.status})`),
        errorReason(data),
      );
    }
    return data as T;
  }

  #session(me: Me): Me {
    this.#csrfToken = me.csrf_token;
    return me;
  }

  setupStatus(): Promise<SetupStatus> {
    return this.request("GET", "/setup/status");
  }

  /** Create the first admin; the backend logs them in. */
  async setup(request: SetupRequest): Promise<Me> {
    return this.#session(await this.request<Me>("POST", "/setup", request));
  }

  async login(credentials: Credentials): Promise<Me> {
    return this.#session(await this.request<Me>("POST", "/auth/login", credentials));
  }

  async logout(): Promise<void> {
    try {
      await this.request<undefined>("POST", "/auth/logout");
    } finally {
      this.#csrfToken = null;
    }
  }

  async me(): Promise<Me> {
    return this.#session(await this.request<Me>("GET", "/me"));
  }

  /** Any role. Needs the current password; ends the user's other sessions (this one stays). */
  changeMyPassword(body: PasswordChange): Promise<void> {
    return this.request("POST", "/me/password", body);
  }

  /** Any role: what is running (versions, schema, uptime). */
  about(): Promise<About> {
    return this.request("GET", "/about");
  }

  /** Any role: the one timezone everyone sees times in, and the server's clock. */
  timeSettings(): Promise<TimeSettings> {
    return this.request("GET", "/settings/time");
  }

  /** Admin only. 422 for an unknown zone. */
  setTimeZone(timezone: string): Promise<TimeSettings> {
    return this.request("PUT", "/settings/time", { timezone });
  }

  /** Admin only: the Prometheus URL (server config) and the auth to it, never the secret. */
  prometheusSettings(): Promise<PrometheusSettings> {
    return this.request("GET", "/settings/prometheus");
  }

  /** Admin only. 422 for a missing user name or secret; 503 `key_mismatch` for a secret write. */
  setPrometheusAuth(body: PrometheusAuthUpdate): Promise<PrometheusSettings> {
    return this.request("PUT", "/settings/prometheus", body);
  }

  /** Admin only: a `vector(1)` probe with the saved settings. */
  testPrometheus(): Promise<PrometheusProbe> {
    return this.request("POST", "/settings/prometheus/test");
  }

  apiTokens(): Promise<ApiToken[]> {
    return this.request("GET", "/settings/api-tokens");
  }

  createApiToken(body: ApiTokenCreate): Promise<ApiToken> {
    return this.request("POST", "/settings/api-tokens", body);
  }

  revokeApiToken(id: string): Promise<void> {
    return this.request("DELETE", `/settings/api-tokens/${encodeURIComponent(id)}`);
  }

  /** Interactive reference only. A bearer 401 must never invalidate the admin session. */
  async externalGet(
    path: (typeof EXTERNAL_PATHS)[number],
    deviceId: string,
    token: string,
  ): Promise<{ status: number; data: unknown }> {
    if (!EXTERNAL_PATHS.includes(path)) throw new Error("Unknown API endpoint");
    if (path.includes("{id}") && !/^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(deviceId)) {
      throw new ApiError(0, "Enter a device UUID from GET /devices.");
    }
    const response = await this.#fetch(`${API_BASE}/external${path.replace("{id}", deviceId)}`, {
      method: "GET",
      headers: { Accept: "application/json", Authorization: `Bearer ${token}` },
      credentials: "omit",
      mode: "same-origin",
      cache: "no-store",
      redirect: "error",
    });
    if (!response.ok) throw new ApiError(response.status, "External API request failed");
    return { status: response.status, data: await response.json() };
  }

  /** Admin only. */
  users(): Promise<UserInfo[]> {
    return this.request("GET", "/users");
  }

  /** Admin only. */
  createUser(body: UserCreate): Promise<UserInfo> {
    return this.request("POST", "/users", body);
  }

  /** Admin only. The last admin can't be demoted (409). */
  setUserRole(id: number, role: Role): Promise<UserInfo> {
    return this.request("PATCH", `/users/${encodeURIComponent(String(id))}`, { role });
  }

  /** Admin only. Ends all of that user's sessions. */
  resetUserPassword(id: number, password: string): Promise<void> {
    return this.request("POST", `/users/${encodeURIComponent(String(id))}/password`, {
      password,
    });
  }

  /** Admin only. The last admin, and your own account, can't be deleted (409). */
  deleteUser(id: number): Promise<void> {
    return this.request("DELETE", `/users/${encodeURIComponent(String(id))}`);
  }

  /** Admin only. Newest first. */
  audit(query: AuditQuery = {}): Promise<AuditEntry[]> {
    const params = new URLSearchParams();
    if (query.limit !== undefined) params.set("limit", String(query.limit));
    if (query.before_id !== undefined) params.set("before_id", String(query.before_id));
    const qs = params.toString();
    return this.request("GET", qs ? `/audit?${qs}` : "/audit");
  }

  /** Alert history, newest first; `state` filters to firing, no data or resolved. */
  alertEvents(query: AlertEventQuery = {}, signal?: AbortSignal): Promise<AlertEvent[]> {
    const params = new URLSearchParams();
    if (query.limit !== undefined) params.set("limit", String(query.limit));
    if (query.before_id !== undefined) params.set("before_id", String(query.before_id));
    if (query.state !== undefined) params.set("state", query.state);
    const qs = params.toString();
    return this.request("GET", qs ? `/alerts/events?${qs}` : "/alerts/events", undefined, signal);
  }

  /** Fetch every page of both open states. A failed page invalidates the whole refresh. */
  async openAlertEvents(limit: number, signal?: AbortSignal): Promise<AlertEvent[]> {
    if (!Number.isInteger(limit) || limit < 1) throw new RangeError("Invalid alert page size");
    const byId = new Map<number, AlertEvent>();
    const controller = new AbortController();
    const cancel = () => controller.abort();
    if (signal?.aborted) cancel();
    signal?.addEventListener("abort", cancel);
    const load = async (state: "firing" | "no_data") => {
      let before: number | undefined;
      for (;;) {
        if (controller.signal.aborted) throw new DOMException("Cancelled", "AbortError");
        const page = await this.alertEvents({ state, limit, before_id: before }, controller.signal);
        if (!Array.isArray(page)) throw new Error("Invalid alert page");
        // A state change between requests can put the same event in both lists.
        for (const event of page) {
          if (
            !Number.isSafeInteger(event.id) ||
            event.id < 1 ||
            (before !== undefined && event.id >= before)
          ) {
            throw new Error("Invalid alert page");
          }
          byId.set(event.id, event);
        }
        if (page.length < limit) return;
        before = page.at(-1)?.id;
      }
    };
    try {
      await Promise.all([load("firing"), load("no_data")]);
    } catch (error) {
      cancel();
      throw error;
    } finally {
      signal?.removeEventListener("abort", cancel);
    }
    return [...byId.values()].sort((a, b) => b.id - a.id);
  }

  /** Any logged-in user: how many alert messages are stuck (for the banner). */
  alertDeliveryStatus(): Promise<DeliveryStatusSummary> {
    return this.request("GET", "/alerts/delivery-status");
  }

  /** Admin only. Closes an open event by hand; 409 if it is already closed. */
  closeAlertEvent(id: number): Promise<AlertEvent> {
    return this.request("POST", `/alerts/events/${encodeURIComponent(String(id))}/close`);
  }

  /** Admin only. */
  alertRules(): Promise<AlertRule[]> {
    return this.request("GET", "/alerts/rules");
  }

  /** Admin only. A refused expression comes back as a 422 with the reason. */
  createAlertRule(body: AlertRuleInput): Promise<AlertRule> {
    return this.request("POST", "/alerts/rules", body);
  }

  updateAlertRule(id: number, body: Partial<AlertRuleInput>): Promise<AlertRule> {
    return this.request("PATCH", `/alerts/rules/${encodeURIComponent(String(id))}`, body);
  }

  deleteAlertRule(id: number): Promise<void> {
    return this.request("DELETE", `/alerts/rules/${encodeURIComponent(String(id))}`);
  }

  /** Admin only. Suggested rules. */
  alertTemplates(): Promise<AlertTemplate[]> {
    return this.request("GET", "/alerts/templates");
  }

  /** PromQL proxy: an instant query, or a range query when `start`, `end` and `step` are set. */
  async query(request: QueryRequest): Promise<QueryResult> {
    if (this.#queriesRunning < MAX_QUERIES_IN_FLIGHT) {
      this.#queriesRunning++;
    } else {
      // A finishing query hands its slot straight to the next waiter.
      await new Promise<void>((resolve) => this.#queryWaiters.push(resolve));
    }
    try {
      return await this.request<QueryResult>("POST", "/query", request);
    } finally {
      const next = this.#queryWaiters.shift();
      if (next) next();
      else this.#queriesRunning--;
    }
  }

  integrations(): Promise<IntegrationInfo[]> {
    return this.request("GET", "/integrations");
  }

  instances(): Promise<Instance[]> {
    return this.request("GET", "/instances");
  }

  instance(id: string): Promise<Instance> {
    return this.request("GET", `/instances/${encodeURIComponent(id)}`);
  }

  /** The card types an instance offers, with their default grid sizes. */
  instanceCards(id: string): Promise<CardSpec[]> {
    return this.request("GET", `/instances/${encodeURIComponent(id)}/cards`);
  }

  /** Emby only: who is playing what, from the latest poll. */
  nowPlaying(id: string): Promise<NowPlaying> {
    return this.request("GET", `/instances/${encodeURIComponent(id)}/now-playing`);
  }

  /** Every dashboard in tab order; "Default" is created when there is none. */
  dashboards(): Promise<DashboardSummary[]> {
    return this.request("GET", "/dashboards");
  }

  /** Dashboard 1 ("Default") is created on its first read when there is no dashboard. */
  dashboard(id: number): Promise<Dashboard> {
    return this.request("GET", `/dashboards/${encodeURIComponent(String(id))}`);
  }

  /** Any user. At most 50 dashboards (409). */
  createDashboard(body: DashboardCreate): Promise<Dashboard> {
    return this.request("POST", "/dashboards", body);
  }

  /** Any user. */
  saveDashboard(id: number, layout: DashboardLayout): Promise<Dashboard> {
    return this.request("PUT", `/dashboards/${encodeURIComponent(String(id))}`, { layout });
  }

  /** Any user: rename or move. */
  updateDashboard(id: number, body: DashboardUpdate): Promise<DashboardSummary> {
    return this.request("PATCH", `/dashboards/${encodeURIComponent(String(id))}`, body);
  }

  /** Any user. The last dashboard can't be deleted (409). */
  deleteDashboard(id: number): Promise<void> {
    return this.request("DELETE", `/dashboards/${encodeURIComponent(String(id))}`);
  }

  /** Every network map in tab order (any user). */
  maps(): Promise<NetworkMapSummary[]> {
    return this.request("GET", "/maps");
  }

  map(id: number): Promise<NetworkMap> {
    return this.request("GET", `/maps/${encodeURIComponent(String(id))}`);
  }

  /** Admin only: a blank map, or a copy of `copy_from`, appended last. At most 50 (409). */
  createMap(body: { name: string; copy_from?: number }): Promise<NetworkMap> {
    return this.request("POST", "/maps", body);
  }

  /** Admin only. 409 when `revision` is not the stored one (someone else saved meanwhile). */
  saveMap(id: number, body: { document: MapDocument; revision: number }): Promise<NetworkMap> {
    return this.request("PUT", `/maps/${encodeURIComponent(String(id))}`, body);
  }

  /** Admin only: rename or move. */
  updateMap(id: number, body: { name?: string; position?: number }): Promise<NetworkMapSummary> {
    return this.request("PATCH", `/maps/${encodeURIComponent(String(id))}`, body);
  }

  /** Admin only. */
  deleteMap(id: number): Promise<void> {
    return this.request("DELETE", `/maps/${encodeURIComponent(String(id))}`);
  }

  /** Admin only. */
  createInstance(body: InstanceCreate): Promise<Instance> {
    return this.request("POST", "/instances", body);
  }

  /** Admin only. Omitted config fields (secrets included) keep their stored values. */
  updateInstance(id: string, body: InstanceUpdate): Promise<Instance> {
    return this.request("PATCH", `/instances/${encodeURIComponent(id)}`, body);
  }

  /** Admin only. */
  deleteInstance(id: string): Promise<void> {
    return this.request("DELETE", `/instances/${encodeURIComponent(id)}`);
  }

  /** Admin only. Tests the saved config. */
  testInstance(id: string): Promise<TestResult> {
    return this.request("POST", `/instances/${encodeURIComponent(id)}/test`);
  }

  /** Admin only. Alert channels; responses never carry the bot token. */
  channels(): Promise<Channel[]> {
    return this.request("GET", "/channels");
  }

  /** Admin only. */
  createChannel(body: ChannelCreate): Promise<Channel> {
    return this.request("POST", "/channels", body);
  }

  /** Admin only. An omitted bot token keeps the stored one. */
  updateChannel(id: number, body: ChannelUpdate): Promise<Channel> {
    return this.request("PATCH", `/channels/${encodeURIComponent(String(id))}`, body);
  }

  /** Admin only. */
  deleteChannel(id: number): Promise<void> {
    return this.request("DELETE", `/channels/${encodeURIComponent(String(id))}`);
  }

  /** Admin only. Sends a fixed test message to the channel. */
  testChannel(id: number): Promise<ChannelTestResult> {
    return this.request("POST", `/channels/${encodeURIComponent(String(id))}/test`);
  }

  /** Admin only. Tests a config that hasn't been saved. */
  testUnsavedInstance(body: InstanceTest): Promise<TestResult> {
    return this.request("POST", "/instances/test", body);
  }
}
