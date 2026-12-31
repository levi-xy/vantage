// The poll failure with what the ping after it found (the scheduler's reachability check).

/** The failure text with what the ping after it found, so the problem is narrowed down:
 * a host that answers is on and reachable (the service, port or credentials fail). */
export function failureText(error: string | null, reachable?: boolean | null): string | null {
  if (!error || reachable === undefined || reachable === null) return error;
  return reachable
    ? `${error} · the host answers ping, so it's the service that isn't responding`
    : `${error} · the host doesn't answer ping either (off, unreachable or blocking ping)`;
}
