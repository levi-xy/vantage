// The poll failure with what the ping after it found (the scheduler's reachability check).

/** The failure text with what the ping after it observed. Only the observation: a host
 * that answers ping is on and reachable, which says nothing about why the check failed. */
export function failureText(error: string | null, reachable?: boolean | null): string | null {
  if (!error || reachable === undefined || reachable === null) return error;
  return reachable ? `${error} · host answers ping` : `${error} · host doesn't answer ping`;
}
