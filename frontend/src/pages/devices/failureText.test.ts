import { failureText } from "./failureText";

describe("failure text with the reachability check", () => {
  it("narrows the problem down when the host was pinged", () => {
    expect(failureText("SNMP timed out", true)).toBe(
      "SNMP timed out · the host answers ping, so it's the service that isn't responding",
    );
    expect(failureText("SNMP timed out", false)).toContain("doesn't answer ping either");
  });

  it("leaves the text alone when ping wasn't checked", () => {
    expect(failureText("SNMP timed out", null)).toBe("SNMP timed out");
    expect(failureText("SNMP timed out", undefined)).toBe("SNMP timed out");
    expect(failureText(null, true)).toBeNull();
  });
});
