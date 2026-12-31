import { deviceHealth } from "./deviceStatus";
import { exampleInstance } from "./testFixtures";
import { failureText } from "./failureText";

describe("failure text with the reachability check", () => {
  it("adds what the ping observed, without a diagnosis", () => {
    expect(failureText("SNMP timed out", true)).toBe("SNMP timed out · host answers ping");
    expect(failureText("HTTP 503", false)).toBe("HTTP 503 · host doesn't answer ping");
  });

  it("leaves the text alone when ping wasn't checked", () => {
    expect(failureText("SNMP timed out", null)).toBe("SNMP timed out");
    expect(failureText("SNMP timed out", undefined)).toBe("SNMP timed out");
    expect(failureText(null, true)).toBeNull();
  });
});

describe("scraped devices", () => {
  it("adds the ping observation to a failing scrape", () => {
    const instance = exampleInstance({
      status: {
        state: "unknown",
        checked_at: null,
        last_success_at: null,
        error: null,
        reachable: false,
      },
    });
    expect(deviceHealth(instance, "down").problem).toBe(
      "Prometheus can't scrape it · host doesn't answer ping",
    );
    const unchecked = exampleInstance({ status: { ...instance.status, reachable: null } });
    expect(deviceHealth(unchecked, "down").problem).toBe("Prometheus can't scrape it");
  });
});
