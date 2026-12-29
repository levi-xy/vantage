// Settings -> Network (admin only; under pages/settings, so outside the contributor scope): the admin's own reverse proxy in front of Vantage, the
// names the dashboard is opened by, a check of how this browser's requests arrive, and
// ready-to-paste proxy config. Saved values apply at once.

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import type { FormEvent } from "react";
import { ApiError } from "../../api";
import type { NetworkSettings } from "../../api";
import { useApiClient } from "../../app/session";
import { liveUrl } from "../../app/live";
import { PageHeader } from "../../components/PageHeader";
import {
  alertError,
  alertInfo,
  alertSuccess,
  buttonPrimary,
  buttonSecondary,
  fieldHint,
  input,
  label,
} from "../../components/styles";
import { findings } from "./networkFindings";
import type { CheckResult } from "./networkFindings";
import { proxySnippet, PROXY_KINDS } from "./proxySnippets";
import type { ProxyKind } from "./proxySnippets";

const KEY = ["settings", "network"] as const;
const WS_TIMEOUT_MS = 5_000;

function lines(text: string): string[] {
  return text
    .split("\n")
    .map((l) => l.trim())
    .filter(Boolean);
}

function saveError(error: unknown): string {
  if (error instanceof ApiError && error.status === 422) return `Not saved: ${error.message}.`;
  if (error instanceof ApiError && error.status === 503) {
    return "Not saved: Vantage is in maintenance. Try again when it's done.";
  }
  return "Could not save. Try again.";
}

function NetworkForm({ data }: { data: NetworkSettings }) {
  const api = useApiClient();
  const queryClient = useQueryClient();
  const [proxies, setProxies] = useState(data.upstream_proxies.join("\n"));
  const [hosts, setHosts] = useState(data.public_hosts.join("\n"));
  const fromEnvironment = data.public_hosts_source === "environment";

  const save = useMutation({
    mutationFn: () =>
      api.setNetworkSettings({ upstream_proxies: lines(proxies), public_hosts: lines(hosts) }),
    onSuccess: (result) => queryClient.setQueryData(KEY, result),
  });

  function onSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!save.isPending) save.mutate();
  }

  return (
    <form onSubmit={onSubmit} className="space-y-4">
      <div>
        <label htmlFor="net-proxies" className={label}>
          Your reverse proxy
        </label>
        <textarea
          id="net-proxies"
          className={input}
          rows={2}
          spellCheck={false}
          value={proxies}
          placeholder="10.0.0.2"
          onChange={(e) => setProxies(e.target.value)}
        />
        <p className={fieldHint}>
          The address of the proxy in front of Vantage (Nginx Proxy Manager, Traefik, Caddy…), one
          per line. Vantage then reads each visitor&apos;s own address from it, so one
          visitor&apos;s failed logins don&apos;t lock out the others. List the proxy&apos;s exact
          address; ranges wider than /16 are refused. The proxy must add its own entry to
          X-Forwarded-For (the configs below do). Never list an address every visitor shows up as,
          such as the Docker gateway: Check tells you when that&apos;s the case.
        </p>
      </div>
      <div>
        <label htmlFor="net-hosts" className={label}>
          Public host names
        </label>
        <textarea
          id="net-hosts"
          className={input}
          rows={3}
          spellCheck={false}
          value={hosts}
          placeholder="vantage.example.com"
          onChange={(e) => setHosts(e.target.value)}
        />
        {fromEnvironment ? (
          <p role="note" className={`${alertInfo} mt-2`}>
            In effect now: the compose file&apos;s list (<code>VANTAGE_PUBLIC_HOSTS</code>),{" "}
            <span data-testid="env-hosts">{data.environment_public_hosts.join(", ")}</span>. The
            list here takes over once you remove the variable and restart, so it must include the
            name you&apos;re using now. Save it first, then remove the variable.
          </p>
        ) : (
          <p className={fieldHint}>
            Every name (and <code>host:port</code>) you open Vantage by, one per line. Requests for
            any other name are refused, which blocks DNS-rebinding attacks. Empty accepts any name.
            The list must include the name you&apos;re using now.
          </p>
        )}
      </div>
      {save.isError && (
        <p role="alert" className={alertError}>
          {saveError(save.error)}
        </p>
      )}
      {save.isSuccess && (
        <p role="status" className={alertSuccess}>
          Saved. It applies to the next request.
        </p>
      )}
      <button type="submit" className={buttonPrimary} disabled={save.isPending}>
        Save
      </button>
    </form>
  );
}

