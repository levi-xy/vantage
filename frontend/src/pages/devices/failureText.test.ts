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
