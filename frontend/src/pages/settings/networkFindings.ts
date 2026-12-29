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
  const from = check.proxy_address ?? "an unknown address";
  // nginx in front of the backend adds one X-Forwarded-For entry. More means something
  // (a proxy, or the client itself) sent the header: a hint, never proof of a proxy.
  const forwarded = check.forwarded_for_count >= 2;
  const gateway =
    `${from} is the Docker network's gateway: everything that reaches Vantage through ` +
    "Docker's port forwarding (a browser on the server, an SSH tunnel, IPv6 visitors) " +
    "shows up as it";
  if (check.via_upstream_proxy && check.proxy_is_gateway) {
    out.push({
      ok: false,
      text: `${gateway}, and it is listed under Your reverse proxy, so those visitors can choose their own address with X-Forwarded-For. Remove it, unless your proxy is the only thing that reaches Vantage this way.`,
    });
  } else if (check.via_upstream_proxy) {
    out.push({
      ok: true,
      text: `Your proxy (${from}) is listed. Vantage sees you as ${check.client_address}.`,
    });
  } else if (check.proxy_is_gateway) {
    out.push({
      ok: false,
      text: `${gateway}, so Vantage can't tell those visitors apart. Don't list it: they could then choose their own address. To tell visitors apart, put your proxy on Vantage's Docker network, or have it connect to the server's LAN address, then run Check again.`,
    });
  } else if (forwarded) {
    out.push({
      ok: false,
      text: `This request arrived from ${from} with an X-Forwarded-For header. If ${from} is your reverse proxy's own address, add it under Your reverse proxy, so each visitor counts on their own. Check the address first: a browser can send the header itself.`,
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
