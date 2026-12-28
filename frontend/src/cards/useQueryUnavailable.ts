import type { UseQueryResult } from "@tanstack/react-query";
import { useState } from "react";

/**
 * A paused or failed refresh leaves the old result in the cache. Resuming or replacing
 * the request can clear the failure flags before a new answer arrives, so keep that
 * result unavailable until the next successful update.
 */
export function useQueryUnavailable(
  query: Pick<UseQueryResult, "isPaused" | "isError" | "failureCount" | "dataUpdatedAt">,
): boolean {
  const [failedAt, setFailedAt] = useState<number | null>(null);
  const failed = query.isPaused || query.isError || query.failureCount > 0;
  if (failed && failedAt !== query.dataUpdatedAt) setFailedAt(query.dataUpdatedAt);
  return failed || failedAt === query.dataUpdatedAt;
}
