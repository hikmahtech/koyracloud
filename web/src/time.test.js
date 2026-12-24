import { describe, it, expect, afterAll } from "vitest";
import { fmtDateTime, fmtFull, fmtAgo, fmtIn, localDeployLog, localRuntimeLog } from "./time";

// Node re-reads TZ when it changes, so one process can stand in three places.
const tz0 = process.env.TZ;
const inZone = (tz, fn) => { process.env.TZ = tz; return fn(); };
afterAll(() => { if (tz0 === undefined) delete process.env.TZ; else process.env.TZ = tz0; });

describe("local time (#170)", () => {
  const t = "2026-12-23T22:35:12Z";
  it("prints an API time in the viewer's zone, one format", () => {
    expect(inZone("Asia/Kolkata", () => fmtDateTime(t))).toBe("2026-12-24 04:05");
    expect(inZone("UTC", () => fmtDateTime(t))).toBe("2026-12-23 22:35");
    expect(inZone("America/New_York", () => fmtDateTime(t, { seconds: true }))).toBe("2026-12-23 17:35:12");
  });
  it("names the zone and UTC on hover, following daylight saving", () => {
    expect(inZone("Asia/Kolkata", () => fmtFull(t))).toBe("2026-12-24 04:05:12 GMT+5:30 · 2026-12-23 22:35:12 UTC");
    expect(inZone("UTC", () => fmtFull(t))).toBe("2026-12-23 22:35:12 UTC");
    expect(inZone("America/New_York", () => fmtFull(t))).toContain("17:35:12 GMT-5 ·");
    expect(inZone("America/New_York", () => fmtFull("2026-07-01T12:00:00Z"))).toContain("08:00:00 GMT-4 ·");
  });
  it("counts 'ago' from the instant, whatever the zone", () => {
    const now = Date.parse("2026-12-23T23:17:12Z");
    for (const tz of ["Asia/Kolkata", "UTC", "America/New_York"])
      expect(inZone(tz, () => fmtAgo(t, now))).toBe("42m ago");
    expect(fmtIn("2026-12-24T03:30:00Z", now)).toBe("in 4h 13m");
    expect(fmtIn("2026-12-23T23:00:00Z", now)).toBe("now");
  });
});

describe("deploy log lines (#170)", () => {
  const log = ["23:59:10 clone", "23:59:58 build", "wrapped output, no clock", "00:00:03 push", "00:01:12 live"];
  const created = "2026-12-22T23:59:09.640Z";
  it("moves each UTC clock to local time, across UTC midnight", () => {
    expect(inZone("Asia/Kolkata", () => localDeployLog(log, created))).toEqual(
      ["05:29:10 clone", "05:29:58 build", "wrapped output, no clock", "05:30:03 push", "05:31:12 live"]);
    expect(inZone("UTC", () => localDeployLog(log, created))).toEqual(log);
    expect(inZone("America/New_York", () => localDeployLog(log, created))[3]).toBe("19:00:03 push");
  });
  it("uses the right day's offset when daylight saving changes during the deploy", () => {
    // New York leaves DST on 2026-11-01 at 06:00 UTC: 01:59 EDT, then 01:00 EST.
    const lines = ["05:59:30 build", "06:00:30 push"];
    expect(inZone("America/New_York", () => localDeployLog(lines, "2026-11-01T05:59:29Z")))
      .toEqual(["01:59:30 build", "01:00:30 push"]);
    // and a deploy the day after a UTC rollover still lands on the right side of the change
    expect(inZone("America/New_York", () => localDeployLog(["23:59:59 a", "06:30:00 b"], "2026-10-31T23:59:58Z")))
      .toEqual(["19:59:59 a", "01:30:00 b"]);
  });
  it("takes a first line in the same second as created_at as the same day", () => {
    expect(inZone("Asia/Kolkata", () => localDeployLog(["18:29:59 start", "18:30:01 next"], "2026-12-23T18:29:59.900Z")))
      .toEqual(["23:59:59 start", "00:00:01 next"]);
  });
  it("leaves the log alone without a start time", () => {
    expect(localDeployLog(log, null)).toEqual(log);
  });
});

describe("runtime log lines (#170)", () => {
  it("moves docker's UTC timestamps to local time, date included", () => {
    const text = "2026-12-23T22:35:12.123456789Z GET / 200\nno stamp\n2026-12-23T22:35:13Z done";
    expect(inZone("Asia/Kolkata", () => localRuntimeLog(text)))
      .toBe("2026-12-24 04:05:12 GET / 200\nno stamp\n2026-12-24 04:05:13 done");
  });
});