/** Opens the live socket once: true when the handshake succeeds within the timeout. */
function probeWebSocket(): Promise<boolean> {
  return new Promise((resolve) => {
    let socket: WebSocket;
    try {
      socket = new WebSocket(liveUrl());
    } catch {
      resolve(false);
      return;
    }
    const timer = setTimeout(() => {
      socket.close();
      resolve(false);
    }, WS_TIMEOUT_MS);
    socket.onopen = () => {
      clearTimeout(timer);
      socket.close();
      resolve(true);
    };
    // A refused handshake fires error, then close; either settles it (once).
    socket.onerror = socket.onclose = () => {
      clearTimeout(timer);
      resolve(false);
    };
  });
}

function CheckPanel() {
  const api = useApiClient();
  const run = useMutation({
    mutationFn: async (): Promise<CheckResult> => {
      // Server clock vs. browser clock can differ; the refusal is matched loosely.
      const startedAt = Date.now();
      const websocketOk = await probeWebSocket();
      const check = await api.checkNetwork();
      return { check, websocketOk, startedAt };
    },
  });
  return (
    <section aria-labelledby="net-check-title" className="space-y-3">
      <h2 id="net-check-title" className="text-base font-semibold">
        Check this connection
      </h2>
      <p className={fieldHint}>
        Shows how your browser&apos;s requests reach Vantage, and whether live updates get through.
      </p>
      <button
        type="button"
        className={buttonSecondary}
        disabled={run.isPending}
        onClick={() => run.mutate()}
      >
        {run.isPending ? "Checking…" : "Check"}
      </button>
      {run.isError && (
        <p role="alert" className={alertError}>
          Could not run the check. Try again.
        </p>
      )}
      {run.data && (
        <ul className="space-y-2" aria-label="Check results">
          {findings(run.data).map((f) => (
            <li key={f.text} className={f.ok ? alertSuccess : alertError}>
              {f.text}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

function SnippetPanel() {
  const [kind, setKind] = useState<ProxyKind>("npm");
  const [name, setName] = useState(window.location.hostname);
  const [upstream, setUpstream] = useState("");
  const snippet = proxySnippet(kind, name.trim(), upstream.trim());
  return (
    <section aria-labelledby="net-snippet-title" className="space-y-3">
      <h2 id="net-snippet-title" className="text-base font-semibold">
        Proxy configuration
      </h2>
      <div className="grid gap-3 sm:grid-cols-3">
        <div>
          <label htmlFor="net-kind" className={label}>
            Proxy
          </label>
          <select
            id="net-kind"
            className={input}
            value={kind}
            onChange={(e) => setKind(e.target.value as ProxyKind)}
          >
            {PROXY_KINDS.map((k) => (
              <option key={k.id} value={k.id}>
                {k.label}
              </option>
            ))}
          </select>
        </div>
        <div>
          <label htmlFor="net-name" className={label}>
            Public name
          </label>
          <input
            id="net-name"
            className={input}
            value={name}
            onChange={(e) => setName(e.target.value)}
          />
        </div>
        <div>
          <label htmlFor="net-upstream" className={label}>
            Vantage server address
          </label>
          <input
            id="net-upstream"
            className={input}
            placeholder="10.0.0.5"
            value={upstream}
            onChange={(e) => setUpstream(e.target.value)}
          />
        </div>
      </div>
      <pre
        data-testid="proxy-snippet"
        className="overflow-x-auto rounded-md border border-line bg-chip p-3 text-xs"
      >
        {snippet.text}
      </pre>
      <p className={fieldHint}>{snippet.note}</p>
    </section>
  );
}

export function NetworkPage() {
  const api = useApiClient();
  const settings = useQuery({ queryKey: KEY, queryFn: () => api.networkSettings() });
  return (
    <>
      <PageHeader title="Network" />
      {settings.isError && (
        <p role="alert" className={alertError}>
          Could not load the settings.
        </p>
      )}
      <div className="max-w-2xl space-y-6">
        {settings.data && (
          <section
            aria-labelledby="net-title"
            className="rounded-lg border border-line bg-panel p-4"
          >
            <h2 id="net-title" className="mb-3 text-base font-semibold">
              Reverse proxy
            </h2>
            <NetworkForm
              // Saving replaces the data; remount so the form starts from what is stored.
              key={`${settings.data.upstream_proxies.join()}|${settings.data.public_hosts.join()}`}
              data={settings.data}
            />
          </section>
        )}
        <div className="rounded-lg border border-line bg-panel p-4">
          <CheckPanel />
        </div>
        <div className="rounded-lg border border-line bg-panel p-4">
          <SnippetPanel />
        </div>
      </div>
    </>
  );
}
