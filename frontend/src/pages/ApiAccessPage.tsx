import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import type { FormEvent } from "react";
import { ApiError } from "../api";
import type { ApiScope, ApiToken } from "../api";
import { useApiClient } from "../app/session";
import { formatDateTime } from "../app/time";
import { EmptyState, PageHeader } from "../components/PageHeader";
import {
  alertError,
  buttonPrimary,
  buttonSecondary,
  fieldHint,
  input,
  label,
} from "../components/styles";
import { ApiReference } from "./settings/ApiReference";

const KEY = ["settings", "api-tokens"] as const;
const SCOPES: Record<ApiScope, string> = {
  status: "Overall health and counts",
  devices: "Inventory and device health",
  metrics: "Latest device readings",
  alerts: "Open alerts",
  sites: "Health by site",
};

function TokenReveal({ token, dismiss }: { token: string; dismiss: () => void }) {
  const [message, setMessage] = useState("");

  async function copy() {
    try {
      await navigator.clipboard.writeText(token);
      setMessage("Copied.");
    } catch {
      setMessage("Select the token above and copy it manually.");
    }
  }

  return (
    <section className="space-y-3 rounded-lg border border-sky-500 bg-panel p-4">
      <h2 className="font-semibold" role="status">
        Token created
      </h2>
      <p className="text-sm">Save this token securely now. You can only see it once.</p>
      <code className="block rounded-md bg-chip p-3 text-sm break-all select-all">{token}</code>
      <div className="flex flex-wrap items-center gap-2">
        <button className={buttonPrimary} onClick={() => void copy()}>
          Copy token
        </button>
        <button className={buttonSecondary} onClick={dismiss}>
          Dismiss
        </button>
        <span className="text-sm" role="status">
          {message}
        </span>
      </div>
    </section>
  );
}

function CreateToken() {
  const api = useApiClient();
  const queries = useQueryClient();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [created, setCreated] = useState("");

  // Keep the secret out of both the query cache and mutation variables/results.
  async function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    const form = new FormData(event.currentTarget);
    const name = String(form.get("name")).trim();
    const scopes = (Object.keys(SCOPES) as ApiScope[]).filter((scope) => form.has(scope));
    if (!name || !scopes.length) {
      setError("Enter a name and select at least one read scope.");
      return;
    }
    const days = Number(form.get("days"));
    const expires_at = days ? new Date(Date.now() + days * 86_400_000).toISOString() : null;
    setBusy(true);
    setError("");
    try {
      const bytes = crypto.getRandomValues(new Uint8Array(32));
      const token = "vnt_" + Array.from(bytes, (n) => n.toString(16).padStart(2, "0")).join("");
      await api.createApiToken({ name, scopes, expires_at, token });
      setCreated(token);
    } catch (e) {
      setError(
        e instanceof ApiError && e.status === 422
          ? "Check the token name, scopes and expiry."
          : "Could not confirm creation. Check the token list and revoke any unused token before trying again.",
      );
    } finally {
      setBusy(false);
      void queries.invalidateQueries({ queryKey: KEY });
    }
  }

  if (created) return <TokenReveal token={created} dismiss={() => setCreated("")} />;
  return (
    <form
      onSubmit={(event) => void create(event)}
      className="rounded-lg border border-line bg-panel p-4"
    >
      <fieldset disabled={busy} className="min-w-0 space-y-4">
        <legend className="mb-3 font-semibold">New token</legend>
        <div className="grid gap-3 sm:grid-cols-2">
          <label className="min-w-0">
            <span className={label}>Token name</span>
            <input
              className={input}
              name="name"
              required
              maxLength={64}
              autoComplete="off"
              placeholder="e.g. Inventory sync"
            />
          </label>
          <label>
            <span className={label}>Expires in</span>
            <select className={input} name="days" defaultValue="30">
              {[7, 30, 90, 365].map((days) => (
                <option key={days} value={days}>
                  {days} days
                </option>
              ))}
              <option value="0">Never</option>
            </select>
          </label>
        </div>
        <fieldset>
          <legend className={label}>Read scopes</legend>
          <div className="grid gap-2 sm:grid-cols-2 xl:grid-cols-3">
            {Object.entries(SCOPES).map(([scope, description]) => (
              <label
                key={scope}
                className="flex cursor-pointer items-start gap-2 rounded-md border border-line p-2 has-checked:border-sky-500 has-checked:bg-chip"
              >
                <input type="checkbox" name={scope} className="mt-1 size-4 accent-sky-700" />
                <span className="text-sm">
                  <code>{scope}</code>
                  <span className="block text-xs text-muted">{description}</span>
                </span>
              </label>
            ))}
          </div>
        </fieldset>
        {error && (
          <p role="alert" className={alertError}>
            {error}
          </p>
        )}
        <button className={buttonPrimary} type="submit">
          {busy ? "Creating…" : "Create token"}
        </button>
      </fieldset>
    </form>
  );
}

