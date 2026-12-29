// What Settings -> Network's check found, in plain words with a fix for each problem.

import type { NetworkCheck } from "../../api";

export interface CheckResult {
  check: NetworkCheck;
  websocketOk: boolean;
  startedAt: number;
}

export interface Finding {
  ok: boolean;
  text: string;
}

export function findings({ check, websocketOk, startedAt }: CheckResult): Finding[] {
  const out: Finding[] = [];
  // nginx in front of the backend adds one X-Forwarded-For entry; more came from a proxy.
  const proxied = check.forwarded_for_count >= 2;
  if (check.via_upstream_proxy) {
    out.push({
      ok: true,
      text: `Your proxy (${check.proxy_address ?? "?"}) is listed. Vantage sees you as ${check.client_address}.`,
    });
  } else if (proxied) {
    out.push({
      ok: false,
      text: `A proxy at ${check.proxy_address ?? "?"} forwarded this request but isn't listed, so every visitor through it counts as one. Add ${check.proxy_address ?? "its address"} under Your reverse proxy.`,
    });
  } else {
    out.push({
      ok: true,
      text: `No proxy in front, as far as Vantage can tell. It sees you as ${check.client_address}. (If you do use one, it doesn't send X-Forwarded-For.)`,
    });
  }
  if (check.host_listed === null) {
    out.push({
      ok: true,
      text: `You opened Vantage as ${check.host}. Any name is accepted; list your names to block DNS rebinding.`,
    });
  } else {
    out.push({ ok: true, text: `You opened Vantage as ${check.host}, a listed name.` });
  }
  if (websocketOk) {
    out.push({ ok: true, text: "Live updates work: the WebSocket upgrade got through." });
  } else {
    const refusal = check.websocket;
    if (refusal && Date.parse(refusal.last_refusal_at) >= startedAt - 1_000) {
      out.push({
        ok: false,
        text: `The live connection was refused: ${refusal.last_refusal_reason} (Origin ${refusal.origin_host || "none"}, Host ${refusal.host || "none"}). Keep the original Host header in your proxy, or list the name above.`,
      });
    } else {
      out.push({
        ok: false,
        text: "The live connection never reached Vantage: your proxy doesn't pass WebSocket upgrades. Turn on WebSocket support (see the config below).",
      });
    }
  }
  return out;
}
