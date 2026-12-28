// Status for devices the collector doesn't poll (scrape-only integrations such as pfSense):
// their backend status is "unknown", but Prometheus knows whether scraping them works.
import { useQuery } from "@tanstack/react-query";
import type { Instance, InstanceStatus, QueryResult } from "../../api";
import { useApiClient } from "../../app/session";
import { useQueryUnavailable } from "../useQueryUnavailable";
import { freshFor, SCRAPE_INTERVAL_SECONDS } from "./freshness";

// An instant query stamps its answer with the evaluation time. Check the original
// sample time in Prometheus, per target, before taking the best result per device.
const UP = 'up{vantage_instance_id!=""}';
const SAMPLE_TIME = `timestamp(${UP})`;
const SCRAPE_UP_QUERY =
  `max by (vantage_instance_id) (${UP} and (${SAMPLE_TIME} <= time())` +
  ` and (${SAMPLE_TIME} > time() - ${freshFor(SCRAPE_INTERVAL_SECONDS)}))`;
const REFETCH_MS = 30_000;

type State = InstanceStatus["state"];

/** Scrape state by instance id: "up" when any of its targets is up, else "down". */
export function scrapeStates(result: QueryResult | undefined): Map<string, State> {
  const states = new Map<string, State>();
  for (const s of result?.series ?? []) {
    const id = s.labels.vantage_instance_id;
    const value = s.values[0]?.[1];
    if (id && (value === "1" || value === "0")) states.set(id, value === "1" ? "up" : "down");
  }
  return states;
}

const needsScrapeState = (i: Instance | undefined) =>
  i !== undefined && i.enabled && i.status.state === "unknown";

export interface ScrapeStatus {
  states: Map<string, State>;
  /** How many of the given instances depend on Prometheus' scrape state. */
  needed: number;
  /** Needed, but no answer yet. */
  pending: boolean;
  /** Needed, and Prometheus couldn't answer (the states are then unknown). */
  failed: boolean;
}

/** One shared query (deduplicated across cards), only run when some instance needs it. */
function useScrapeQuery(needed: number) {
  const client = useApiClient();
  return useQuery<QueryResult>({
    queryKey: ["query", "fleet", SCRAPE_UP_QUERY],
    queryFn: () => client.query({ query: SCRAPE_UP_QUERY }),
    refetchInterval: REFETCH_MS,
    enabled: needed > 0,
  });
}

export function useScrapeStates(instances: (Instance | undefined)[]): Map<string, State> {
  return useScrapeStatus(instances).states;
}

/** For the health status: also says whether Prometheus answered. */
export function useScrapeStatus(instances: (Instance | undefined)[]): ScrapeStatus {
  const needed = instances.filter(needsScrapeState).length;
  const query = useScrapeQuery(needed);
  const failed = useQueryUnavailable(query);
  return {
    states: failed ? new Map() : scrapeStates(query.data),
    needed,
    pending: needed > 0 && !failed && query.isPending,
    failed: needed > 0 && failed,
  };
}

/** The state to show: the backend's, or for an unpolled instance, Prometheus' scrape state. */
export function shownState(instance: Instance | undefined, scrape: Map<string, State>): State {
  if (!instance) return "unknown";
  if (!needsScrapeState(instance)) return instance.status.state;
  return scrape.get(instance.id) ?? "unknown";
}
