import { useRef, useState } from "react";
import type { FormEvent } from "react";
import { API_BASE, ApiError, EXTERNAL_PATHS } from "../../api";
import type { ApiScope } from "../../api";
import { useApiClient } from "../../app/session";
import { alertError, buttonSecondary, fieldHint, input, label } from "../../components/styles";

type Path = (typeof EXTERNAL_PATHS)[number];
const REFERENCE: Record<Path, { scope: ApiScope; description: string }> = {
  "/status": {
    scope: "status",
    description: "Overall health, device totals and open alerts by severity.",
  },
  "/devices": { scope: "devices", description: "Device inventory with IDs and latest health." },
  "/devices/{id}": { scope: "devices", description: "Identity and status of one device." },
  "/devices/{id}/metrics": {
    scope: "metrics",
    description: "Latest numeric readings for one device, without labels.",
  },
  "/alerts": { scope: "alerts", description: "Open alerts in the firing or no_data state." },
  "/sites": {
    scope: "sites",
    description: "Health and counts by site, including devices without a site.",
  },
};

function requestError(error: unknown) {
  if (!(error instanceof ApiError)) return "Could not reach the API. Try again.";
  switch (error.status) {
    case 0:
      return error.message;
    case 401:
      return "401 · The token is invalid, expired or revoked.";
    case 403:
      return "403 · The token lacks the required scope.";
    case 404:
      return "404 · Device not found.";
    case 429:
      return "429 · Too many requests. Try again in a minute.";
    default:
      return `${error.status} · The request failed.`;
  }
}

function RequestForm() {
  const api = useApiClient();
  const [path, setPath] = useState<Path>("/status");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState("");
  const secret = useRef<HTMLInputElement>(null);
  const device = useRef<HTMLInputElement>(null);

  function clear() {
    setError("");
    setResult("");
  }

  async function send(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || !secret.current) return;
    const token = secret.current.value.trim();
    secret.current.value = "";
    clear();
    if (!token) {
      setError("Paste the token without the Bearer prefix.");
      return;
    }
    setBusy(true);
    try {
      const { status, data } = await api.externalGet(
        path,
        device.current?.value.trim() ?? "",
        token,
      );
      setResult(`HTTP ${status}\n${JSON.stringify(data, null, 2)}`);
    } catch (e) {
      setError(requestError(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form
      autoComplete="off"
      onSubmit={(event) => void send(event)}
      className="mt-3 space-y-3 text-sm"
    >
      <p>
        Send <code>Authorization: Bearer &lt;token&gt;</code> over HTTPS. Each token allows 60
        requests per minute and each client allows 120. Responses are JSON.
      </p>
      <fieldset disabled={busy} className="min-w-0 space-y-3">
        <label className="block">
          <span className={label}>Endpoint</span>
          <select
            value={path}
            className={input}
            onChange={(e) => {
              clear();
              setPath(e.target.value as Path);
            }}
          >
            {EXTERNAL_PATHS.map((route) => (
              <option key={route} value={route}>
                GET {route}
              </option>
            ))}
          </select>
        </label>
        <div className="space-y-1 rounded-md bg-chip p-3">
          <code className="block break-all">
            {API_BASE}/external{path}
          </code>
          <p>
            {REFERENCE[path].description} Requires the <code>{REFERENCE[path].scope}</code> scope.
          </p>
        </div>
        {path.includes("{id}") && (
          <div>
            <label htmlFor="api-device" className={label}>
              Device ID
            </label>
            <input
              ref={device}
              id="api-device"
              required
              className={input}
              onChange={clear}
              spellCheck={false}
            />
            <p className={fieldHint}>Use a UUID from GET /devices.</p>
          </div>
        )}
        <div>
          <label htmlFor="api-bearer" className={label}>
            Bearer token
          </label>
          <input
            ref={secret}
            id="api-bearer"
            required
            className={input}
            type="password"
            autoComplete="off"
            onChange={clear}
          />
          <p className={fieldHint}>
            Paste only the token. This field clears when you send the request.
          </p>
        </div>
        <button type="submit" className={buttonSecondary}>
          {busy ? "Sending…" : "Send request"}
        </button>
      </fieldset>
      {error && (
        <p role="alert" className={alertError}>
          {error}
        </p>
      )}
      {result && (
        <pre
          aria-label="API response"
          tabIndex={0}
          className="max-h-80 overflow-auto rounded-md bg-chip p-3 text-xs"
        >
          {result}
        </pre>
      )}
    </form>
  );
}

export function ApiReference() {
  const [open, setOpen] = useState(false);
  return (
    <section className="rounded-lg border border-line bg-panel p-4">
      <h2>
        <button
          className="flex w-full items-center justify-between gap-2 text-left font-semibold"
          aria-expanded={open}
          onClick={() => setOpen(!open)}
        >
          Interactive API reference <span aria-hidden="true">{open ? "−" : "+"}</span>
        </button>
      </h2>
      {open && <RequestForm />}
    </section>
  );
}
