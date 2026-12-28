import { useQuery } from "@tanstack/react-query";
import { useApiClient } from "../app/session";
import { ALERTS_KEY } from "../app/live";
import { INSTANT_REFETCH_MS } from "./metrics/useMetricQuery";
import { useQueryUnavailable } from "./useQueryUnavailable";

const PAGE_SIZE = 200;

/**
 * Open alert events (firing and no data), newest first. One query shared by the health status
 * and the Active alerts card; `/ws` alert pushes invalidate it (it is keyed under ALERTS_KEY).
 */
export function useOpenAlerts(instanceId?: string) {
  const client = useApiClient();
  const query = useQuery({
    queryKey: [...ALERTS_KEY, "open"],
    queryFn: ({ signal }) => client.openAlertEvents(PAGE_SIZE, signal),
    refetchInterval: INSTANT_REFETCH_MS,
  });
  const isError = useQueryUnavailable(query);
  const events =
    instanceId === undefined ? query.data : query.data?.filter((e) => e.instance_id === instanceId);
  // A push may replace a retry and reset its failure count. Keep known problems visible,
  // but wait for a successful refresh before claiming an invalidated list is empty.
  const data = query.isFetching && query.isStale && events?.length === 0 ? undefined : events;
  return {
    data,
    dataUpdatedAt: query.dataUpdatedAt,
    count: isError ? undefined : data?.length,
    isError,
  };
}