function timestamp(iso: string | null) {
  return iso ? formatDateTime(Date.parse(iso)) : "Never";
}

function TokenRow({ token }: { token: ApiToken }) {
  const api = useApiClient();
  const queries = useQueryClient();
  const [confirming, setConfirming] = useState(false);
  const revoke = useMutation({
    mutationFn: () => api.revokeApiToken(token.id),
    onSettled: () => queries.invalidateQueries({ queryKey: KEY }),
  });

  return (
    <li className="space-y-2 rounded-lg border border-line bg-panel p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="font-medium break-all">{token.name}</h3>
        {!confirming && (
          <button
            className={buttonSecondary}
            aria-label={`Revoke ${token.name}`}
            onClick={() => setConfirming(true)}
          >
            Revoke
          </button>
        )}
      </div>
      <div className="flex flex-wrap gap-1">
        {token.scopes.map((scope) => (
          <code key={scope} className="rounded bg-chip px-2 py-1 text-xs">
            {scope}
          </code>
        ))}
      </div>
      <dl className="grid gap-2 text-xs sm:grid-cols-3">
        <div>
          <dt className="text-muted">Created</dt>
          <dd>{timestamp(token.created_at)}</dd>
        </div>
        <div>
          <dt className="text-muted">Expires</dt>
          <dd>{timestamp(token.expires_at)}</dd>
        </div>
        <div>
          <dt className="text-muted">Last used</dt>
          <dd>{timestamp(token.last_used_at)}</dd>
        </div>
      </dl>
      {confirming && (
        <div className="space-y-2 border-t border-line pt-3">
          <p className="text-sm">
            Apps using this token will lose access immediately. This cannot be undone.
          </p>
          <div className="flex flex-wrap gap-2">
            <button
              className={`${buttonSecondary} border-red-400 text-red-700 dark:text-red-300`}
              disabled={revoke.isPending}
              onClick={() => revoke.mutate()}
            >
              Confirm revocation
            </button>
            <button
              className={buttonSecondary}
              disabled={revoke.isPending}
              onClick={() => {
                revoke.reset();
                setConfirming(false);
              }}
            >
              Cancel
            </button>
          </div>
          {revoke.isError && (
            <p role="alert" className={alertError}>
              Could not revoke the token. Try again.
            </p>
          )}
        </div>
      )}
    </li>
  );
}

export function ApiAccessPage() {
  const api = useApiClient();
  const tokens = useQuery({ queryKey: KEY, queryFn: () => api.apiTokens(), staleTime: 0 });
  return (
    <>
      <PageHeader title="API Access" />
      <div className="max-w-4xl space-y-5">
        <p className="text-sm text-muted">
          Give each app its own read-only token. Select only the data it needs. Restoring with the
          Vantage CLI removes all tokens.
        </p>
        <CreateToken />
        <ApiReference />
        <section className="space-y-3">
          <h2 className="font-semibold">API tokens</h2>
          {tokens.isPending && <p role="status">Loading tokens…</p>}
          {tokens.isError && (
            <div
              role="alert"
              className={`${alertError} flex flex-wrap items-center justify-between gap-2`}
            >
              Could not load tokens.
              <button className={buttonSecondary} onClick={() => void tokens.refetch()}>
                Try again
              </button>
            </div>
          )}
          {tokens.data?.length === 0 && <EmptyState>No tokens yet.</EmptyState>}
          {!!tokens.data?.length && (
            <>
              <p className={fieldHint}>Last used updates at most once a minute.</p>
              <ul className="space-y-3">
                {tokens.data.map((token) => (
                  <TokenRow key={token.id} token={token} />
                ))}
              </ul>
            </>
          )}
        </section>
      </div>
    </>
  );
}
