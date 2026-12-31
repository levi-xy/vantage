import { useMutation } from "@tanstack/react-query";
import { useState } from "react";
import type { FormEvent } from "react";
import { Link } from "react-router";
import type { ScanFound } from "../../api";
import { useApiClient } from "../../app/session";
import { alertError, buttonSecondary, fieldHint, input, label } from "../../components/styles";
import { errorText } from "./queries";

/** Add device: ping a range once to find what's there (POST /discovery/scan). */
export function NetworkScan({ onAdd }: { onAdd: (found: ScanFound) => void }) {
  const api = useApiClient();
  const [network, setNetwork] = useState("");
  const scan = useMutation({ mutationFn: (range: string) => api.scanNetwork(range) });

  function onSubmit(e: FormEvent) {
    e.preventDefault();
    if (network.trim()) scan.mutate(network.trim());
  }

  const result = scan.data;
  return (
    <details className="mb-5 rounded-lg border border-line bg-panel px-3 py-2">
      <summary className="cursor-pointer text-sm font-medium">
        Don't know the address? Find devices on a network
      </summary>
      <form onSubmit={onSubmit} className="mt-3 flex flex-wrap items-end gap-2">
        <div className="min-w-0 flex-1 sm:max-w-xs">
          <label htmlFor="scan-network" className={label}>
            Network
          </label>
          <input
            id="scan-network"
            className={input}
            placeholder="10.0.0.0/24"
            value={network}
            onChange={(e) => setNetwork(e.target.value)}
          />
        </div>
        <button type="submit" className={buttonSecondary} disabled={scan.isPending}>
          {scan.isPending ? "Scanning…" : "Scan"}
        </button>
      </form>
      <p className={fieldHint}>
        Sends one ping to each address (up to a /24, 254 addresses), nothing else. A firewall's
        intrusion detection may notice the sweep.
      </p>
      {scan.isPending && (
        <p role="status" className="mt-2 text-sm text-muted">
          Pinging {network.trim()}… this takes up to 30 seconds.
        </p>
      )}
      {scan.isError && (
        <p role="alert" className={`mt-2 ${alertError}`}>
          {errorText(scan.error)}
        </p>
      )}
      {result && !scan.isPending && (
        <div className="mt-3">
          <p role="status" className="text-sm">
            {result.found.length} of {result.scanned} addresses in {result.network} answered
            {result.skipped > 0 &&
              `; ${result.skipped} skipped (not allowed by Vantage's network rules)`}
            .
          </p>
          {result.found.length > 0 && (
            <ul aria-label="Devices found" className="mt-2 divide-y divide-line text-sm">
              {result.found.map((f) => (
                <li key={f.address} className="flex flex-wrap items-center gap-x-3 gap-y-1 py-1.5">
                  <span className="font-mono">{f.address}</span>
                  {f.name && <span className="text-muted">{f.name}</span>}
                  <span className="text-xs text-muted">{f.rtt_ms} ms</span>
                  <span className="ml-auto">
                    {f.instances.length > 0 ? (
                      <span className="text-xs">
                        Added as{" "}
                        {f.instances.map((i, n) => (
                          <span key={i.id}>
                            {n > 0 && ", "}
                            <Link to={`/devices/${i.id}`} className="underline">
                              {i.name}
                            </Link>
                          </span>
                        ))}
                      </span>
                    ) : (
                      <button type="button" className={buttonSecondary} onClick={() => onAdd(f)}>
                        Add
                      </button>
                    )}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </details>
  );
}
